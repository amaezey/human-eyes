#!/usr/bin/env python3
"""Grade rewritten text against programmatic assertions."""

import csv
import ast
import contextlib
import bisect
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache, partial
import hashlib
import inspect
import json
import os
import re
import sys
import uuid
import unicodedata
from pathlib import Path
from statistics import stdev
from types import SimpleNamespace
from typing import NamedTuple

# grade.py runs both as a script (python3 human-eyes/scripts/grade.py) and as an imported
# module (test_grade.py and run_skill_creator_iteration.py load it via
# importlib.util.spec_from_file_location). Ensure human-eyes/ is on sys.path so
# `import registries` resolves in both invocation modes.
_HUMANISE_DIR = str(Path(__file__).resolve().parent)
if _HUMANISE_DIR not in sys.path:
    sys.path.insert(0, _HUMANISE_DIR)

import registries  # noqa: E402
import text_rules  # noqa: E402
import code_labels
import word_lists
from tagger.perceptron import PerceptronTagger  # noqa: E402
from tagger.tokenize import token_offsets, tokenize  # noqa: E402

_word_lists = word_lists.load_word_lists()


def _alt_group(items):
    return items[0] if len(items) == 1 else "(?:" + "|".join(items) + ")"


def _rows_by_section(rows, value_fn):
    grouped = {}
    for row in rows:
        grouped.setdefault(row["section"], []).append(value_fn(row))
    return grouped

# Existing app tagger lexicon, pinned for identical offline Python/app name cues.
_NAME_LEXICON = json.loads(Path(__file__).with_name("tagger").joinpath("name-lexicon.json").read_text())
KNOWN_PERSON_NAMES = frozenset(_NAME_LEXICON["person_names"])
KNOWN_SOURCE_NAMES = KNOWN_PERSON_NAMES | frozenset(_NAME_LEXICON["source_names"])


# --- Pattern lists ---

# Optional intent metadata for the browser's source-aligned POS qualification.
# It does not add words or change Python detection. Tags alone never suppress a hit.
WATCHED_EXPECTED_POS = {}
for _row in word_lists.get_rows(_word_lists, "ai_vocabulary_pos"):
    WATCHED_EXPECTED_POS.setdefault(_row["catalogue"], {}).setdefault(_row["word"], []).append(_row["part_of_speech"])

# Sources include Grammarly, user observations, the April 2026 Nature biomedical
# study and practitioner guides, and the Vollmer/GPTZero reference audit.
# DR-118 (2026-07-17): intensifiers with the highest measured
# generated-vs-human rate in the corpus sweep; human-leaning intensifiers
# (truly, deeply) deliberately excluded.
# DR-71: FAID Figure 5 academic Gemini trigrams that could stand alone in
# ordinary academic prose, so they only count toward the clustering threshold.
# DR-87A: Suvanto et al. counted `exited` 61 times across GPT-4.1 rewrites of
# twelve interwar British detective novels and zero times in the source
# passages.
# DR-165: Yakura et al. GPT-preferred vocabulary lives in
# AI_VOCABULARY_REGEX as one word-bounded inflection family per word. See
# DR-165A there for why none of it belongs in this substring-matched list.
AI_VOCABULARY = word_lists.get_list(_word_lists, "ai_vocabulary")

# FROZEN PAYLOAD - DO NOT ADD PHRASES HERE.
# This is GPTZero's AI Vocabulary client payload in source order, with the two
# corrupted rows corrected and nothing else changed: 99 high-ratio phrases.
# `_assert_gptzero_payload_frozen` below rejects any edit to its length, and
# test_grade.py's DR-126C block compares it row by row against the preserved
# client JSON with its two corrections applied. New clustering candidates belong
# in AI_VOCABULARY above; both lists feed the same B1 matcher, so an addition
# here still changes detection and still passes every behaviour test, which is
# exactly how DR-71 nearly shipped three phrases into a preserved record.
# Treat these as tentative clustering signals, not single-phrase proof.
# Mae, 2026-09-18: two published rows are typos of real phrases, and a typo
# matches nothing a writer wrote. The preserved client JSON keeps what GPTZero
# published; this list holds the corrections the checks match on. Row 25
# "a serf reminder" is "a stark reminder", which is already row 3, so the
# correction folds into it and the list is 99 rows. Row 57 "despite the face" is
# "despite the fact".
GPTZERO_AI_PHRASES = tuple(word_lists.get_list(_word_lists, "gptzero_ai_phrases"))


def _assert_gptzero_payload_frozen():
    """Fail at import if the frozen GPTZero payload has been edited.

    The row count is the cheap half of the guard; test_grade.py's DR-126C block
    holds the exact contents against the preserved client JSON.
    """
    if len(GPTZERO_AI_PHRASES) != 99:
        raise RuntimeError(
            f"GPTZERO_AI_PHRASES is a frozen 99-row GPTZero payload (100 published "
            f"rows with GPTZERO_SOURCE_CORRECTIONS applied, which folds one row into "
            f"an existing one) but now has {len(GPTZERO_AI_PHRASES)} rows. Add new "
            f"clustering candidates to AI_VOCABULARY instead."
        )


_assert_gptzero_payload_frozen()

KOBAK_EXCESS_WORDS_PATH = "kobak-excess-words.csv"
# DR-84: Brysbaert, Warriner and Kuperman concreteness norms, 39,954 English
# lemmas rated 1 (fully abstract) to 5 (fully concrete) by human raters.
CONCRETENESS_WORDS_PATH = "brysbaert-concreteness.csv"
KOBAK_IGNORED_STYLE_POS = code_labels.KOBAK_IGNORED_STYLE_POS
KOBAK_IGNORED_STYLE_WORDS = word_lists.get_set(_word_lists, "kobak_ignored_style_words")
BIOMEDICAL_DOMAIN_TERMS = word_lists.get_set(_word_lists, "biomedical_domain_terms")


def _load_kobak_excess_vocab():
    """Load Kobak et al. excess-vocabulary annotations from the skill data file."""
    path = Path(__file__).resolve().parent.parent / "references" / KOBAK_EXCESS_WORDS_PATH
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as f:
        rows = []
        for row in csv.DictReader(f):
            word = row.get("word", "").strip().lower()
            if word:
                rows.append({
                    "word": word,
                    "type": row.get("type", "").strip().lower(),
                    "part_of_speech": row.get("part_of_speech", "").strip().lower(),
                })
        return rows



def _load_concreteness_norms():
    """Load Brysbaert et al. concreteness ratings from the skill data file."""
    path = Path(__file__).resolve().parent.parent / "references" / CONCRETENESS_WORDS_PATH
    if not path.exists():
        return {}
    norms = {}
    with path.open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            word = row.get("word", "").strip().lower()
            score = row.get("concreteness", "").strip()
            if word and score:
                try:
                    norms[word] = float(score)
                except ValueError:
                    continue
    return norms


CONCRETENESS_NORMS = _load_concreteness_norms()
CONCRETENESS_TOKEN_RE = re.compile(r"[a-z']+")
# Function words are rated as maximally abstract by the norms ("the" 1.43,
# "a" 1.46, "because" 1.22) and swamp the mean, so the measure would track
# function-word density rather than whether the writer names things. Excluding
# them widens the separation on the project corpora from 32 to 38 points.
CONCRETENESS_STOPWORDS = frozenset(word_lists.get_list(_word_lists, "concreteness_stopwords"))


KOBAK_EXCESS_VOCAB = _load_kobak_excess_vocab()
KOBAK_STYLE_WORDS = {
    row["word"]
    for row in KOBAK_EXCESS_VOCAB
    if "style" in row["type"]
    and row["part_of_speech"] not in KOBAK_IGNORED_STYLE_POS
    and row["word"] not in KOBAK_IGNORED_STYLE_WORDS
}
KOBAK_CONTENT_WORDS = {
    row["word"]
    for row in KOBAK_EXCESS_VOCAB
    if "content" in row["type"]
}

# Exact-boundary, inflected, and context-sensitive vocabulary patterns.
# DR-165: Yakura et al. GPT-preferred vocabulary, measured on written human
# prose against its model-edited counterpart. Clustering candidates only, so
# none fires alone.
#
# DR-165A: every word is approved on a corpus count taken over its
# inflection family, so every word matches its family here. The first pass
# put most of these in the substring-matched AI_VOCABULARY, which caught
# some inflections by accident and none of the rest, and matched inside
# host words such as `Inquiryless`. Word boundaries are load-bearing:
# `akin` alone sits inside making, taking and speaking 164 times across the
# project corpora. Families are inflection-only, never derivational, so
# `craftsmanship`, `comprehension`, `discernible`, `escalation` and
# `unreadable` stay clear.
#
# `swift` is deliberately absent. `_find_ai_words` lowercases before
# matching, so no pattern here can tell the adjective from `Taylor Swift`,
# `Apple Swift`, or the SWIFT banking acronym. `polish` carries the same
# collision with the nationality and was added anyway on the ruling; the
# project corpora contain no nationality use.
# 2026-07-26: added on the project-corpus measurement, which runs
# `clarity` 3.7x and `polish` 3.6x more often per 1000 words in
# generated prose than human. `readable` runs 3.0x on one occurrence
# each way.
# "actually" as filler intensifier (not "actually happened", "actually did")
# "land/lands" as metaphor for reception (not physical land)
# "surface" as metaphor for appearing/becoming visible, not physical surface
# "hidden" when inflating significance of the ordinary
# "move/moves" as meta-rhetoric about writing/argument (not literal motion)
def _build_ai_vocabulary_regex():
    surface_forms = word_lists.get_map(_word_lists, "surface_verb_forms")
    frame_words = word_lists.get_map(_word_lists, "ai_vocab_frame_words")
    surface_dets = "|".join(word_lists.get_list(_word_lists, "surface_discourse_determiners"))
    surface_nouns = "|".join(word_lists.get_list(_word_lists, "surface_discourse_nouns"))
    hidden_nouns = "|".join(word_lists.get_list(_word_lists, "hidden_abstract_nouns"))
    move_adj = "|".join(word_lists.get_list(_word_lists, "move_qualifying_adjectives"))
    move_demo = "|".join(word_lists.get_list(_word_lists, "move_demonstrative_phrases"))
    make_forms = "|".join(word_lists.get_list(_word_lists, "make_verb_forms"))
    sections = _rows_by_section(
        word_lists.get_rows(_word_lists, "ai_vocabulary_patterns"),
        lambda row: row["pattern"],
    )
    return [
        r"\b(?:" + "|".join(word_lists.get_alternatives(_word_lists, "ai_vocabulary_standalone_patterns")) + r")\b",
        r"\b(?:" + "|".join(word_lists.get_alternatives(_word_lists, "ai_vocabulary_inflected_patterns")) + r")\b",
        *sections.get("align_and_land", []),
        rf"\b{surface_forms['present']} in (?:{surface_dets}) (?:{surface_nouns})\b",
        *sections.get("surfaced_as", []),
        rf"\b{surface_forms['past']} in (?:{surface_dets}) (?:{surface_nouns})\b",
        *sections.get("surface_clauses", []),
        rf"\b{frame_words['hidden']} (?:{hidden_nouns})\b",
        *sections.get("move_subject", []),
        rf"\b(?:{move_adj}) {frame_words['moves_opt']}\b",
        rf"\b(?:{make_forms}) (?:{move_demo}) {frame_words['move']}\b",
        *sections.get("watch_move", []),
    ]


AI_VOCABULARY_REGEX = _build_ai_vocabulary_regex()

# Exact term families from Kousha and Thelwall's Table 1. These support the
# document-wide distinct-family rule; they do not replace the broader B1 list.
KOUSHA_THELWALL_TERM_FAMILY_REGEX = tuple(
    (row["term"], row["pattern"])
    for row in word_lists.get_rows(_word_lists, "kousha_thelwall_term_families")
)

# Nouns that can head the subject of the metaphor were a hand-written list of
# nineteen, so "the rebuttal lands" went undetected while "the argument lands"
# did not. The subject slot is open here and the concreteness norms already
# loaded above decide it: a word rated as an idea lands as a figure of speech,
# and a word rated as a thing lands literally.
# Approved by Mae, 2026-09-11.
NONLITERAL_LAND_SUBJECT_CUT = 4.15

# The norms rate a word's everyday sense, and for these that sense is a thing
# you can hold: a fishing hook, a page of paper, a letter in an envelope. Every
# one of them is also a thing a reader receives, and that is the sense the
# check is about, so they are held on the idea side.
NONLITERAL_LAND_SUBJECT_WRITING_WORDS = frozenset(word_lists.get_list(_word_lists, "land_writing_subjects"))

# The idea side of the norms, resolved once here so the browser engine and the
# popup both read one list rather than three copies of the cut. A word the
# norms never rated is absent, which is what keeps a person's name out: they
# rate no names, and "Sarah landed the role" is not a metaphor.
NONLITERAL_LAND_SUBJECT_ABSTRACT = frozenset(NONLITERAL_LAND_SUBJECT_WRITING_WORDS) | frozenset(
    word
    for word, score in CONCRETENESS_NORMS.items()
    if score < NONLITERAL_LAND_SUBJECT_CUT
    # A two-word rating can never be the single token before the verb.
    and " " not in word
)

# Bare "land" is usually the noun: arable land, the promised land. It reads as
# the verb only when a modal or do-support is holding the tense in front of it,
# which is the shape of "Does the point land?".
# A coordinated subject takes the plural verb: "the feedback and the
# critique land well" is finite, not a noun phrase.
NONLITERAL_LAND_BARE_LICENCE = re.compile(
    r"(?:\b(?:" + "|".join(word_lists.get_list(_word_lists, "feature_question_auxiliaries"))
    + r")\s+|\band\s+|&\s+)(?:(?:" + "|".join(word_lists.get_list(_word_lists, "bare_land_determiners")) + r")\s+)?$",
    re.IGNORECASE,
)

# "land" and "lands" are both the verb and the noun. A finite verb straight
# after them settles it: "tribal lands are protected" is a noun phrase, and so
# is "the business land was rezoned"; "the argument lands well" is not.
NONLITERAL_LAND_PLURAL_NOUN = re.compile(
    r"^\s+(?:" + "|".join(word_lists.get_list(_word_lists, "land_noun_followers")) + r")\b",
    re.IGNORECASE,
)

# Function words and the verb's own forms never head a subject; excluding them
# stops "and lands", "not land" and "only lands" reading as one.
NONLITERAL_LAND_SUBJECT_STOPWORDS = frozenset(word_lists.get_list(_word_lists, "land_subject_stopwords"))


def _nonliteral_land_subject_is_abstract(word):
    """Whether a subject noun names an idea rather than a thing you can point at."""
    lowered = word.lower()
    if lowered in NONLITERAL_LAND_SUBJECT_STOPWORDS:
        return False
    for form in _nonliteral_land_singulars(lowered):
        if form in NONLITERAL_LAND_SUBJECT_ABSTRACT:
            return True
    return False


# The plural endings a singular is read back from, in order, as (ending, the stem's required ending or "" for
# any, what replaces the ending). Only a sibilant stem takes -es: churches, buses, boxes. Without that guard
# "planes" reduces to "plan" and a plane starts landing figuratively. The app's Land rewrite reads these rows.
NONLITERAL_LAND_SINGULAR_ENDINGS = tuple(
    (row["ending"], row.get("stem_ending", ""), row.get("replacement", ""))
    for row in word_lists.get_rows(_word_lists, "land_singular_endings")
)


def _nonliteral_land_singulars(word):
    """The word, then the singulars a plural of it could have come from."""
    yield word
    for ending, stem_ending, replacement in NONLITERAL_LAND_SINGULAR_ENDINGS:
        if word.endswith(ending) and word[:-len(ending)].endswith(stem_ending):
            yield word[:-len(ending)] + replacement


_land_forms = word_lists.get_map(_word_lists, "nonliteral_land_verbs")
_NONLITERAL_LAND_VERB = _land_forms["bare"]
_SURFACE_FORMS = word_lists.get_map(_word_lists, "surface_verb_forms")


# Bare "land" after its own auxiliary and "not" is the verb, whatever comes
# before the subject: "the joke did not land", "the point won't land".
NONLITERAL_LAND_AUX_LICENCE = re.compile(
    r"\b(?:(?:" + "|".join(word_lists.get_list(_word_lists, "feature_question_auxiliaries"))
    + r")(?:\s+not|n't)|" + "|".join(word_lists.get_list(_word_lists, "negative_land_contractions"))
    + rf")\s+{_NONLITERAL_LAND_VERB}$",
    re.IGNORECASE,
)

# Each pattern captures its subject in group 1 so the norms can judge it.
# U26.D49 H12: perfect, progressive and negative forms of the same verb.
_land_neg_modals = "|".join(word_lists.get_list(_word_lists, "feature_question_auxiliaries"))
_land_neg_contractions = "|".join(word_lists.get_list(_word_lists, "negative_land_contractions"))
NONLITERAL_LAND_SUBJECT = [
    *word_lists.get_alternatives(_word_lists, "land_subject_patterns"),
    rf"\b([a-z]{{2,}})\s+(?:(?:{_land_neg_modals})(?:\s+not|n't)|{_land_neg_contractions})\s+{_NONLITERAL_LAND_VERB}\b",
    rf"\b([a-z]{{2,}})\s+not\s+{_NONLITERAL_LAND_VERB}\b",
]


def _build_land_and_surface_patterns():
    subjects = "|".join(word_lists.get_list(_word_lists, "land_metaphor_subjects"))
    preps = "|".join(word_lists.get_list(_word_lists, "land_target_prepositions"))
    targets = "|".join(word_lists.get_list(_word_lists, "land_rubric_targets"))
    pronouns = "|".join(word_lists.get_list(_word_lists, "subject_pronouns"))
    audience = "|".join(word_lists.get_list(_word_lists, "land_audience_nouns"))
    dets = "|".join(word_lists.get_list(_word_lists, "surface_discourse_determiners"))
    ext_nouns = "|".join(word_lists.get_list(_word_lists, "surface_extended_discourse_nouns"))
    guides = "|".join(word_lists.get_list(_word_lists, "roadmap_guide_nouns"))
    links = "|".join(word_lists.get_alternatives(_word_lists, "roadmap_linking_phrases"))
    metaphors = "|".join(word_lists.get_list(_word_lists, "roadmap_metaphor_nouns"))
    terrain_preps = "|".join(word_lists.get_list(_word_lists, "roadmap_metaphor_prepositions"))
    terrain = "|".join(word_lists.get_list(_word_lists, "roadmap_terrain_nouns"))
    team_dets = "|".join(word_lists.get_list(_word_lists, "roadmap_team_determiners"))
    rm_subj = "|".join(word_lists.get_list(_word_lists, "negative_parallelism_singular_deictics"))
    rm_cop = "|".join(word_lists.get_list(_word_lists, "report_be_forms"))
    rm_art = "|".join(word_lists.get_list(_word_lists, "viewpoint_articles"))
    rm_words = word_lists.get_map(_word_lists, "roadmap_frame_words")
    return [
        rf"\b(?:{subjects})\s+{_land_forms['past']} (?:{preps}) (?:the |a |an )?(?:{targets})\b",
        rf"\bwhere (?:{pronouns})\s+{_land_forms['past']} (?:{preps}) (?:the |a |an )?(?:{targets})\b",
        rf"\b{_land_forms['inflected']} with (?:the )?(?:{audience})\b",
        rf"\b{_SURFACE_FORMS['present']} in (?:{dets}) (?:{ext_nouns})\b",
        rf"\b{_SURFACE_FORMS['past']} in (?:{dets}) (?:{ext_nouns})\b",
        *word_lists.get_alternatives(_word_lists, "land_and_surface_patterns"),
        (
            rf"\b(?:{guides})\b[^.!?\n]{{0,80}}\b(?:{links})\s+(?:a\s+)?(?:{metaphors})\s+"
            rf"(?:{terrain_preps})\s+(?:the\s+)?(?:[a-z-]+\s+){{0,2}}(?:{terrain})\b"
        ),
        rf"\b(?:{rm_subj})\s+(?:{rm_cop})\s+(?:{rm_art})\s+{rm_words['roadmap']}\s+for\s+(?:{team_dets})\s+{rm_words['team']}\b",
    ]


# The destination proves this one on its own, so its subjects stay listed:
# a paper or a score is a thing, and it still lands on a scale figuratively.
# U26.D49 H12: the recorded "a roadmap for the team" frame.
NONLITERAL_LAND_SURFACE = _build_land_and_surface_patterns()

# Broad set: catches both the obvious ("let that sink in") and the subtler
# framing moves ("the reason is straightforward", "what's strange is")
# U26.D49 G7: the hidden-truth prefix with its copula, so the claim after it can stay.
# DR-135C: source-defined false-exclusivity hooks.
# DR-135D: source-defined manufactured-urgency hooks.
# DR-135H: false-agency, reveal-pivot, escalation, and sentence-template
# formulas routed to the existing manufactured-insight check.
# The span starts at "Enter", not the full stop before it, so the button
# can cut the sentence (Mae, 2026-09-14). Python lookbehind is fixed
# width, so each whitespace run length after the stop gets its own.
# The recorded widths cover whitespace runs up to 12 characters.
# Explicit lesson/revelation frames. Concrete instruction such as
# "the manual taught me how to..." stays outside this family.
def _build_manufactured_insight():
    enter = _alt_group(word_lists.get_list(_word_lists, "insight_enter_triggers"))
    enter_lookbehinds = "|".join(rf"(?<=[.!?]\s{{{n}}})" for n in range(1, 13))
    dets = "|".join(word_lists.get_list(_word_lists, "insight_aphorism_determiners"))
    frame = _alt_group(word_lists.get_list(_word_lists, "insight_aphorism_frame_words"))
    exp_nouns = "|".join(word_lists.get_list(_word_lists, "insight_experience_nouns"))
    lesson_verb = _alt_group(word_lists.get_list(_word_lists, "insight_lesson_verbs"))
    lesson_rows = word_lists.get_rows(_word_lists, "insight_lesson_determiners")
    bare_det = "|".join(r["word"] for r in lesson_rows if r["bare"])
    what_det = "|".join(r["word"] for r in lesson_rows if r["what_clause"])
    noun_det = "|".join(r["word"] for r in lesson_rows if r["pre_noun"])
    clause = r"[^.!?\n]{1,80}"
    sections = _rows_by_section(
        word_lists.get_rows(_word_lists, "manufactured_insight_patterns"),
        lambda row: (row["subtype"], row["pattern"] + (" " if row.get("trailing_space") else "")),
    )
    return [
        *sections.get("core_frames", []),
        ("hidden-truth", rf"(?:(?<=^)|{enter_lookbehinds}){enter}\s*:\s*[^.!?\n]{{1,80}}"),
        *sections.get("is_the_new", []),
        ("aphorism-template", rf"\b(?:{dets}) {clause} {frame} (?:{dets}) {clause}"),
        *sections.get("middle_aphorisms", []),
        ("retrospective-lesson", rf"\b(?:{bare_det}|(?:{noun_det}) (?:{exp_nouns})) {lesson_verb} that\b"),
        ("retrospective-lesson", rf"\bwhat (?:{what_det}|(?:{noun_det}) (?:{exp_nouns})) {lesson_verb} was\b"),
        *sections.get("closing_lessons", []),
    ]


MANUFACTURED_INSIGHT = _build_manufactured_insight()


def _build_performed_candour():
    candour_words = word_lists.get_map(_word_lists, "candour_lead_adverbs")
    possessives = "|".join(word_lists.get_list(_word_lists, "candour_possessives"))
    honest_nouns = "|".join(word_lists.get_list(_word_lists, "candour_honest_nouns"))
    honestly_followers = "|".join(word_lists.get_list(_word_lists, "candour_honestly_followers"))
    honestly_prefix = r'(?:(?<=^)|(?<=[.!?]\s)|(?<=[“"\n]))'
    sections = _rows_by_section(
        word_lists.get_rows(_word_lists, "performed_candour_patterns"),
        lambda row: (row["subtype"], row["pattern"]),
    )
    return [
        *sections.get("opening_honesty", []),
        ("honesty", rf"\b(?:{possessives}) {candour_words['honest']} (?:{honest_nouns})(?:\s+is|\s*:)?"),
        *sections.get("later_candour", []),
        ("honesty", honestly_prefix + rf"{candour_words['honestly']}\b(?=\s+(?:{honestly_followers})\b)"),
    ]


# DR-135G: source-defined performed-vulnerability frames.
PERFORMED_CANDOUR = _build_performed_candour()


# Mae, 2026-09-14: the engagement, no-code weekend and scarcity additions.
def _social_post_patterns():
    patterns = {}
    tc_rows = []
    for row in word_lists.get_rows(_word_lists, "social_post_patterns"):
        if row["subtype"] == "time_compression":
            patterns.setdefault("time_compression", [])
            tc_rows.append(row)
        else:
            patterns.setdefault(row["subtype"], []).append(row["pattern"])
    tc_sections = _rows_by_section(tc_rows, lambda row: row["pattern"])
    unit_rows = word_lists.get_rows(_word_lists, "time_compression_units")
    all_units = "|".join(r["pattern"] for r in unit_rows)
    short_units = "|".join(r["pattern"] for r in unit_rows if r["short_target"])
    tc_words = word_lists.get_map(_word_lists, "time_compression_frame_words")
    patterns["time_compression"] = [
        *tc_sections.get("before_duration_pair", []),
        rf"{tc_words['before']} \d+(?:\+)? (?:{all_units}) {tc_words['after']} \d+(?:\+)? (?:{short_units})",
        *tc_sections.get("after_duration_pair", []),
    ]
    return patterns


FORMULAIC_SOCIAL_POST_PATTERNS = _social_post_patterns()

# U26: standalone greetings/sign-offs approved by Mae.
# U12.D13.7: additions explicitly approved by Mae, 2026-09-13.
# DR-113 residue families (2026-07-17)
# Soft offer-to-continue variants
COLLABORATIVE_ARTIFACTS = [
    (row["subtype"], row["pattern"])
    for row in word_lists.get_rows(_word_lists, "collaborative_artifact_patterns")
]

PROMOTIONAL = word_lists.get_list(_word_lists, "promotional_words")

def _build_promotional_patterns():
    quant = "|".join(word_lists.get_list(_word_lists, "promotional_quantifiers"))
    challenges = "|".join(word_lists.get_list(_word_lists, "promotional_challenge_nouns"))
    becoming = "|".join(word_lists.get_alternatives(_word_lists, "promotional_becoming_forms"))
    modals = "|".join(word_lists.get_list(_word_lists, "promotional_modal_helpers"))
    infinitives = "|".join(word_lists.get_list(_word_lists, "promotional_modal_infinitives"))
    upside = "|".join(word_lists.get_list(_word_lists, "promotional_opportunity_nouns"))
    sections = _rows_by_section(
        word_lists.get_rows(_word_lists, "promotional_patterns"),
        lambda row: row["pattern"],
    )
    return [
        *sections.get("lead_claims", []),
        rf"\b(?:{quant})\s+(?:{challenges})\s+(?:{becoming}|(?:{modals})\s+(?:{infinitives}))\s+(?:an?\s+)?(?:{upside})\b",
        *sections.get("performance_claims", []),
    ]


PROMOTIONAL_PATTERNS = _build_promotional_patterns()

# DR-71: FAID Figure 5 novelty and impact openers recurring across three
# Gemini variants on arXiv-style prompts.
SIGNIFICANCE_INFLATION = word_lists.get_list(_word_lists, "significance_words")


def _build_significance_frames():
    emph = "|".join(word_lists.get_list(_word_lists, "significance_emphasis_verbs"))
    val = "|".join(word_lists.get_list(_word_lists, "significance_value_nouns"))
    pron = "|".join(word_lists.get_list(_word_lists, "subject_pronouns"))
    contr = "|".join(word_lists.get_list(_word_lists, "behind_copula_contractions"))
    cop = "|".join(word_lists.get_list(_word_lists, "behind_copula_forms"))
    cond = word_lists.get_map(_word_lists, "behind_condition_words")
    triggers = "|".join(word_lists.get_alternatives(_word_lists, "debate_trigger_verbs"))
    scope_rows = word_lists.get_rows(_word_lists, "debate_scope_adjectives")
    broad_adj = "|".join(r["adjective"] for r in scope_rows if r["modifies_policy"])
    policy_mod = "|".join(r["adjective"] for r in scope_rows if not r["modifies_policy"])
    topics = "|".join(word_lists.get_alternatives(_word_lists, "debate_topic_nouns"))
    about_preps = "|".join(word_lists.get_list(_word_lists, "debate_about_prepositions"))
    dur_rows = word_lists.get_rows(_word_lists, "enduring_duration_adjectives")
    leg_rows = word_lists.get_rows(_word_lists, "enduring_legacy_nouns")
    leg_all = "|".join(r["noun"] for r in leg_rows)
    leg_enduring = "|".join(r["noun"] for r in leg_rows if r["with_enduring"])
    endure_group = "|".join(
        rf"{r['adjective']}\s+(?:{leg_all if r['has_legacy'] else leg_enduring})"
        for r in dur_rows
    )
    subj = rf"(?:{pron})(?:'(?:{contr})| (?:{cop}))"
    behind_gap = r"[^.!?\n]{1,100}"
    sections = _rows_by_section(
        word_lists.get_rows(_word_lists, "significance_patterns"),
        lambda row: row["pattern"],
    )
    return [
        rf"\b(?:{emph}) the (?:{val}) of\b",
        *sections.get("underscore_importance", []),
        rf"\bif {subj} {cond['still']} {behind_gap},? {subj} {cond['already_behind']}\b",
        rf"\b(?:{triggers})\s+(?:(?:{broad_adj})\s+)?(?:{policy_mod}\s+)?(?:{topics})\s+(?:{about_preps})\b",
        *sections.get("broader_contribution", []),
        rf"\b(?:{endure_group})\b",
        *sections.get("stage_and_shift", []),
    ]


# Mae, 2026-09-14: every person and contraction ("you are", "they're").
# Mae, 2026-09-14 (answer 6): the "it" form too ("If it's still using fax machines, it's already behind.").
# 2026-08-21: significance frames the fix guidance named but the check
# missed; corpus deltas recorded for that date.
SIGNIFICANCE_EMPHASIS_FRAMES = _build_significance_frames()

# A passive "was featured in" is coverage, not a copula avoided (A2 owns it).
COPULA_AVOIDANCE = word_lists.get_alternatives(_word_lists, "copula_avoidance_patterns")

# 2026-10-28 (owner's decision, U11 B2): the base form "feature" after a modal or under do-support, in
# statements, negations and questions, counted with COPULA_AVOIDANCE by copula_pattern_spans. They are
# kept apart, with a leading underscore, for the same reason as _COPULA_LEAD_RE below: the generated watch
# lists render the COPULA_AVOIDANCE catalogue as phrase chips, and these are sentence shapes (a subject in
# front of the modal, a subject between the auxiliary and the verb) whose chip text cannot be generated.
# A modal needs a word before it (its subject), never a
# question word ("Can feature flags be removed?", "How can feature flags help?" are the noun), and
# never the month or a noun "can" or "will" ("In May feature writers met", "the will"); do-support in
# a statement needs its negation ("does not feature"); a question needs a subject between the
# auxiliary and "feature" and an object after it that opens with a determiner or a number, or is a
# plural that ends the clause ("Does the hotel feature a pool?", "Do the rooms feature balconies?"; not
# "Does the main feature work?" or "Did the new feature flags work?", where "feature flags" is a noun
# compound, and so not "Will the show feature live music?" either, which only a parse would tell
# apart). No form matches before a hyphen ("We will feature-flag the rollout"; U11 unit-end review,
# 2026-10-29). The modal form needs a word after "feature": a verb takes an object, a phrase or an
# adverb, while "It is a tin can feature." ends on the noun. The skill's tagger cannot tell them apart
# (it tags that "can" MD and that "feature" VB), so the test is the clause end, in both runtimes.
def _build_feature_verb_base():
    prec = "".join(rf"(?<!\b{w} )" for w in word_lists.get_list(_word_lists, "feature_preceder_exclusions"))
    modals = "|".join(word_lists.get_list(_word_lists, "modal_auxiliaries"))
    neg_modals = "|".join(word_lists.get_list(_word_lists, "feature_negated_modals"))
    modal_adv = "|".join(word_lists.get_list(_word_lists, "feature_modal_adverbs"))
    do_aux = "|".join(word_lists.get_list(_word_lists, "finite_do_forms"))
    do_adv = "|".join(word_lists.get_list(_word_lists, "feature_do_adverbs"))
    film_guard = "(?! " + "| ".join(word_lists.get_list(_word_lists, "feature_film_nouns")) + ")"
    q_aux = "|".join(word_lists.get_list(_word_lists, "feature_question_auxiliaries"))
    pron = "|".join(word_lists.get_list(_word_lists, "subject_pronouns"))
    subj_det = "|".join(word_lists.get_list(_word_lists, "feature_subject_determiners"))
    obj_det = "|".join(word_lists.get_list(_word_lists, "feature_object_determiners"))
    sing_s = "|".join(word_lists.get_list(_word_lists, "feature_singular_s_words"))
    verb = _alt_group(word_lists.get_list(_word_lists, "feature_target_verb"))
    return [
        (
            rf"(?<=\w ){prec}\b(?:{modals}|{neg_modals})(?: not)?(?: (?:{modal_adv}))? "
            rf"{verb}\b(?![-‐]){film_guard}(?!\s*(?:[.!?;:,)\]]|$))"
        ),
        rf"\b(?:{do_aux})(?: not|n't)(?: (?:{do_adv}))? {verb}\b(?![-‐]){film_guard}",
        (
            rf"\b(?:{q_aux})(?:n't)? (?:{pron}|(?:{subj_det}|[a-z]+'s?)(?: [a-z][a-z-]*){{1,3}}) "
            rf"{verb}\b(?![-‐]){film_guard}(?= (?:{obj_det}|[0-9])\b| "
            rf"(?!(?:{sing_s})\b)[a-z]+s\b(?=\s*(?:[?.!,;:)\]\"”’']|$)))"
        ),
    ]


_COPULA_FEATURE_BASE = _build_feature_verb_base()

# Documented transitions the check previously never fired on
# (Grammarly C04/C05, Guo C13, AI for Lifelong Learners C06/C07).
# DR-16A: source-defined filler frames routed through the existing check.
_filler_worth_verbs = "|".join(word_lists.get_alternatives(_word_lists, "metadiscourse_worth_verbs"))
_framing_worth = _alt_group(word_lists.get_list(_word_lists, "framing_worth_adjectives"))
_filler_sections = _rows_by_section(
    word_lists.get_rows(_word_lists, "filler_phrase_patterns"),
    lambda row: (row["subtype"], row["pattern"]),
)
FILLER_PHRASES = [
    *_filler_sections.get("lead_fillers", []),
    ("metadiscourse", rf"(?:it is\s+)?{_framing_worth}\s+(?:{_filler_worth_verbs})\b"),
    *_filler_sections.get("trailing_fillers", []),
]

# DR-16A: source-defined generic wrap-up, praise, and sales endings.
# DR-21F: sales endings and reader address in generated news copy.
# Mae, 2026-09-14: a stock closing.
GENERIC_CONCLUSIONS = word_lists.get_alternatives(_word_lists, "generic_conclusion_patterns")

def _build_distinction_opener_source():
    patterns = [
        r"\bwith (?:" + "|".join(word_lists.get_list(_word_lists, "singular_demonstratives")) + rf") {row['noun']} {row['tail']}\b"
        for row in word_lists.get_rows(_word_lists, "distinction_opener_phrases")
    ]
    return patterns[0] if len(patterns) == 1 else "(?:" + "|".join(patterns) + ")"


_DISTINCTION_OPENER_RE_SOURCE = _build_distinction_opener_source()

_exposition_ordinals = "|".join(word_lists.get_list(_word_lists, "exposition_ordinals"))
_exposition_verbs = "|".join(word_lists.get_list(_word_lists, "exposition_verbs"))
_exposition_subjects = "|".join(word_lists.get_list(_word_lists, "exposition_subjects"))
_exposition_lets = _alt_group(word_lists.get_list(_word_lists, "conversational_lets_contractions"))

# DR-21E: the text announcing its own plan before making it.
SOFT_SCAFFOLD_PHRASES = [
    *word_lists.get_alternatives(_word_lists, "soft_scaffold_patterns"),
    _DISTINCTION_OPENER_RE_SOURCE,
    rf"\b(?:{_exposition_ordinals}),?\s+(?:{_exposition_subjects})(?:'ll| will)\s+(?:{_exposition_verbs})\b",
    rf"\b(?:{_exposition_ordinals}),?\s+{_exposition_lets}\s+(?:{_exposition_verbs})\b",
]


def _build_report_scaffold_openers():
    articles = "|".join(word_lists.get_list(_word_lists, "report_article_openers"))
    mods = "|".join(f"{w} " for w in word_lists.get_list(_word_lists, "report_priority_modifiers"))
    nouns = "|".join(word_lists.get_list(_word_lists, "report_priority_nouns"))
    frame = word_lists.get_map(_word_lists, "report_frame_words")
    be_forms = "|".join(word_lists.get_list(_word_lists, "report_be_forms"))
    bodies = "|".join(word_lists.get_list(_word_lists, "report_body_nouns"))
    verbs = "|".join(word_lists.get_list(_word_lists, "report_review_verbs"))
    also = _alt_group(word_lists.get_list(_word_lists, "framing_optional_adverbs"))
    return [
        rf"^(?:{articles}) (?:{mods})?(?:{nouns})(?: {frame['of_work']})? (?:{be_forms})\b",
        rf"^the (?:{bodies}) {also} (?:{verbs})\b",
        *word_lists.get_alternatives(_word_lists, "report_scaffold_openers"),
    ]


REPORT_SCAFFOLD_OPENERS = _build_report_scaffold_openers()

BLAND_CRITICAL_TEMPLATE = word_lists.get_alternatives(_word_lists, "critical_template_patterns")

TIDY_PARAGRAPH_ENDINGS = word_lists.get_alternatives(_word_lists, "tidy_paragraph_endings")
# The shared distinction follows the care qualification and precedes the final qualification.
TIDY_PARAGRAPH_ENDINGS.insert(-1, _DISTINCTION_OPENER_RE_SOURCE)

# Structural paragraph closures that do not need a stock summary label.  Keep
# this deliberately narrower than a general copular-sentence detector: the
# complement must name an abstract interpretation, or both sides of a compact
# semicolon construction must be independent clauses with their own linking
# verb.  Individual candidates remain below the document-level threshold.
TIDY_ABSTRACT_COMPLEMENT = (
    r"(?:[a-z-]+(?:" + "|".join(word_lists.get_list(_word_lists, "tidy_abstract_suffixes")) + ")|"
    + "|".join(word_lists.get_list(_word_lists, "tidy_abstract_complements")) + ")"
)
TIDY_ABSTRACT_CLOSURE = re.compile(
    r"^(?:" + "|".join(word_lists.get_list(_word_lists, "tidy_closure_subjects")) + r")(?:\s+[a-z’'-]+){0,4}\s+"
    + r"(?:" + "|".join(word_lists.get_list(_word_lists, "tidy_closure_verbs")) + r")\s+(?:"
    + "|".join(phrase + r"\s+" for phrase in word_lists.get_list(_word_lists, "tidy_closure_emphasis"))
    + r")(?:an?\s+|the\s+)?(?:[a-z-]+\s+){0,2}"
    + TIDY_ABSTRACT_COMPLEMENT + r"\b",
    re.IGNORECASE,
)
TIDY_BALANCED_LINKING_VERB = re.compile(
    r"\b(?:" + "|".join(word_lists.get_alternatives(_word_lists, "tidy_linking_verbs"))
    + r"|(?:" + "|".join(word_lists.get_list(_word_lists, "tidy_sense_modals")) + r")?\s*(?:"
    + "|".join(word_lists.get_alternatives(_word_lists, "tidy_sense_verbs")) + r"))\b",
    re.IGNORECASE,
)
# In the order the catalogue's line shows them.
TIDY_SUBORDINATORS = tuple(word_lists.get_list(_word_lists, "tidy_subordinators"))

def _build_false_concession_patterns():
    critic_rows = word_lists.get_rows(_word_lists, "concession_critic_nouns")
    critics_lead = "|".join(r["noun"] for r in critic_rows if r["lead"])
    critics_second = "|".join(r["noun"] for r in critic_rows if r["second"])
    supporter_rows = word_lists.get_rows(_word_lists, "concession_supporter_nouns")
    supporters = "|".join(r["noun"] for r in supporter_rows)
    supporters_no_other = "|".join(r["noun"] for r in supporter_rows if r["lead"])
    verb_rows = word_lists.get_rows(_word_lists, "concession_claim_verbs")
    critic_verbs = "|".join(r["verb"] for r in verb_rows if r["critic_verb"])
    supp_lead = "|".join(r["verb"] for r in verb_rows if r["supporter_lead"])
    supp_follow = "|".join(r["verb"] for r in verb_rows if r["supporter_follow"])
    return [
        ("both-sides", rf"\bwhile (?:{critics_lead}) (?:{critic_verbs})\b.{{0,160}}\b(?:{supporters}) (?:{supp_follow})\b"),
        ("both-sides", rf"\b(?:{supporters_no_other}) (?:{supp_lead})\b.{{0,160}}\bwhile (?:{critics_second}) (?:{critic_verbs})\b"),
        *((row["subtype"], row["pattern"]) for row in word_lists.get_rows(_word_lists, "false_concession_patterns")),
    ]


FALSE_CONCESSION_PATTERNS = _build_false_concession_patterns()

ORPHANED_DEMONSTRATIVE_VERBS = word_lists.get_list(_word_lists, "orphaned_demonstrative_verbs")

_placeholder_rows = word_lists.get_rows(_word_lists, "placeholder_patterns")
BROAD_IDENTIFIER_SOURCE = next(row["pattern"] for row in _placeholder_rows if row.get("broad_identifier"))

# DR-114 components 1-2 (2026-07-17): ChatGPT paste artifacts and
# possessive bracket labels.
# The whole ChatGPT token, ":contentReference[oaicite:0]{index=0}", so
# Remove takes all of it (Mae, 2026-09-14).
# DR-20A: publishing instructions and platform citation/rendering residue.
# Mae, 2026-09-14: the marker counts in its citation form only
# ("oai_citation:0"), not as a word in a sentence or a URL option.
# Mae, 2026-09-14 (answer 8): a marker counts in its citation form only,
# not as a word in a sentence ("Document grok_render_citation_card_json in
# the guide", "The attributableindex field").
_placeholder_markers = "|".join(word_lists.get_list(_word_lists, "placeholder_slot_markers"))
_placeholder_sections = _rows_by_section(_placeholder_rows, lambda row: (row["subtype"], row["pattern"]))
PLACEHOLDER_PATTERNS = [
    *_placeholder_sections.get("brace_slot", []),
    ("template-slot", rf"\[(?:{_placeholder_markers})[^\]]{{0,50}}\]"),
    *_placeholder_sections.get("other_placeholders", []),
]

RUBRIC_ECHO_PATTERNS = word_lists.get_alternatives(_word_lists, "rubric_echo_patterns")


# --- Utility ---

# Each case-changed copy a running check has made, mapped to the source it was made from.
# `_case_scope` forgets a check's copies when it returns, so nothing outlives the run.
_CASE_SOURCES = {}
_CASE_SCOPE_DEPTH = 0


def _register_case_source(derived, source):
    """Record that `derived` is `source` with ASCII case changed (offsets kept), so the sentence
    rule reads case from `source` (or from the source `source` itself was made from). A copy equal
    to that source, or one already recorded, is left as it is, and outside a `_case_scope` nothing
    is recorded, so no registration outlives the check that made it. Returns `derived`."""
    root = _CASE_SOURCES.get(source, source)
    if _CASE_SCOPE_DEPTH and derived != root and len(derived) == len(root) and derived not in _CASE_SOURCES:
        _CASE_SOURCES[derived] = root
    return derived


def _case_scope(function):
    """The copies `function` registers are forgotten when it returns."""
    from functools import wraps

    @wraps(function)
    def scoped(*args, **kwargs):
        global _CASE_SCOPE_DEPTH
        before = set(_CASE_SOURCES)
        _CASE_SCOPE_DEPTH += 1
        try:
            return function(*args, **kwargs)
        finally:
            _CASE_SCOPE_DEPTH -= 1
            for key in [key for key in _CASE_SOURCES if key not in before]:
                del _CASE_SOURCES[key]
    return scoped


def _split_at_boundaries(text):
    """`text` cut at every sentence boundary, the whitespace dropped (re.split's pieces)."""
    pieces, cursor = [], 0
    for start, end in _sentence_boundaries(text):
        pieces.append(text[cursor:start])
        cursor = end
    pieces.append(text[cursor:])
    return pieces


# A piece that does not start a sentence of its own (core/text.ts `joinsPrevious` is the twin):
#   - after a title, "vs.", legal "v." or "c." (circa): "Dr. Smith", "advice (noun) vs. advise",
#     "Lawrence v. Texas", "(c. 1941 - 2019)";
#   - after a single-letter list label: "b. hai-ts sa ka-n.";
#   - after a capital initial in a run of initials or before a lowercase word: "J. C. Penney's",
#     "Dr. D. B. Magee", "E. coli". A lone capital before a capital word still ends a sentence
#     ("as shown in Figure C. Users will"), and so does "I." ("Neither did I.");
#   - a piece of hashtags and symbols only: "Better safe than sorry! #Humor. 😊 #Bath", the dots of
#     a spaced ellipsis ("he waited . . . and left").
#   - a reference's parts: a lowercase Roman numeral chapter after a book abbreviation ("Matt. vii.
#     13, 14.", "Heb. x. 25."), a piece of numbers and punctuation only after such a chapter or a page
#     mark ("pp. 22-32."), or a parenthesised date or number in a citation ("Chief Justice of New
#     Zealand. (29 March 2023)."). "It was a civic. 2022.", "He scored 10. 2022." and "The vote was
#     close. vi. It ended." still end sentences.
_sentence_title_abbreviations = "|".join(
    word_lists.get_list(_word_lists, "sentence_title_abbreviations")
)
_ENDS_IN_TITLE = re.compile(r"(?:^|\W)(?:" + _sentence_title_abbreviations + r")\.$")
_ENDS_IN_LETTER = re.compile(r'(?:^|[\s(\["“‘])([^\W\d_])\.$')
_LIST_LABEL = re.compile(r'(?:^\s*|[\]):]\s*|\s{2,})[^\W\d_]\.$')
# A code fence is markup, never a continuation of the sentence before it.
_CODE_FENCE = re.compile(r'```|~~~')
_INITIAL_BEFORE = re.compile(
    r'(?:^|[\s(\["“‘])(?:[^\W\d_]|'
    + "|".join(word_lists.get_list(_word_lists, "title_before_initial"))
    + r")\.\s+[^\W\d_]\.$"
)
_STARTS_WITH_INITIAL = re.compile(r'[^\W\d_]\.(?:\s|$)')
_HASHTAG_TRAILER = re.compile(r'(?:#\w+|[^\w\s])+(?:\s+(?:#\w+|[^\w\s])+)*')
_ROMAN_CHAPTER = re.compile(r'[ivxlc]+\.(?:\s+\d.*)?')
_NUMBERS_ONLY = re.compile(r'(?=[^\d]*\d)[\d\s.,;:\-–]+')
_CITED_DATE = re.compile(r'\(\d[^()]*\)[.!?]?')
# A book abbreviation: a word of 2 to 7 letters, capital first and lowercase after, and a stop
# ("Matt.", "Heb.", "Eccles.", "Élie."). Case is read with str.isupper/islower, as `_ENDS_IN_LETTER`
# is, so any script's letters count (core/text.ts uses \p{Lu} and \p{Ll}).
_BOOK_WORD = r'(?:^|[\s"“(])([^\W\d_]{2,7})\.'
_ENDS_IN_BOOK = re.compile(_BOOK_WORD + r'$')
_ENDS_IN_CHAPTER = re.compile(_BOOK_WORD + r'\s+[ivxlc]+\.$')
_page_mark = _alt_group(word_lists.get_alternatives(_word_lists, "page_abbreviations"))
_ENDS_IN_PAGE_MARK = re.compile(r"(?:^|\W)" + _page_mark + r"\.$")
# A company suffix after "Co." or "Corp." continues the name ("Bennett, Coleman & Co. Ltd.").
_ENDS_IN_COMPANY = re.compile(
    r"(?:^|\W)(?:" + "|".join(word_lists.get_list(_word_lists, "company_abbreviations")) + r")\.$"
)
_COMPANY_SUFFIX = re.compile(
    r"(?:" + "|".join(word_lists.get_alternatives(_word_lists, "company_suffixes")) + r")\b"
)


def _is_book(match):
    return match is not None and match.group(1)[0].isupper() and match.group(1)[1:].islower()


def _ends_in_reference(previous):
    """Numbers continue a reference only after a book's chapter or a page mark; a year opening a
    line after prose is its own sentence ("They fell. 2022. Costs rose.", Mae, 2026-09-14)."""
    return _is_book(_ENDS_IN_CHAPTER.search(previous)) or _ENDS_IN_PAGE_MARK.search(previous) is not None


def _joins_previous(previous, piece):
    """Whether `piece` continues the sentence `previous` instead of starting one."""
    piece = piece.strip()
    if _ENDS_IN_TITLE.search(previous):
        return True
    letter = _ENDS_IN_LETTER.search(previous)
    if letter:
        # A lowercase letter is a list label only when it stands alone or after a bracket ("b.",
        # "[Intransitive verb] b.", "Variants: a.", or after a line break's spaces); a sentence ending in a one-letter word still ends ("… p q.").
        if not letter.group(1).isupper():
            if _LIST_LABEL.search(previous):
                return True
        elif letter.group(1) != "I" and (_INITIAL_BEFORE.search(previous) or _STARTS_WITH_INITIAL.match(piece)
                                       or (piece[:1].islower())):
            return True
    if _ENDS_IN_PAGE_MARK.search(previous) and piece[:1].isdigit():  # "p. 244"
        return True
    if _ENDS_IN_COMPANY.search(previous) and _COMPANY_SUFFIX.match(piece):
        return True
    if ((_ROMAN_CHAPTER.fullmatch(piece) and _is_book(_ENDS_IN_BOOK.search(previous))) or _CITED_DATE.fullmatch(piece)
            or (_NUMBERS_ONLY.fullmatch(piece) and _ends_in_reference(previous))):
        return True
    return bool(piece) and not _CODE_FENCE.search(piece) and _HASHTAG_TRAILER.fullmatch(piece) is not None


# Patterns split_sentences and the functions after it read, named so the app's build can read them from here.
_NEWLINE_RUN = re.compile(r'\n+')


# Each line-joined copy split_sentences is splitting, mapped to where its paragraphs start, so the sentence rule
# still reads a quotation as open in its paragraph only (PD-414); split_sentences forgets the copy when it returns.
_PARAGRAPH_STARTS = {}


def _joined_paragraph_starts(text):
    """Where each paragraph after the first starts in `text` with its newline runs joined to one space each."""
    runs = [(run.end(), len(run.group(0)) - 1) for run in _NEWLINE_RUN.finditer(text)]
    starts, removed, index = [], 0, 0
    for gap in _QUOTATION_PARAGRAPH_BREAK.finditer(text):
        while index < len(runs) and runs[index][0] <= gap.end():
            removed += runs[index][1]
            index += 1
        starts.append(gap.end() - removed)
    return starts


def split_sentences(text):
    """Split text into sentences (rough but usable)."""
    joined = _NEWLINE_RUN.sub(' ', text)
    registered = joined not in _PARAGRAPH_STARTS
    if registered:
        _PARAGRAPH_STARTS[joined] = _joined_paragraph_starts(text)
    try:
        sentences = []
        for piece in _split_at_boundaries(joined):
            if sentences and _joins_previous(sentences[-1], piece):
                sentences[-1] += ' ' + piece
            else:
                sentences.append(piece)
    finally:
        if registered:
            del _PARAGRAPH_STARTS[joined]
    return [s.strip() for s in sentences if s.strip()]


@_case_scope
def _lowered_pattern_matches(text, patterns, refuse=None):
    """Each pattern's matches in `text.lower()`, overlaps merged: `(start, end, slice)` in the
    lowered text. A watched word read as a noun is dropped, and so is any match `refuse(text_lower,
    match)` refuses."""
    text_lower = _register_case_source(text.lower(), text)
    candidates = [
        (match.start(), match.end())
        for entry in patterns
        for pat in (entry[1] if isinstance(entry, tuple) else entry,)
        for match in re.finditer(pat, text_lower)
        if not _reads_as_noun(text_lower, match.start(), match.end())
        and not (refuse is not None and refuse(text_lower, match))
    ]
    return _collapse_overlapping_matches(text_lower, candidates)


def count_pattern_matches(text, patterns):
    """Count total matches of regex patterns in text (case-insensitive)."""
    matches = [match for _, _, match in _lowered_pattern_matches(text, patterns)]
    return len(matches), matches


# --- List detectors (catalogue plan U7) ---------------------------------------
# A list detector returns source spans ({start, end, text}). A list matched in
# the lowered text is carried back to the source; the old check listed the
# lowered slices, and its bridge rebuilds them from the spans.


def source_spans(text, accepted):
    """Source spans for `(start, end, ...)` matches found in `text` itself."""
    return [{"start": start, "end": end, "text": text[start:end]} for start, end, *_ in accepted]


def lowered_source_spans(text, accepted):
    """Source spans for `(start, end, ...)` matches found in `text.lower()`.

    lower() can lengthen a character ("İ" becomes two), so each boundary is
    carried back to the source character it falls in."""
    offsets = [0]
    for character in text:
        offsets.append(offsets[-1] + len(character.lower()))
    spans = []
    for start, end, *_ in accepted:
        source_start = max(0, bisect.bisect_right(offsets, start) - 1)
        source_end = bisect.bisect_left(offsets, end)
        spans.append({"start": source_start, "end": source_end, "text": text[source_start:source_end]})
    return spans


def _lowered_list_reading(text, patterns, refuse=None):
    """`_lowered_pattern_matches`, read once per test run."""
    return _once(("lowered list", tuple(patterns), refuse, text),
                 lambda: _lowered_pattern_matches(text, patterns, refuse))


def lowered_list_spans(text, patterns, refuse=None):
    """The shared list detector: each pattern's matches, read in the lowered text with noun
    readings dropped and overlaps merged, as source spans."""
    return lowered_source_spans(text, _lowered_list_reading(text, patterns, refuse))


def lowered_slices(text, spans, reading):
    """The lowered text of each span, as an old list check listed it. Where lower() keeps every
    character's length a span's offsets are the lowered text's; otherwise `reading()` gives the
    lowered matches the spans were made from."""
    lowered = text.lower()
    if len(lowered) == len(text):
        return [lowered[span["start"]:span["end"]] for span in spans]
    return [value for _, _, value, *_ in reading()]


def located_span(text, value, cursor):
    """Where `value` (a sentence, line or quote as an old check wrote it) next appears in `text`
    at or after `cursor`, any run of whitespace in it matching any run in the text. A value that
    is not there gives an empty span at `cursor`."""
    found = re.compile(r"\s+".join(re.escape(part) for part in value.split())).search(text, cursor)
    if found is None:
        return {"start": cursor, "end": cursor, "text": ""}
    return {"start": found.start(), "end": found.end(), "text": text[found.start():found.end()]}


def fires_at_minimum_candidates(check_id):
    """A test that fires when its detectors' finds together reach `check_id`'s minimum_candidates."""
    def fires_at_minimum_candidates(evidence, text):
        found = sum(len(spans) for spans in evidence.values())
        return found >= threshold_value(check_id, "minimum_candidates")
    return fires_at_minimum_candidates


def fires_when_measure_reaches(check_id, key, fixed=None):
    """A test that fires when its one detector's measure (a one-number list) reaches
    `check_id`'s `key`, or `fixed` itself when the test reads no key (catalogue plan U8)."""
    def fires_when_measure_reaches(evidence, text):
        (values,) = evidence.values()
        limit = threshold_value(check_id, key) if key else fixed
        return bool(values) and values[0] >= limit
    return fires_when_measure_reaches


# --- Noun or verb ------------------------------------------------------------
# Seven watched words spell a noun and a verb alike: surfaces, lands, echoes,
# features, marks, offers, boasts. The tagger ruling of 2026-09-12
# flags the verb only. The sentence's shape decides first: a
# plural marker within three words before ("There were slippery surfaces"), a
# determiner or possessive directly before ("the features", "his boasts"), or
# the sentence's own finite verb within three words after the phrase ("Rough
# surfaces in the work area caused falls") is the noun. Otherwise it is the
# verb, unless nothing stands before the word that could be its subject (the
# sentence start, punctuation, a preposition, a conjunction, a verb), where the
# skill's tagger breaks the tie. The tag never overrules a subject before the
# word, because the tagger calls "The bug surfaces" a noun.
# The app uses the same rule.
NOUN_OR_VERB_WORDS = re.compile(
    r"\b(?:" + "|".join(word_lists.get_list(_word_lists, "noun_or_verb_patterns")) + r")\b",
    re.IGNORECASE,
)
NOUN_OR_VERB_PLURAL_MARKERS = frozenset(word_lists.get_list(_word_lists, "noun_or_verb_plural_markers"))
NOUN_OR_VERB_A_NUMBER_HEAD = word_lists.get_set(_word_lists, "plural_a_number_head")
# The articles and the possessive determiners: a determiner that must have a noun after it. A
# demonstrative is not one; "this" and "those" also stand alone as pronouns.
ARTICLES = frozenset(word_lists.get_list(_word_lists, "articles"))
POSSESSIVE_DETERMINERS = tuple(word_lists.get_list(_word_lists, "possessive_determiners"))
ARTICLES_AND_POSSESSIVES = ARTICLES | frozenset(POSSESSIVE_DETERMINERS)
# The demonstratives, which introduce a noun or stand alone as pronouns.
_demonstratives = word_lists.get_list(_word_lists, "demonstratives")
DEMONSTRATIVES = frozenset(_demonstratives)
# The relative words with one form for every case and number: "that", "which", "who" (not "whom", "whose").
PLAIN_RELATIVES = tuple(word_lists.get_list(_word_lists, "relative_coordination_boundaries"))
# The universal tags of a word that heads a noun phrase: noun, proper noun, pronoun.
NOMINAL_UPOS = ("NOUN", "PROPN", "PRON")
# A new clause after the phrase: its opener, or its own subject ("boasts every
# room has", "boasts nobody can"), so the finite verb found there is not the
# phrase's own.
NOUN_OR_VERB_CLAUSE_STARTS = frozenset(word_lists.get_list(_word_lists, "noun_or_verb_clause_starts"))
_NOUN_OR_VERB_CLAUSE_TAGS = frozenset({"PRP", "PRP$", "DT", "WP", "WP$", "WRB", "EX"})
_NOUN_OR_VERB_TIE_TAGS = frozenset({"IN", "CC", "TO", "VB", "VBP", "VBZ", "VBD", "MD"})
# A plural noun's own verb has no -s: "surfaces are", "surfaces caused". The
# tagger's VBP is trusted only on the auxiliaries, since it calls "alongside"
# a VBP in "The band features alongside three others".
_NOUN_OR_VERB_FINITE_TAGS = frozenset({"VBZ", "VBD", "MD"})
_NOUN_OR_VERB_PLURAL_AUXILIARIES = frozenset(word_lists.get_list(_word_lists, "noun_or_verb_plural_auxiliaries"))
_NOUN_OR_VERB_WINDOW = 3
# Sentence boundaries follow the rule approved on 2026-10-25.
# A sentence ends at the whitespace after `.`, `!` or `?`
# and up to two closing marks (`"` `”` `'` `’` `)` `]`): `… on earth."   "It was …` is two
# sentences. When the next word starts with a lowercase letter, three shapes do not end one:
#   - a dialogue tag after `?`, `!` or an ellipsis and a closing quote (`"What sort of
#     disaster?" asked Myra.`, `"I wonder..." she said.`);
#   - a closing bracket (`(… etc.) in order to`, `(Smith et al.) show`, `(woman?) inside`).
# Case is read from the source text: B8 tags an ASCII-lowercased copy and B9 a case-reversed
# one, registered with `_register_case_source` while the check that made them runs, so their
# sentences are the source's. An all-lowercase document therefore never ends a sentence in
# those three shapes before a word.
_SENTENCE_CLOSERS = "\"”'’)]"
_SENTENCE_QUOTES = "\"”'’"
_SENTENCE_BOUNDARY = re.compile(r"(?:(?<=[.!?])|(?<=[.!?][\"”'’)\]])|(?<=[.!?][\"”'’)\]]{2}))\s+")
_TAGGER = None


def _opens_single_quote(text, start, end):
    """Whether an ASCII `'` opens a quotation in text[start:end]: one at the start or after a space,
    an opening bracket or a double quote, not an apostrophe inside or after a word."""
    return any(text[k] == "'" and (k == start or text[k - 1].isspace() or text[k - 1] in "([\"“") for k in range(start, end))


# A blank line in any line ending (as _SOURCE_LINE reads lines): where a quotation still open from an earlier sentence
# stops carrying (PD-414).
_QUOTATION_PARAGRAPH_BREAK = re.compile(r"(?:\r\n|\r|\n)[ \t]*(?:\r\n|\r|\n)")
# A stop that may end an abbreviation rather than a sentence: initials ("U.S."), one letter ("f."), or a title
# _ENDS_IN_TITLE names ("St."); not "I.", as _joins_previous reads it. A ' after one may be a possessive or a closing mark.
_ABBREVIATION_STOP = re.compile(
    r"(?:(?:^|[^\w])(?!I\.)[^\W\d_]|(?:[^\W\d_]\.){2,}|(?:^|\W)(?:"
    + _sentence_title_abbreviations + r"))\.$"
)


def _quotation_depths(text, start, end):
    """Every depth of ' quotation the marks in text[start:end] can leave open, one per reading of them (PD-414). A ' opens
    one where _opens_single_quote says one opens and a non-space follows it; it closes one after a non-space and before a
    character that is not a letter or digit. A closing ' after an s, a digit or a one-letter word may instead be a
    possessive or a prime, so it is read both ways."""
    depths = {0}
    for k in range(start, end):
        if text[k] != "'":
            continue
        before = text[k - 1] if k > start else " "
        after = text[k + 1] if k + 1 < len(text) else " "
        if (before.isspace() or before in "([\"“") and not after.isspace():
            depths = {min(depth + 1, 4) for depth in depths}
        elif not before.isspace() and not after.isalnum():
            closed = {max(depth - 1, 0) for depth in depths}
            single = before.isalpha() and (k - 2 < start or not text[k - 2].isalpha())
            depths = closed | depths if before in "sS" or before.isdigit() or single else closed
    return depths


def _paragraph_start(text, end):
    """Where the paragraph holding `end` starts, in the text as split_sentences was given it."""
    joined = _PARAGRAPH_STARTS.get(text)
    gaps = [at for at in joined if at <= end] if joined is not None else [gap.end() for gap in _QUOTATION_PARAGRAPH_BREAK.finditer(text, 0, end)]
    return gaps[-1] if gaps else 0


def _quotation_close_reading(text, source, sentence_start, mark, end):
    """How the sentence rule reads a ' after the stop at `mark`, the whitespace after it ending at `end` (PD-414):
    "opened" when a ' opens a quotation in this sentence (it closes it: the sentence ends); "closes" when a quotation
    opened in an earlier sentence of the paragraph is open under every reading (the sentence ends); otherwise the
    sentence goes on, as "speech" before a lowercase word (a speech tag), "abbreviation" after a stop that may end one,
    "unsure" when the readings of the marks between disagree, and "none" when no quotation is open."""
    if _opens_single_quote(text, sentence_start, mark):
        return "opened"
    depths = _quotation_depths(text, _paragraph_start(text, sentence_start), sentence_start)
    if depths == {0}:
        return "none"
    if end < len(source) and unicodedata.category(source[end]) == code_labels.UNICODE_CAT_LOWERCASE_LETTER:
        return "speech"
    if _ABBREVIATION_STOP.search(text[max(sentence_start, mark - 12):mark + 1]):
        return "abbreviation"
    return "closes" if 0 not in depths else "unsure"


def _boundary_readings(text):
    """Each candidate boundary in `text` with how the sentence rule reads it: (start, end, reading), the reading None
    for a candidate with no ' after its stop, else as _quotation_close_reading says; a candidate the rule does not end
    a sentence at is still given, with `ends` False. Yields (start, end, reading, ends)."""
    source = _CASE_SOURCES.get(text, text)
    sentence_start = 0
    for boundary in _SENTENCE_BOUNDARY.finditer(text):
        start, end = boundary.span()
        # A spaced ellipsis is one mark: no sentence ends between its stops (". . .").
        if text[start - 1] == "." and text[end:end + 1] == ".":
            continue
        reading = None
        mark = start - 1
        while text[mark] in _SENTENCE_CLOSERS:
            mark -= 1
        if "'" in text[mark + 1:start]:
            reading = _quotation_close_reading(text, source, sentence_start, mark, end)
            if reading not in code_labels.QUOTE_CONTINUE_READINGS:
                yield start, end, reading, False
                continue
        if end < len(source) and unicodedata.category(source[end]) == code_labels.UNICODE_CAT_LOWERCASE_LETTER:
            closers = text[mark + 1:start]
            if any(c in ")]" for c in closers) or (any(c in _SENTENCE_QUOTES for c in closers) and (
                    text[mark] in "?!" or text[max(0, mark - 2):mark + 1] == "..." or text[max(0, mark - 4):mark + 1] == ". . .")):
                yield start, end, reading, False
                continue
        sentence_start = end
        yield start, end, reading, True


def _sentence_boundaries(text):
    """The (start, end) of each whitespace run that ends a sentence in `text`, in order."""
    for start, end, _, ends in _boundary_readings(text):
        if ends:
            yield start, end


@lru_cache(maxsize=2048)
def _tag_sentence(sentence):
    """One sentence's Treebank tokens as (token, tag, offset) triples, cached."""
    global _TAGGER
    if _TAGGER is None:
        _TAGGER = PerceptronTagger()
    tokens = tokenize(sentence)
    tags = [tag for _, tag in _TAGGER.tag(tokens)]
    return tuple(zip(tokens, tags, token_offsets(sentence, tokens)))


def _sentence_around(text, offset):
    """The start and text of the sentence holding `offset`, by split_sentences' rule."""
    start = 0
    end = len(text)
    for boundary_start, boundary_end in _sentence_boundaries(text):
        if boundary_end <= offset:
            start = boundary_end
        else:
            end = boundary_start
            break
    while start < end and text[start].isspace():
        start += 1
    # Newlines become spaces one for one, so the offsets hold.
    return start, text[start:end].replace("\n", " ")


def _sentence_locator(text):
    """`_sentence_around` for many offsets into one text: boundaries found once, each offset a binary
    search, so asking for every span's sentence is not quadratic. Same answers (noun-or-verb.ts
    `sentenceLocator`)."""
    from bisect import bisect_right
    boundaries = list(_sentence_boundaries(text))
    ends = [end for _, end in boundaries]

    def locate(offset):
        index = bisect_right(ends, offset)
        start = boundaries[index - 1][1] if index > 0 else 0
        end = boundaries[index][0] if index < len(boundaries) else len(text)
        while start < end and text[start].isspace():
            start += 1
        return start, text[start:end].replace("\n", " ")
    return locate


def _reads_as_noun(text, start, end):
    """Whether a watched noun-or-verb word inside text[start:end] reads as the noun."""
    for found in NOUN_OR_VERB_WORDS.finditer(text, start, end):
        sentence_start, sentence = _sentence_around(text, found.start())
        tokens = _tag_sentence(sentence)
        at = found.start() - sentence_start
        index = next((k for k, (_, _, offset) in enumerate(tokens) if offset == at), None)
        if index is None:
            continue
        last = max(
            (k for k, (_, _, offset) in enumerate(tokens) if offset is not None and offset < end - sentence_start),
            default=index,
        )
        if _noun_reading(tokens, index, last):
            return True
    return False


def _noun_reading(tokens, index, last):
    """The shape rule, then the tag as tie-break; see the comment above."""
    word = lambda k: tokens[k][0].lower()  # noqa: E731
    tag = lambda k: tokens[k][1]  # noqa: E731
    is_word = lambda k: any(c.isalpha() for c in tokens[k][0])  # noqa: E731
    for k in range(index - 1, max(index - 1 - _NOUN_OR_VERB_WINDOW, -1), -1):
        if not is_word(k):
            break
        if word(k) in NOUN_OR_VERB_PLURAL_MARKERS or (word(k) in NOUN_OR_VERB_A_NUMBER_HEAD and k > 0 and word(k - 1) == "a"):
            return True
    # After an article or a possessive ("the features", "its marks") the word is the noun.
    if index > 0 and (word(index - 1) in ARTICLES_AND_POSSESSIVES or tag(index - 1) == "POS"):
        return True
    # U29 (2026-10-29, the tagger ruling of 2026-09-12 applied): an adjective between a
    # preposition and the word ("with fine features") describes a noun; so does a
    # coordination with an adjective or a determiner right after the word ("features and
    # dizzying cheekbones"; "boasts and brags" stays the verb pair).
    if index > 1 and tag(index - 1) == "JJ" and tag(index - 2) == "IN":
        return True
    # An adjective directly before the word, after a verb, a possessive or a preposition,
    # describes it ("She has fine features"); after a determiner or "and" the tagger's
    # adjective is often the subject noun ("The flat offers"), so those are not read here.
    if index > 1 and tag(index - 1) == "JJ" and tag(index - 2) in ("VB", "VBD", "VBP", "VBZ", "PRP$", "IN"):
        return True
    # "features and" a noun with a finite verb after it is a noun phrase subject
    # ("The product features and benefits are listed").
    if last + 3 < len(tokens) and word(last + 1) == "and" and tag(last + 2).startswith("NN") and tag(last + 3) in ("VBP", "VBZ", "VBD", "MD"):
        return True
    # The same with a phrase between the second noun and the verb ("The phone features and stars of the show are
    # listed"; U29 review, round 9).
    if last + 3 < len(tokens) and word(last + 1) == "and" and tag(last + 2).startswith("NN"):
        k = last + 3
        while k < len(tokens) and tag(k) in ("IN", "DT", "NN", "NNS", "NNP", "NNPS", "JJ", "JJS", "JJR", "PRP$", "CD", "POS"):
            k += 1
        if k > last + 3 and k < len(tokens) and tag(k) in ("VBP", "VBZ", "VBD", "MD"):
            return True
    # A determiner and an adjective before the word with no object after it name a thing ("I like the new features.";
    # round 9). "The flat features two bedrooms" has its object and stays the verb.
    if index > 1 and tag(index - 1) in ("JJ", "JJS", "JJR") and tag(index - 2) == "DT" and (
            last + 1 >= len(tokens) or not is_word(last + 1) or tag(last + 1) == "IN"
            or (word(last + 1) == "and" and last + 2 < len(tokens) and (tag(last + 2)[:2] in ("NN", "JJ") or tag(last + 2) in DETERMINER_TAGS))):
        return True
    # An -s verb after a singular noun takes the word as its object with an adjective between too ("The report
    # highlights key features"; round 9).
    if index > 2 and tag(index - 1) in ("JJ", "JJS", "JJR") and tag(index - 3) == "NN" and word(index - 2).endswith("s") and tag(index - 2) in ("NNS", "VBZ"):
        return True
    if last + 2 < len(tokens) and word(last + 1) == "and" and (tag(last + 2) in ("JJ", "DT", "PRP$")):
        return True
    # The object of a verb whose subject stands before it ("copy translates features into
    # benefits"), and an adjective's noun before "of" ("well-functioning features of all").
    if index > 1 and tag(index - 1) in TENSED_TAGS and tag(index - 2).startswith("NN"):
        return True
    # The tagger may call that verb a plural noun ("copy/NN translates/NNS features"):
    # after a singular noun, an -s word is the verb, so the word after it is its object.
    if index > 1 and tag(index - 2) == "NN" and word(index - 1).endswith("s") and tag(index - 1) in ("NNS", "VBZ"):
        return True
    if index > 0 and tag(index - 1) == "JJ" and last + 1 < len(tokens) and word(last + 1) == "of":
        return True
    # A pronoun subject directly before is the verb's: "she boasts he can",
    # "what surfaces is grief".
    if index > 0 and tag(index - 1) in ("PRP", "WP"):
        return False
    # ponytail: three tokens is the reach; a subject phrase longer than that
    # ("Rough surfaces in the work area of the factory caused falls") reads as
    # the verb. Widen only if the sweep corpora show it.
    for k in range(last + 1, min(last + 1 + _NOUN_OR_VERB_WINDOW, len(tokens))):
        if not is_word(k) or word(k) in NOUN_OR_VERB_CLAUSE_STARTS or tag(k) in _NOUN_OR_VERB_CLAUSE_TAGS:
            break
        if tag(k) in _NOUN_OR_VERB_FINITE_TAGS or (tag(k) == "VBP" and word(k) in _NOUN_OR_VERB_PLURAL_AUXILIARIES):
            return True
    tie = index == 0 or not is_word(index - 1) or tag(index - 1) in _NOUN_OR_VERB_TIE_TAGS
    return tie and tag(index).startswith("NN")


def _collapse_overlapping_matches(text, candidates):
    """Merge every group of spans that share characters into one span.

    Two matches from one check that share characters are one use of one word
    (PRODUCT.md, overlap ruling of 2026-09-12): the merge runs from the start
    of the first to the end of the last, and the text is that slice of `text`.
    A match wholly inside another is the same case. Spans that only touch
    share nothing and stay apart. Candidates are `(start, end, ...)` tuples;
    any further fields come from the group's earliest candidate. The result is
    in document order.
    """
    merged = []
    for candidate in sorted(candidates, key=lambda item: (item[0], item[1])):
        start, end = candidate[0], candidate[1]
        if merged and start < merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
            continue
        merged.append([start, end, *candidate[2:]])
    return [(start, end, text[start:end], *rest) for start, end, *rest in merged]


def nonoverlapping_pattern_matches(text, patterns):
    """Return regex matches with overlapping candidates merged into one."""
    return [match for match, _ in nonoverlapping_pattern_places(text, patterns)]


def nonoverlapping_pattern_places(text, patterns):
    """nonoverlapping_pattern_matches, each match with where it stands: `(match, [start, end])`."""
    candidates = [
        (match.start(), match.end())
        for entry in patterns
        for pattern in (entry[1] if isinstance(entry, tuple) else entry,)
        for match in re.finditer(pattern, text, flags=re.IGNORECASE)
    ]
    return [(match.lower(), [start, end]) for start, end, match in _collapse_overlapping_matches(text, candidates)]


def normalize_for_regex(text):
    """Normalize punctuation variants that agents use to dodge phrase checks."""
    return _normalize_punctuation(text.lower())


def _normalize_punctuation(text):
    """normalize_for_regex without the lowercasing: the case template of its result."""
    return (
        text
        .replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u2014", " - ")
        .replace("\u2013", " - ")
    )


MACHINE_READABLE_PATTERNS = tuple(re.compile(pattern, re.IGNORECASE | re.DOTALL) for pattern in (
    r"```[^`]*```",
    r"~~~[^~]*~~~",
    r"`[^`\n]+`",
    r"https?://[^\s)>\]]+",
))
QUOTED_PROSE_PATTERNS = (re.compile(r'["“][^"”\n]*["”]', re.IGNORECASE | re.DOTALL),)
NON_PROSE_PATTERNS = MACHINE_READABLE_PATTERNS + QUOTED_PROSE_PATTERNS


def _mask_non_prose_patterns(text, patterns):
    chars = list(text)

    def blank(start, end):
        for index in range(start, end):
            if chars[index] not in "\r\n":
                chars[index] = " "

    if text.startswith("---\n"):
        closing = text.find("\n---", 4)
        if closing >= 0:
            blank(0, closing + 4)

    for pattern in patterns:
        for match in pattern.finditer(text):
            blank(match.start(), match.end())
    return "".join(chars)


@lru_cache(maxsize=8)
def mask_non_prose(text):
    """Mask quoted and machine-readable spans while preserving offsets."""
    return _mask_non_prose_patterns(text, NON_PROSE_PATTERNS)


@lru_cache(maxsize=8)
def mask_non_prose_preserving_quotes(text):
    """Mask machine-readable spans while retaining attributable quoted prose."""
    return _mask_non_prose_patterns(text, MACHINE_READABLE_PATTERNS)


# Mae, 2026-09-17 (U25.D2): whether the checks read inside quotation marks is
# the writer's setting, not a rule's. Off blanks every quotation for every
# check; on (the default) reads everything. No check decides for itself.
CHECK_QUOTATIONS = True


def mask_quotations(text):
    """Blank quoted spans in place, keeping offsets, when the writer turns them off."""
    chars = list(text)
    for pattern in QUOTED_PROSE_PATTERNS:
        for match in pattern.finditer(text):
            for index in range(match.start(), match.end()):
                if chars[index] not in "\r\n":
                    chars[index] = " "
    return "".join(chars)


WHITESPACE_RUN_RE = re.compile(r"\s+")

# A line ending as a file may hold it: CRLF or a lone CR, which the checks read as LF.
_LINE_END_RE = re.compile(r"\r\n?")
# While grade_file runs: the text the checks read, the file as given, and where each character of the one stands in
# the other (one more entry, the end). None otherwise.
_input_as_given = None


def _input_map(text, given):
    """`(text, given, places)`: for each character of `text`, where it starts in `given`, then `len(given)`."""
    places, at = [], 0
    for char in text:
        places.append(at)
        at += 2 if char == "\n" and given.startswith("\r\n", at) else 1
    places.append(len(given))
    return text, given, places


def _as_given(read, start, end):
    """The input as given at `read[start:end]`: the same stretch of the file, its line endings kept, while grade_file
    runs on a file whose reading `read` is (masks keep its length); else `read[start:end]`."""
    if _input_as_given is None or len(_input_as_given[0]) != len(read):
        return read[start:end]
    _text, given, places = _input_as_given
    return given[places[start]:places[end]]


def _draft_search_pattern(value):
    """Build a pattern that finds a check's match back in the text the check read.

    Two transformations stand between a match and the page it came from.
    Lexical checks read a masked copy in which quotations and machine-readable
    spans are blanked to spaces of the same length, so a match spanning one
    carries a run of blanks; and several checks join lines or lowercase before
    returning, so paragraph breaks arrive as single spaces and capitals are
    gone. A run of two or more blanks therefore matches exactly that many
    characters, single whitespace matches any whitespace, and case is ignored.
    """
    parts = []
    for part in re.split(r"(\s+)", value):
        if not part:
            continue
        if part.strip():
            parts.append(re.escape(part))
        elif len(part) == 1:
            parts.append(r"\s+")
        else:
            parts.append(r"[\s\S]{%d}" % len(part))
    return "".join(parts)


# The marks the checks read as ' (straight_apostrophes) that findings and buttons spell as the writer typed them.
WRITERS_MARKS = "\u2018\u2019"


def matches_as_written(result, original_text, read_text=None, selected_intervals=None):
    """Every match in the writer's own words, at the place its check selected it, before anything reads it.

    A match is placed where the check says it sits: its `locations` (or those handed over during its run,
    _carry_locations), else the intervals its own detectors selected when those are its matches one for one
    (_matches_at). Offsets are those of `read_text`, the copy the check read (the draft itself when it is not
    given: masks and the apostrophe fold keep every offset). A placed match is cut from `original_text` at that
    place exactly, its case, marks and line breaks included, so every quote is the draft's own text (PD-154). A
    match with no place
    (checks that compose a phrase from two spans, such as `no-heading-one-liners`) keeps its words, with the
    marks of the placed matches it is made of (_composed_from). Where each match stands is kept in `match_spans`
    for the candidates and the evidence.
    """
    matches = result.get("matches")
    if not isinstance(matches, list) or not matches:
        return result
    read_text = original_text if read_text is None else read_text
    recut = []
    spans = []
    given = result.get("locations") if len(result.get("locations") or []) == len(matches) else None
    given = given or _matches_at(matches, read_text, selected_intervals) or [None] * len(matches)
    listed = result.get("listed_matches", False)
    for index, value in enumerate(matches):
        if not isinstance(value, str) or not value:
            recut.append(value)
            spans.append(None)
            continue
        # None: the check gives this match no place, and it keeps its own words
        located = tuple(given[index]) if given[index] is not None else None
        if located is None:
            recut.append(None)
            spans.append(None)
            continue
        start, end = located
        piece = _as_given(original_text, start, end)
        if listed:
            # a quote the editor lists: the draft at that place, an ellipsis kept where the check cut it, no place
            recut.append(piece + ("\u2026" if value.endswith("\u2026") and not piece.endswith("\u2026") else ""))
            spans.append(None)
            continue
        # cut from the draft as it stands, its case, marks and line breaks kept: a quote is the draft's own text
        # (PD-154). One whose words the check joined across a line break or a run of blanks (not as the text it
        # read holds them) keeps no place, as before, so the editor lists it rather than highlighting it.
        recut.append(piece)
        spans.append((start, end) if value in read_text or WHITESPACE_RUN_RE.sub(" ", piece) == piece else None)
    # A match with no place is composed from matches that were placed: it takes their marks.
    placed = [(read_text[span[0]:span[1]], span[0]) for span in spans
              if span is not None and WHITESPACE_RUN_RE.sub(" ", read_text[span[0]:span[1]]) == read_text[span[0]:span[1]]]
    for index, piece in enumerate(recut):
        if piece is not None:
            continue
        value = matches[index]
        before = [span[1] for span in spans[:index] if span is not None]
        after = [span[0] for span in spans[index + 1:] if span is not None]
        lo = before[-1] if before else 0
        hi = after[0] if after and after[0] >= lo else len(read_text)
        recut[index] = _between(_composed_from(value, placed, original_text), read_text[lo:hi], original_text, lo)
    result = {key: value for key, value in result.items() if key != "listed_matches"}
    result["matches"] = recut
    result["match_spans"] = spans
    result["read_matches"] = list(matches)
    return result


def _composed_from(value, placed, original_text):
    """`value`, a match no search can place (a run of sentences joined without what lay between them), with
    the marks of the placed matches it is made of: from its start, each stretch that is a placed match's
    text takes the marks the writer typed there, the longest first; any other stretch keeps its own."""
    if "'" not in value:
        return value
    chars = list(value)
    lowered = offset_lower(value)
    index = 0
    while index < len(value):
        if value[index].isspace():
            index += 1
            continue
        best = None
        for text, start in placed:
            if lowered.startswith(offset_lower(text), index) and (best is None or len(text) > len(best[0])):
                best = (text, start)
        if best is None:
            gap = WHITESPACE_RUN_RE.search(value, index)
            index = len(value) if gap is None else gap.start()
            continue
        for offset, char in enumerate(best[0]):
            if char == "'" and original_text[best[1] + offset] in WRITERS_MARKS:
                chars[index + offset] = original_text[best[1] + offset]
        index += len(best[0])
    return "".join(chars)


def _between(value, region, original_text, offset):
    """`value`, a match no search can place, with the marks of its apostrophe words where they stand in
    `region`, the read text between the matches placed before and after it (from `offset` in the draft): the
    words are found in order, and only if every one of them is."""
    words = [match for match in re.finditer(r"\w+(?:'\w+)+'?|\w+'", value)]
    if not words:
        return value
    lowered = offset_lower(region)
    chars = list(value)
    cursor = 0
    places = []
    for word in words:
        found = re.compile(r"(?<!\w)" + re.escape(offset_lower(word.group())) + r"(?!\w)").search(lowered, cursor)
        if found is None:
            return value
        places.append((word, found.start()))
        cursor = found.end()
    for word, at in places:
        for step, char in enumerate(word.group()):
            if char == "'" and original_text[offset + at + step] in WRITERS_MARKS:
                chars[word.start() + step] = original_text[offset + at + step]
    return "".join(chars)


_SPELLED_WORD_RE = re.compile(r"\w+(?:['\u2018\u2019]\w+)*['\u2018\u2019]?")


@lru_cache(maxsize=8)
def _one_spelling(text):
    """Each apostrophe word of `text` (lowercased, read with ') that the writer spells one way only, with
    that spelling's marks: a word spelled both ways is left out, so no occurrence is chosen."""
    spellings = {}
    for match in _SPELLED_WORD_RE.finditer(text):
        word = match.group()
        if any(char in "'" + WRITERS_MARKS for char in word):
            spellings.setdefault(straight_apostrophes(offset_lower(word)), set()).add(
                "".join(char for char in word if char in "'" + WRITERS_MARKS))
    return {key: next(iter(marks)) for key, marks in spellings.items() if len(marks) == 1}


def _writers_evidence(evidence, read_matches, matches, original_text=None):
    """`evidence`, which a check wrote from its matches in the read copy, with each match's apostrophes
    as the writer typed them (`matches`, as matches_as_written gives them): the matches are found
    in the evidence in order, and only a match whose recut is its read text but for those marks."""
    if "'" not in evidence:
        return evidence
    chars = list(evidence)
    lowered = offset_lower(evidence)
    cursor = 0
    for value, mine in zip(read_matches, matches):
        if not isinstance(value, str) or not isinstance(mine, str) or "'" not in value or len(mine) != len(value):
            continue
        at = lowered.find(offset_lower(value), cursor)
        if at < 0:
            continue
        for offset, (char, typed) in enumerate(zip(value, mine)):
            if char == "'" and typed in WRITERS_MARKS:
                chars[at + offset] = typed
        cursor = at + len(value)
    evidence = "".join(chars)
    if original_text is None or straight_apostrophes(original_text) == original_text:
        return evidence
    # A word the evidence quotes that no match placed takes the writer's spelling where the writer has one;
    # a mark that ends a word may be the evidence's own quotation mark, so only a word's inner marks count.
    spelled = _one_spelling(original_text)

    def respell(match):
        word = match.group()
        marks = spelled.get(straight_apostrophes(offset_lower(word)))
        if marks is None or "'" not in word or word[-1] in "'" + WRITERS_MARKS:
            return word
        typed = iter(marks)
        return "".join(next(typed, char) if char in "'" + WRITERS_MARKS else char for char in word)

    return _SPELLED_WORD_RE.sub(respell, evidence)


def _candidate_records(result, original_text):
    """Return a stable candidate schema from a check's matches, at the places they were found."""
    candidates = []
    quoted_spans = [
        (match.start(), match.end())
        for pattern in NON_PROSE_PATTERNS
        for match in pattern.finditer(original_text)
        if original_text[match.start():match.end()].startswith(('"', '“'))
    ]
    spans = result.get("match_spans") or [None] * len(result.get("matches", []) or [])
    for value, span in zip(result.get("matches", []) or [], spans):
        if not isinstance(value, str) or not value:
            continue
        start, end = span if span is not None else (None, None)
        quoted = bool(
            start is not None
            and any(quote_start <= start and end <= quote_end for quote_start, quote_end in quoted_spans)
        )
        candidates.append({
            "text": value,
            "start": start,
            "end": end,
            "quoted": quoted,
        })
    return candidates


def enrich_check_result(result, original_text):
    """Add recognition metadata without changing legacy pass/fail fields."""
    enriched = dict(result)
    candidates = _candidate_records(enriched, original_text)
    enriched.pop("match_spans", None)
    read_matches = enriched.pop("read_matches", None)
    if isinstance(enriched.get("evidence"), str) and read_matches is not None:
        # The evidence quotes the read copy; each match it quotes takes the marks the writer typed where
        # that match was found (PD-398).
        enriched["evidence"] = _writers_evidence(enriched["evidence"], read_matches, enriched["matches"], original_text)
    enriched["candidates"] = candidates
    enriched["candidate_count"] = enriched.get("candidate_count", len(candidates))
    enriched["aggregate_finding"] = not enriched["passed"] and not candidates
    enriched["threshold_met"] = not enriched["passed"]
    enriched.setdefault("threshold", None)
    enriched.setdefault("context_suppressed", False)
    enriched.setdefault("context_reason", None)
    return enriched


# Patterns word_counts and the functions after it read, named so the app's build can read them from here.
_WORD_COUNT_TOKEN = re.compile(r"\b[a-z][a-z0-9-]*\b")


def word_counts(text):
    """Return lowercase word counts for exact vocabulary-set matching."""
    counts = {}
    for token in _WORD_COUNT_TOKEN.findall(normalize_for_regex(text)):
        counts[token] = counts.get(token, 0) + 1
    return counts


strip_front_matter = text_rules.strip_front_matter


# Patterns prose_paragraphs and the functions after it read, named so the app's build can read them from here.
_PARAGRAPH_BREAK = re.compile(r"\n\s*\n")
_ATX_HEADING_START = re.compile(r"^#{1,6}\s+")


def prose_paragraph_regions(text):
    """prose_paragraphs(text), each with the stretch of `text` its block stands in: `(paragraph, start, end)`."""
    body = strip_front_matter(text)
    offset = len(text) - len(body)
    regions = []
    cursor = 0
    for gap in list(_PARAGRAPH_BREAK.finditer(body)) + [None]:
        end = gap.start() if gap else len(body)
        block = body[cursor:end]
        stripped = block.strip()
        if stripped:
            lines = [line.strip() for line in stripped.splitlines() if not _ATX_HEADING_START.match(line.strip())]
            joined = " ".join(line for line in lines if line)
            if joined:
                regions.append((joined, offset + cursor, offset + end))
        cursor = gap.end() if gap else len(body)
    return regions


def _aligned_in(text, pieces, start, end):
    """Where each of `pieces` stands in `text[start:end]`, in order, each found from where the one before it
    ended with any whitespace run matching any: for pieces cut in order from that stretch with their whitespace
    collapsed. None for a piece that cannot be placed so."""
    out, cursor = [], start
    for piece in pieces:
        parts = piece.split()
        found = re.compile(r"\s+".join(re.escape(part) for part in parts)).search(text, cursor, end) if parts else None
        if found is None:
            out.append(None)
            continue
        out.append([found.start(), found.end()])
        cursor = found.end()
    return out


def prose_paragraphs(text):
    """Return prose-like paragraphs, excluding fixture metadata and headings."""
    return [paragraph for paragraph, _, _ in prose_paragraph_regions(text)]


# --- Checks ---

def character_spans(text, characters):
    """Each occurrence of any of `characters`, one character a span."""
    return [
        {"start": index, "end": index + 1, "text": character}
        for index, character in enumerate(text) if character in characters
    ]


def em_dash_spans(text):
    """Detector check_em_dashes: each em dash, except one alone in a table cell (PD-355)."""
    lone = lone_table_dash_offsets(text)
    return [span for span in character_spans(text, "\u2014") if span["start"] not in lone]


# Named so the app build can read the dash context pattern.
_EM_DASH_CONTEXT = re.compile(r"[^\s\u2014]{0,20}\u2014[^\s\u2014]{0,20}")


WATCHED_NAME_WORDS = frozenset(word for table in WATCHED_EXPECTED_POS.values() for word in table)
_HONORIFIC_BEFORE = re.compile(
    r"\b(?:" + "|".join(word_lists.get_list(_word_lists, "name_honorifics")) + r")\.?[ \t]+$"
)


def _reads_as_name(text, start, end):
    """A watched verb that is a person's name: "Mr Foster", "Foster's".

    The app uses the same rule in readsAsName.
    """
    if text[start:end] not in WATCHED_NAME_WORDS:
        return False
    return bool(_HONORIFIC_BEFORE.search(text, 0, start)) or text[end:end + 2] == "'s"


@_case_scope
def _find_ai_words(text_lower, source=None):
    """Find AI vocabulary in text, including inflected multi-word phrases.

    Counts one entry per occurrence: repeats each count, and overlapping hits
    merge into one so nested phrases are not double-counted. `source` is the
    text before lowering, whose case the sentence rule reads; given it, each
    match comes with where it stands in `source`, as (match, start, end).
    """
    normalized = normalize_for_regex(text_lower)
    if source is not None:
        _register_case_source(normalized, _normalize_punctuation(source))
    spans = []
    for entry in [*AI_VOCABULARY, *GPTZERO_AI_PHRASES]:
        for m in re.finditer(re.escape(entry), normalized):
            spans.append((m.start(), m.end()))
    for pat in AI_VOCABULARY_REGEX:
        for m in re.finditer(pat, normalized):
            spans.append((m.start(), m.end()))
    spans = [
        (start, end)
        for start, end in spans
        if not _reads_as_noun(normalized, start, end) and not _reads_as_name(normalized, start, end)
    ]
    found = _collapse_overlapping_matches(normalized, spans)
    if source is None:
        return [matched for _, _, matched in found]
    # Where each match stands in `source`: lowering and the punctuation fold turn each character into one or more
    # (an em dash into three), the same count whatever surrounds it.
    at = [index for index, char in enumerate(source) for _ in normalize_for_regex(char)]
    at.append(len(source))
    return [(matched, at[start], at[end - 1] + 1) for start, end, matched in found]


def _kousha_thelwall_term_pair_evidence(text, minimum_families):
    """Return exact occurrences when at least `minimum_families` source families match: the families'
    matches, every occurrence in source order, and where each stands."""
    matched_patterns = [
        (family, pattern)
        for family, pattern in KOUSHA_THELWALL_TERM_FAMILY_REGEX
        if re.search(pattern, text, flags=re.IGNORECASE)
    ]
    if len(matched_patterns) < minimum_families:
        return {}, [], []

    matched_families = {}
    source_order_occurrences = []
    for family, pattern in matched_patterns:
        matches = list(re.finditer(pattern, text, flags=re.IGNORECASE))
        matched_families[family] = [match.group() for match in matches]
        source_order_occurrences.extend(
            (match.start(), match.group(), match.end()) for match in matches
        )
    source_order_occurrences.sort(key=lambda occurrence: occurrence[0])
    return (matched_families, [match for _, match, _ in source_order_occurrences],
            [[start, end] for start, _, end in source_order_occurrences])


def _vocabulary_readings(text):
    """What the three vocabulary contributions to signal stacking read: the paragraph with the most
    generic AI words, every GPTZero phrase present, and the Kobak excess-word profile.

    A test run reads it once for its three detectors and the profile (_once)."""
    paragraphs = [p.strip() for p in text.split('\n\n') if p.strip()]
    worst_generic = 0
    worst_words = []
    for para in paragraphs:
        found = _find_ai_words(para.lower(), para)
        if len(found) > worst_generic:
            worst_generic = len(found)
            worst_words = [matched for matched, _, _ in found]

    normalized = normalize_for_regex(text)
    gptzero_matches = [phrase for phrase in GPTZERO_AI_PHRASES if phrase in normalized]
    kobak = kobak_excess_profile(text)
    return {
        "worst_generic": worst_generic,
        "worst_words": worst_words,
        "gptzero_matches": gptzero_matches,
        "kobak": kobak,
    }


def _vocabulary_generic_points(worst_generic):
    """Points for the densest generic AI-word paragraph: its two-point or one-point tier's, or 0."""
    generic_two_point_minimum = threshold_value(
        "overall-signal-stacking", "generic_cluster_two_point_minimum"
    )
    generic_one_point_minimum = threshold_value(
        "overall-signal-stacking", "generic_cluster_one_point_minimum"
    )
    if worst_generic >= generic_two_point_minimum:
        return SIGNAL_STACKING_GENERIC_TWO_POINT_TIER_POINTS
    if worst_generic >= generic_one_point_minimum:
        return SIGNAL_STACKING_GENERIC_ONE_POINT_TIER_POINTS
    return 0


def _vocabulary_gptzero_points(gptzero_matches):
    """SIGNAL_STACKING_GPTZERO_POINTS for enough distinct GPTZero phrases."""
    gptzero_minimum = threshold_value(
        "overall-signal-stacking", "gptzero_minimum_phrases"
    )
    return SIGNAL_STACKING_GPTZERO_POINTS if len(gptzero_matches) >= gptzero_minimum else 0


def _vocabulary_kobak_points(text, kobak):
    """Points for the Kobak excess-word profile: its two-point or one-point tier's, or 0."""
    points = 0
    if kobak["available"]:
        # Length-proportional distinct floors at the old rule's own ratios:
        # the original gates asked for 12 distinct (1 point) and 25 distinct
        # (2 points), calibrated on 300-word-plus prose — one distinct watch
        # word per 25 words, one per 12. The floors now scale by those same
        # ratios and CAP at the old values, so text at or above 300 words
        # faces exactly the original rule (never more permissive), while
        # shorter text gets a proportionally smaller ask. Density floors are
        # unchanged; small absolute minimums (3 and 5) stop one repeated
        # word from scoring alone.
        text_words = max(1, len(strip_front_matter(text).split()))
        # Ratio denominators are clamped to 1 so a mutated table probe can
        # never divide by zero; at the declared values the clamp is inert.
        ratio_one = max(1, threshold_value(
            "overall-signal-stacking", "kobak_one_point_distinct_ratio_words"
        ))
        ratio_two = max(1, threshold_value(
            "overall-signal-stacking", "kobak_two_point_distinct_ratio_words"
        ))
        distinct_floor_one = min(
            threshold_value(
                "overall-signal-stacking", "kobak_one_point_distinct_cap"
            ),
            max(
                threshold_value(
                    "overall-signal-stacking", "kobak_one_point_distinct_minimum"
                ),
                (text_words + ratio_one - 1) // ratio_one,
            ),
        )
        distinct_floor_two = min(
            threshold_value(
                "overall-signal-stacking", "kobak_two_point_distinct_cap"
            ),
            max(
                threshold_value(
                    "overall-signal-stacking", "kobak_two_point_distinct_minimum"
                ),
                (text_words + ratio_two - 1) // ratio_two,
            ),
        )
        if (
            kobak["style_density"] >= threshold_value(
                "overall-signal-stacking", "kobak_two_point_minimum_density"
            )
            and kobak["style_distinct"] >= distinct_floor_two
        ):
            points += SIGNAL_STACKING_KOBAK_TWO_POINT_TIER_POINTS
        elif (
            kobak["style_density"] >= threshold_value(
                "overall-signal-stacking", "kobak_one_point_minimum_density"
            )
            and kobak["style_distinct"] >= distinct_floor_one
        ):
            points += SIGNAL_STACKING_KOBAK_ONE_POINT_TIER_POINTS

    return points


def vocabulary_signal_stacking_profile(text):
    """Score vocabulary evidence as one aggregate signal-stacking contribution."""
    readings = _once(("vocabulary readings", text), lambda: _vocabulary_readings(text))
    worst_generic = readings["worst_generic"]
    worst_words = readings["worst_words"]
    gptzero_matches = readings["gptzero_matches"]
    kobak = readings["kobak"]

    points = 0
    reasons = []
    generic_points = _vocabulary_generic_points(worst_generic)
    if generic_points:
        points += generic_points
        reasons.append(f"generic_cluster={worst_generic}")

    gptzero_points = _vocabulary_gptzero_points(gptzero_matches)
    if gptzero_points:
        points += gptzero_points
        reasons.append(f"gptzero_phrases={len(gptzero_matches)}")

    kobak_points = _vocabulary_kobak_points(text, kobak)
    if kobak_points:
        points += kobak_points
        reasons.append(
            f"kobak_style={kobak['style_distinct']} distinct/{kobak['style_density']:.1f}"
        )

    return {
        "points": min(points, 4),
        "reasons": reasons,
        "worst_generic": worst_generic,
        "worst_words": worst_words,
        "gptzero_matches": gptzero_matches[:8],
        "kobak": kobak,
    }


def _ai_vocabulary_reading(text):
    """The paragraph with the most AI vocabulary (its count and words) and the document's term
    families, read once per test run."""
    def read():
        max_count = 0
        worst_words = []
        worst_places = []
        cursor = 0
        for piece in text.split('\n\n'):
            para = piece.strip()
            start = text.index(piece, cursor) + len(piece) - len(piece.lstrip())
            cursor = text.index(piece, cursor) + len(piece)
            if not para:
                continue
            found = _find_ai_words(para.lower(), para)
            if len(found) > max_count:
                max_count = len(found)
                worst_words = [matched for matched, _, _ in found]
                worst_places = [[start + first, start + last] for _, first, last in found]
        return max_count, worst_words, _kousha_thelwall_term_pair_evidence(
            text, threshold_value("no-ai-vocabulary-clustering", "minimum_term_families")), worst_places
    return _once(("ai vocabulary", text), read)


def ai_paragraph_max(text):
    """Detector ai_paragraph_max/paragraph: the most AI vocabulary words in any one paragraph."""
    return [_ai_vocabulary_reading(text)[0]]


def ai_family_count(text):
    """Detector ai_family_count/families: the distinct Kousha and Thelwall term families in the
    document, none until minimum_term_families match."""
    return [len(_ai_vocabulary_reading(text)[2][0])]


def nonliteral_land_spans(text):
    """Detector check_nonliteral_land_surface: each land/surface discourse metaphor, noun
    readings dropped, overlaps merged."""
    candidates = []
    for pattern in NONLITERAL_LAND_SUBJECT:
        for found in re.finditer(pattern, text, flags=re.IGNORECASE):
            if not _nonliteral_land_subject_is_abstract(found.group(1)):
                continue
            # A plural subject takes the bare plural verb on its own:
            # "arguments land badly" needs no modal in front of it.
            if (
                found.group(0).lower().endswith("land")
                and not found.group(1).lower().endswith("s")
                and not NONLITERAL_LAND_BARE_LICENCE.search(text[: found.start()])
                and not NONLITERAL_LAND_AUX_LICENCE.search(found.group(0))
            ):
                continue
            if NONLITERAL_LAND_PLURAL_NOUN.match(text[found.end():]):
                continue
            candidates.append((found.start(), found.end()))
    for pattern in NONLITERAL_LAND_SURFACE:
        for found in re.finditer(pattern, text, flags=re.IGNORECASE):
            candidates.append((found.start(), found.end()))
    candidates = [(start, end) for start, end in candidates if not _reads_as_noun(text, start, end)]
    return source_spans(text, _collapse_overlapping_matches(text, candidates))


def kobak_excess_profile(text):
    """Return Kobak et al. excess-vocabulary evidence without deciding failure."""
    if not KOBAK_EXCESS_VOCAB:
        return {
            "available": False,
            "style_count": 0,
            "style_distinct": 0,
            "style_density": 0.0,
            "biomedical_count": 0,
            "content_count": 0,
            "style_sample": [],
            "biomedical_sample": [],
            "content_sample": [],
        }

    counts = word_counts(text)
    total_words = sum(counts.values())
    style_matches = {w: counts[w] for w in KOBAK_STYLE_WORDS if counts.get(w)}
    content_matches = {w: counts[w] for w in KOBAK_CONTENT_WORDS if counts.get(w)}
    biomedical_matches = {w: counts[w] for w in BIOMEDICAL_DOMAIN_TERMS if counts.get(w)}
    style_count = sum(style_matches.values())
    content_count = sum(content_matches.values())
    biomedical_count = sum(biomedical_matches.values())
    style_density = style_count / max(total_words, 1) * 1000

    style_sample = sorted(style_matches, key=lambda w: (-style_matches[w], w))[:10]
    content_sample = sorted(content_matches, key=lambda w: (-content_matches[w], w))[:8]
    biomedical_sample = sorted(
        biomedical_matches,
        key=lambda w: (-biomedical_matches[w], w),
    )[:8]
    return {
        "available": True,
        "style_count": style_count,
        "style_distinct": len(style_matches),
        "style_density": style_density,
        "biomedical_count": biomedical_count,
        "content_count": content_count,
        "style_sample": style_sample,
        "biomedical_sample": biomedical_sample,
        "content_sample": content_sample,
    }


# Single-clause contrast stand-ins, lifted to a module constant so the app
# build can extract them (the app build's extraction manifest). The
# leading underscore keeps the constant out of the generated watch lists:
# the detection copy already spells the construction out in prose.
_SINGLE_CLAUSE_CONTRAST_PATTERNS = word_lists.get_alternatives(_word_lists, "single_clause_contrasts")


def check_single_clause_contrast(text):
    """Single-clause contrast stand-ins from Stockton's prompt variants.

    Deliberately not a standalone check: "more than just" and "goes beyond"
    are ordinary in isolation, so they only feed the signal-stacking
    aggregate at low weight (ruling of 2026-07-17).
    """
    count, matches = count_pattern_matches(text, _SINGLE_CLAUSE_CONTRAST_PATTERNS)
    return {
        "text": "single-clause-contrast",
        "passed": count == 0,
        "matches": matches,
        "evidence": (
            f"Found {count}: {matches}" if count
            else "No single-clause contrast stand-ins"
        ),
    }


def manufactured_insight_spans(text):
    """Detector check_manufactured_insight: each manufactured-insight frame, overlaps merged."""
    candidates = [
        (match.start(), match.end())
        for _, pattern in MANUFACTURED_INSIGHT
        for match in re.finditer(pattern, text, flags=re.IGNORECASE)
    ]
    return source_spans(text, _collapse_overlapping_matches(text, candidates))


def performed_candour_spans(text):
    """Detector check_performed_candour: every performed-candour frame, overlaps merged."""
    candidates = [
        (match.start(), match.end())
        for _, pattern in PERFORMED_CANDOUR
        for match in re.finditer(pattern, text, flags=re.IGNORECASE)
    ]
    return [
        {"start": start, "end": end, "text": value}
        for start, end, value in _collapse_overlapping_matches(text, candidates)
    ]


def _social_post_reading(text):
    """Each formulaic social-post frame, overlaps merged: `(start, end, text, subtype)`."""
    def read():
        candidates = []
        for subtype, patterns in FORMULAIC_SOCIAL_POST_PATTERNS.items():
            for pattern in patterns:
                for match in re.finditer(pattern, text, flags=re.IGNORECASE):
                    candidates.append((match.start(), match.end(), subtype))
        return _collapse_overlapping_matches(text, candidates)
    return _once(("social posts", text), read)


def social_spans(text):
    """Detector social_spans: each formulaic social-post frame, overlaps merged."""
    return source_spans(text, _social_post_reading(text))


STACCATO_FORMULA_PATTERNS = word_lists.get_alternatives(_word_lists, "staccato_formulas")


# Patterns _strip_list_numbers and the functions after it read, named so the app's build can read them from here.
_LIST_NUMBER_PREFIX = re.compile(r"^([ \t]*(?:>[ \t]*)*)([0-9]{1,2})[.)][ \t]+")


def _strip_list_numbers(text):
    """Mae, 2026-09-14: only real list numbers are markers, not sentences.

    A one- or two-digit number opening a line is a list number when it is 1, when
    the line above carries the number before it, or when the line below carries
    the number after it. A year that opens a line ("2020. That year...") is prose.
    """
    # A list may be broken by paragraphs between its items ("1. ...\n\nText.\n\n2. ..."),
    # so "above" and "below" mean the nearest numbered line either way.
    return _list_numbers_stripped(text)[0]


def _list_numbers_stripped(text):
    """_strip_list_numbers(text), and for each of its characters (and its end) where that character stands in
    `text`: the list numbers are the only characters taken out."""
    lines = text.split("\n")
    numbers = [_LIST_NUMBER_PREFIX.match(line) for line in lines]
    out = []
    places = []
    line_start = 0
    last = None
    for index, (line, match) in enumerate(zip(lines, numbers)):
        if index:
            places.append(line_start - 1)  # the line break before this line
        listed = False
        if match:
            n = int(match.group(2))
            after = next((m for m in numbers[index + 1:] if m), None)
            listed = n == 1 or last == n - 1 or (after is not None and int(after.group(2)) == n + 1)
            if listed:
                last = n
        if listed:
            kept = len(match.group(1))
            out.append(match.group(1) + line[match.end():])
            places.extend(range(line_start, line_start + kept))
            places.extend(range(line_start + match.end(), line_start + len(line)))
        else:
            out.append(line)
            places.extend(range(line_start, line_start + len(line)))
        line_start += len(line) + 1
    places.append(len(text))
    return "\n".join(out), places


# Email metadata is not a sentence (owner decision Q13, 2026-10-26; SENTENCE-SPLIT.md section 11).
# Only actual metadata goes, on evidence of its form:
# - a header block: field lines ("Subject: ...", "From: ...", "Date: ...") with short, field-shaped
#   values, at most one blank line apart, either opening the text (within its first five lines) or
#   two or more together anywhere (a quoted reply). A sentence run into a label ("To: be honest, I
#   never knew.") is not a field value and stays a sentence;
# - the closing signature block that ends the text: a sign-off line ("Best,", "With warm thanks,",
#   or a short closing line ending in a comma before a signature-shaped name; without a letter, the
#   closing must be a valediction and the name one line) and up to four name, title or contact lines. A bare sign-off word ("Love", "Thanks") needs a letter (a header block or an
#   opening greeting); "Thanks!" needs a name after it. In a letter, a dashed name ("-Alyssa") that
#   ends the text is a signature too.
# Any other closing line, greetings and deliberate fragments stay sentences, wherever they sit.
_EMAIL_FIELD = re.compile(
    r"[ \t]*(" + "|".join(word_lists.get_list(_word_lists, "email_fields")) + r")[ \t]*:[ \t]*(.*?)[ \t]*",
    re.IGNORECASE,
)
_EMAIL_GREETING = re.compile(
    r"[ \t]*(?:" + "|".join(word_lists.get_list(_word_lists, "email_greetings")) + r")\b[^.!?\n]{0,40},[ \t]*",
    re.IGNORECASE,
)
def _thanks_pattern():
    parts = []
    for row in word_lists.get_rows(_word_lists, "closing_thanks_forms"):
        phrase = row["phrase"].replace(" ", r"[ \t]+")
        if row.get("optional_tail"):
            phrase += rf"(?:[ \t]+{row['optional_tail']})?"
        parts.append(phrase)
    return "|".join(parts)


_EMAIL_SIGNOFF_ROWS = word_lists.get_rows(_word_lists, "email_signoff_phrases")
_YOURS_ENDING_ROWS = word_lists.get_rows(_word_lists, "closing_yours_endings")
_THANKS_PATTERN = _thanks_pattern()
_YOURS_MODIFIER_WORDS = "|".join(row["word"] for row in _YOURS_ENDING_ROWS if row["takes_modifiers"])
_YOURS_PLAIN_WORDS = "|".join(row["word"] for row in _YOURS_ENDING_ROWS if not row["takes_modifiers"])
_YOURS_TRULY_WORDS = "|".join(
    rf"{row['word']}(?:[ \t]+{row['optional_tail']})?" if row.get("optional_tail") else row["word"]
    for row in _YOURS_ENDING_ROWS if row["takes_modifiers"]
)

_SIGN_OFF = re.compile(
    r"[ \t]*(?:(?:with[ \t]+)?(?:" + "|".join(phrase.replace(" ", r"[ \t]+") for phrase in word_lists.get_alternatives(_word_lists, "email_signoff_modifiers")) + r")?[ \t]*"
    + r"(?:" + "|".join(word_lists.get_list(_word_lists, "valediction_nouns")) + ")|"
    + "|".join(word_lists.get_list(_word_lists, "email_standalone_signoffs")) + rf"|{_YOURS_MODIFIER_WORDS}(?:[ \t]+(?:"
    + "|".join(word_lists.get_list(_word_lists, "email_yours_modifiers")) + r"))?|"
    + "|".join(row["phrase"].replace(" ", r"[ \t]+") for row in _EMAIL_SIGNOFF_ROWS) + rf"|{_THANKS_PATTERN})"
    + r"(?:[ \t]*,[ \t]*[^.!?,\n]{1,40})?[ \t]*[,!]?[ \t]*",
    re.IGNORECASE,
)
_DATE_WORD = re.compile(
    r"\d|\b(?:" + "|".join(word_lists.get_list(_word_lists, "email_date_abbreviations")) + r")",
    re.IGNORECASE,
)
_CONTACT_LINE = re.compile(r'\S*@\S*|(?:https?://|www\.)\S+|(?:[A-Za-z]+\.?:?[ \t]*)?[+(]?\d[\d \t().\-/]{4,}\d')
_PLACEHOLDER_LINE = re.compile(r'\[[^\]\n]{1,40}\]')
# A placeholder opening a signature line ("[Your Company Name] Team"), not code ("[{'name': ...").
_PLACEHOLDER_START = re.compile(r"\[[A-Za-z][A-Za-z .'’-]{0,39}\]")
_DASHED_NAME = re.compile(r'(?:-|[–—~][ \t]*)(\S.*)')
_NAME_CONNECTORS = frozenset(word_lists.get_list(_word_lists, "signature_name_connectors"))
_STORY_ENDS = frozenset(word_lists.get_list(_word_lists, "story_endings"))
_email_date_fields = word_lists.get_set(_word_lists, "email_date_fields")
_email_subject_fields = word_lists.get_set(_word_lists, "email_subject_header_labels")


def _field_value(label, value):
    """Whether `value` has the shape of the `label` field's value rather than of a sentence."""
    label, words = label.lower(), value.split()
    if label in _email_subject_fields:
        return len(words) <= 16 and not value.endswith('.')
    if label in _email_date_fields:
        return len(words) <= 10 and value[-1] not in '.!?' and _DATE_WORD.search(value) is not None
    # From, To, Cc, Bcc, Reply-To: addresses, or a list of short names.
    if '@' in value:
        return True
    parts = [part.strip() for part in re.split(r'[,;]', value) if part.strip()]
    return (value[-1] not in '.!?' and bool(parts)
            and all(len(part.split()) <= 4 and (part[0].isupper() or part[0] in '"“<[') for part in parts))


def _header_lines(lines, filled):
    """The lines of the header blocks: field lines with field-shaped (or empty) values, at most one
    blank line apart; a block needs a value, and two lines or a place among the text's first five."""
    kind = {}
    for k in filled:
        match = _EMAIL_FIELD.fullmatch(lines[k])
        if match is not None:
            if not match.group(2):
                kind[k] = 'empty'
            elif _field_value(match.group(1), match.group(2)):
                kind[k] = 'value'
    opening, meta, block = set(filled[:5]), set(), []
    for k in filled + [None]:
        if k is not None and k in kind and (not block or k - block[-1] <= 2):
            block.append(k)
            continue
        if block and any(kind[j] == code_labels.META_KIND_VALUE for j in block) and (len(block) > 1 or block[0] in opening):
            meta.update(block)
        block = [k] if k is not None and k in kind else []
    return meta


def _signature_line(line, first):
    """A name, title or contact line of a signature. The line just after the sign-off may also be a
    short description ("Your grateful neighbour") or a user name; a story's closing formula ("The End")
    never is."""
    stripped = line.strip().strip('*_').strip()
    if not stripped or len(stripped) > 50 or stripped.lower().rstrip('.!') in _STORY_ENDS:
        return False
    if _CONTACT_LINE.fullmatch(stripped) or _PLACEHOLDER_LINE.fullmatch(stripped):
        return True
    tokens = stripped.split()
    if len(tokens) > 6 or stripped[-1] in '!?':
        return False
    if first and stripped[-1] != '.' and (len(tokens) == 1 or (len(tokens) <= 5 and (stripped[0].isupper() or stripped[0] == '['))):
        return True
    for n, token in enumerate(tokens):
        token = token[:-1] if token.endswith(',') else token
        if n and token.lower() in _NAME_CONNECTORS:
            continue
        letters = token[:-1] if token.endswith('.') else token
        if not letters or not letters[0].isupper() or not all(ch.isalpha() or ch in "'’-." for ch in letters):
            return False
        if token.endswith('.') and sum(ch.isalpha() for ch in letters) > 4:
            return False
    return True


def _closing_line(line):
    """A short closing line that ends in a comma ("Looking forward to it,"), not a greeting."""
    stripped = line.strip()
    return stripped.endswith(',') and len(stripped.split()) <= 10 and not _EMAIL_GREETING.fullmatch(line)


# A valediction: a known closing word or phrase ("Love always", "With warm thanks and appreciation",
# "Saludos", "Goodbye", "Inscrutably yours") or a possessive closing with a relationship noun ("Your
# father", "Always your proud father"). Without a letter, only a valediction makes a comma-ended closing
# line a sign-off. Words that also end a story or a line of verse ("Always", "Forever", "I love you")
# are not on the list, and "your" needs a relationship noun ("Your turn, / Bob" stays a sentence).
# A possessive closing with a relationship noun ("Your father", "Always your proud father").
_POSSESSIVE_CLOSING_SOURCE = (
    r"(?:(?:" + "|".join(word_lists.get_list(_word_lists, "possessive_closing_adverbs")) + r")[ \t]+)?your[ \t]+(?:[\w'’-]+[ \t]+){0,3}(?:"
    + "|".join(word_lists.get_alternatives(_word_lists, "possessive_closings")) + r")s?"
)
_POSSESSIVE_CLOSING = re.compile(_POSSESSIVE_CLOSING_SOURCE, re.IGNORECASE)
_VALEDICTION_PHRASES = "|".join(
    row["phrase"].replace(" ", r"[ \t]+") for row in _EMAIL_SIGNOFF_ROWS if row["valediction"]
)
_VALEDICTION = re.compile(
    r"(?:with[ \t]+)?(?:(?:so[ \t]+)?(?:" + "|".join(phrase.replace(" ", r"[ \t]+") for phrase in word_lists.get_alternatives(_word_lists, "valediction_modifiers")) + r")[ \t]+)?(?:"
    + "|".join(word_lists.get_list(_word_lists, "valediction_nouns"))
    + r")(?:[ \t]+(?:and|&)[ \t]+(?:[\w'’-]+[ \t]+){0,2}[\w'’-]+)?"
    + rf"(?:[ \t]+(?:{_YOURS_PLAIN_WORDS}|{_YOURS_TRULY_WORDS}))?|"
    + "|".join(word_lists.get_alternatives(_word_lists, "valedictions"))
    + rf"|{_THANKS_PATTERN}|{_VALEDICTION_PHRASES}|{_YOURS_MODIFIER_WORDS}(?:[ \t]+(?:"
    + "|".join(word_lists.get_list(_word_lists, "valediction_yours_modifiers")) + rf"))?|[\w'’-]+ly[ \t]+{_YOURS_MODIFIER_WORDS}|" + _POSSESSIVE_CLOSING_SOURCE,
    re.IGNORECASE,
)


def _signature_name(word, closing):
    """A one-word signature after a closing with no letter evidence is a name only when the name
    lexicon (tagger/name-lexicon.json, KNOWN_PERSON_NAMES) has it ("Ahmed", "Alfred", "Billy",
    "Harding"). The lexicon alone decides, the same in every state; a name outside it ("Priya",
    "Sibly", "SB") stays a short sentence, and "Loved" or "Darling" is never a name."""
    return word.lower() in KNOWN_PERSON_NAMES or _initials(word, closing)


# Patterns _initials and the functions after it read, named so the app's build can read them from here.
_INITIALS_CONSONANTS = re.compile(r'[B-DF-HJ-NP-TV-XZ]{2,3}')
_INITIALS_SHORT = re.compile(r'[A-Z]{1,2}')


def _initials(word, closing):
    """Initials, which need no lexicon. With no vowel (Y counts as one), two or three capitals are
    initials wherever the rule applies ("SB", "RK", "JR", "MD", "SCK"). A single capital, or two
    capitals with a vowel ("AJ"), are initials only after a possessive or relationship closing
    ("Your loving son, / K"), so "Goodbye, / O", "/ OK", "/ NO" and "/ IT" stay sentences. Three
    capitals with a vowel are a word ("GOD", "WOW", "USA", "WHY")."""
    if _INITIALS_CONSONANTS.fullmatch(word):
        return True
    if _INITIALS_SHORT.fullmatch(word):
        return _POSSESSIVE_CLOSING.fullmatch(closing) is not None
    return False


def _closing_signed(closing, names, letter):
    """Whether a comma closing line and the lines after it are a valediction and its signature.

    The comma shape alone is not email evidence: verse, code and titles end lines in commas too. So the
    signature lines must look like a signature (capitalised or a placeholder, with no closing quote,
    bracket or semicolon, and not an all-caps title), and without a letter (a header block or an opening
    greeting) the closing must be a valediction (`_VALEDICTION`) signed by one line: shape alone is not
    evidence ("It was over, / Finally", "Chapter one, / The Beginning" stay sentences).
    """
    head = names[0].strip().strip('*_').strip()
    if not (head[0].isupper() or head[0] == '[') or not all(_signature_line(n, False) for n in names[1:]):
        return False
    for name in names:
        shape = name.strip().strip('*_').strip()
        if shape[-1] in '"”’\');' or (shape[0] == '[' and not _PLACEHOLDER_START.match(shape)):
            return False
        if len(shape.split()) > 1 and shape.upper() == shape and any(ch.isalpha() for ch in shape):
            return False
    if letter:
        return True
    # A one-word name must be in the name lexicon.
    word = names[0].strip().strip('*_').strip().rstrip('.')
    valediction = closing.strip()[:-1].strip()
    if word.isalpha() and not _signature_name(word, valediction):
        return False
    return len(names) == 1 and _VALEDICTION.fullmatch(valediction) is not None


def _email_metadata_lines(text):
    """The indexes of the lines of `text` that are email metadata, not sentences."""
    lines = text.split("\n")
    filled = [k for k, line in enumerate(lines) if line.strip()]
    meta = _header_lines(lines, filled)
    body = [k for k in filled if k not in meta]
    letter = bool(meta) or any(_EMAIL_GREETING.fullmatch(lines[k]) for k in body[:3])
    followers = []
    for k in reversed(body):
        line = lines[k]
        if _SIGN_OFF.fullmatch(line):
            sign_off = line.strip()
            signed = all(_signature_line(lines[j], False) for j in followers[1:])
            if signed and (',' in sign_off or (followers if sign_off.endswith('!') else letter)):
                meta.update([k, *followers])
            break
        if followers and _closing_line(line):
            if _closing_signed(line, [lines[j] for j in followers], letter):
                meta.update([k, *followers])
            break
        if not followers and letter:
            dashed = _DASHED_NAME.fullmatch(line.strip())
            if dashed and _signature_line(dashed.group(1), False):
                meta.add(k)
                break
        if len(followers) >= 4 or not _signature_line(line, True):
            break
        followers.insert(0, k)
    return meta


def _blank_email_metadata(text):
    """`text` with its email metadata lines blanked to spaces, so offsets are kept."""
    meta = _email_metadata_lines(text)
    if not meta:
        return text
    return "\n".join(" " * len(line) if k in meta else line for k, line in enumerate(text.split("\n")))


def _counting_text(text):
    """The text whose sentences are counted: list numbers and email metadata are not sentences."""
    return _strip_list_numbers(_blank_email_metadata(text))


def _staccato_sentences(text):
    """The counted sentences: list numbers and email metadata are not sentences. Read once per
    test run."""
    return _once(("staccato sentences", text), lambda: split_sentences(_counting_text(text)))


def _staccato_prose(text):
    """The counted text's prose paragraphs joined, so headings do not count. Read once per test
    run."""
    return _once(("staccato prose", text), lambda: " ".join(prose_paragraphs(_counting_text(text))))


def _staccato_prose_sentences(text):
    """The sentences of the prose paragraphs, read once per test run."""
    return _once(("staccato prose sentences", text), lambda: split_sentences(_staccato_prose(text)))


def staccato_run(text):
    """Detector staccato_run: the longest run of consecutive counted sentences shorter than
    run_short_sentence_words."""
    run_short_words = threshold_value("no-staccato-sequences", "run_short_sentence_words")
    max_run = current_run = 0
    for sentence in _staccato_sentences(text):
        current_run = current_run + 1 if len(sentence.split()) < run_short_words else 0
        max_run = max(max_run, current_run)
    return [max_run]


def _staccato_opener(sentence, run_short_words):
    """A short sentence's opening word, casefolded; None for a sentence that is not short."""
    if len(sentence.split()) >= run_short_words:
        return None
    match = re.search(r"[^\W_]+(?:['’\-][^\W_]+)*", sentence, re.UNICODE)
    return match.group(0).casefold() if match else None


def staccato_opener(text):
    """Detector staccato_opener: the longest run of consecutive short counted sentences opening
    on the same word."""
    run_short_words = threshold_value("no-staccato-sequences", "run_short_sentence_words")
    max_run = run = 0
    previous = None
    for sentence in _staccato_sentences(text):
        opener = _staccato_opener(sentence, run_short_words)
        run = run + 1 if opener is not None and opener == previous else 1 if opener is not None else 0
        max_run = max(max_run, run)
        previous = opener
    return [max_run]


def _staccato_formulas(text):
    """The exact dramatic-fragment formulas, each with where it stands (`(formula, [start, end])`), read once per
    test run."""
    return _once(("staccato formulas", text),
                 lambda: nonoverlapping_pattern_places(text, STACCATO_FORMULA_PATTERNS))


def staccato_formula_count(text):
    """Detector staccato_formula_count: the exact dramatic-fragment formulas in the text."""
    return [len(_staccato_formulas(text))]


def staccato_short_rate(text):
    """Detector staccato_short_rate: prose sentences of rate_short_sentence_words or fewer per
    1,000 prose words.

    Rate branch (DR-66): short sentences spread through a document rather than
    bunched into a run. Ten words or fewer is the Desaire threshold the Xia
    paper measures, and prose paragraphs are used so headings do not count.
    The numerator is drawn from prose paragraphs, so the denominator must be
    drawn from that same population. Headings and front-matter-only text do
    not change the short-sentence rate."""
    prose_words = len(_staccato_prose(text).split())
    rate_short_words = threshold_value("no-staccato-sequences", "rate_short_sentence_words")
    count = sum(len(sentence.split()) <= rate_short_words for sentence in _staccato_prose_sentences(text))
    return [count / prose_words * 1000 if prose_words else 0.0]


def staccato_prose_lengths(text):
    """Detector staccato_prose_lengths: the whitespace words of each prose sentence."""
    return [len(sentence.split()) for sentence in _staccato_prose_sentences(text) if sentence.strip()]


def decide_staccato_rate(evidence, text):
    """Test no-staccato-sequences/rate: at least rate_minimum_words prose words, and the short
    sentence rate reaches maximum_short_rate_per_1000."""
    (rate,) = evidence["staccato_short_rate"]
    return (len(_staccato_prose(text).split()) >= threshold_value("no-staccato-sequences", "rate_minimum_words")
            and rate >= threshold_value("no-staccato-sequences", "maximum_short_rate_per_1000"))


def decide_staccato_mean(evidence, text):
    """Test no-staccato-sequences/mean: at least minimum_mean_sentences prose sentences, and their
    mean length below maximum_mean_sentence_words.

    Mean branch (DR-79B): prose whose sentences all sit in one short band
    never produces a run, a repeated opener, or enough ten-word sentences to
    trip the rate, but its average still separates the corpora at 13.9 words
    against 17.7. Calibrated on the project corpora, 2026-07-26. A mean needs
    its own floor in sentences, not words: a handful of sentences cannot carry
    a stable average."""
    lengths = evidence["staccato_prose_lengths"]
    mean = sum(lengths) / len(lengths) if lengths else 0.0
    return (len(lengths) >= threshold_value("no-staccato-sequences", "minimum_mean_sentences")
            and mean < threshold_value("no-staccato-sequences", "maximum_mean_sentence_words"))


def _staccato_report_details(text, results):
    """The prose measurements and the passages that illustrate each staccato test."""
    branches = {test_id.partition("/")[2]: row for test_id, row in results.items()}
    fired = {branch: row["fired"] for branch, row in branches.items()}
    formula_text = text
    # An ordered-list number ("1.", "2)") is a list marker, not a sentence, so it
    # never counts toward a run, the rate or the mean.
    sentences = _staccato_sentences(text)
    # Where each counted sentence stands in `text`: the counted text only blanks email metadata and takes list
    # numbers out, so each place maps back through that.
    counted, counted_places = _list_numbers_stripped(_blank_email_metadata(text))
    in_text = lambda at: None if at is None else [counted_places[at[0]], counted_places[at[1] - 1] + 1]
    sentence_places = [in_text(at) for at in _sentence_ranges(counted)]
    formula_found = _staccato_formulas(formula_text)
    formula_matches = [match.strip() for match, _ in formula_found]
    formula_places = [_stripped_range(formula_text, {"start": at[0], "end": at[1]}) for _, at in formula_found]
    minimum_run = threshold_value("no-staccato-sequences", "minimum_run")
    run_short_words = threshold_value("no-staccato-sequences", "run_short_sentence_words")
    (max_run,) = branches["run"]["evidence"]["staccato_run"]
    # Runs of consecutive short sentences that all open on the same word. The
    # declared minimum is a run length, so a run of three is reported once as a
    # run rather than as two overlapping pairs.
    minimum_opener_run = threshold_value(
        "no-staccato-sequences", "minimum_repeated_opener_run"
    )
    repeated_opening_runs = []
    repeated_opening_places = []
    current_opener_run = []

    def close_opener_run():
        if len(current_opener_run) >= minimum_opener_run:
            repeated_opening_runs.append(
                " ".join(sentence.strip() for _opener, sentence, _at in current_opener_run)
            )
            first, last = current_opener_run[0][2], current_opener_run[-1][2]
            repeated_opening_places.append([first[0], last[1]] if first and last else None)

    for sentence, at in zip(sentences, sentence_places):
        opener = _staccato_opener(sentence, run_short_words)
        if opener is not None and current_opener_run and opener == current_opener_run[0][0]:
            current_opener_run.append((opener, sentence, at))
            continue
        close_opener_run()
        current_opener_run = [(opener, sentence, at)] if opener is not None else []
    close_opener_run()
    # Rate branch (DR-66): the rate and its gate are the rate test's (staccato_short_rate).
    prose_words = len(_staccato_prose(text).split())
    rate_short_words = threshold_value(
        "no-staccato-sequences", "rate_short_sentence_words"
    )
    # Where each prose sentence stands: the prose sentences are cut, in order, from the counted text's prose
    # paragraphs joined with single spaces.
    regions = prose_paragraph_regions(counted)
    prose_all = _staccato_prose_sentences(text)
    prose_places = ([in_text(at) for at in _aligned_in(counted, prose_all, regions[0][1], regions[-1][2])]
                    if regions else [None] * len(prose_all))
    short_found = [
        (sentence.strip(), at)
        for sentence, at in zip(prose_all, prose_places)
        if len(sentence.split()) <= rate_short_words
    ]
    short_sentences = [sentence for sentence, _ in short_found]
    short_sentence_count = len(short_sentences)
    (short_rate,) = branches["rate"]["evidence"]["staccato_short_rate"]
    rate_failed = fired["rate"]
    # Mean branch (DR-79B): the mean and its floor are the mean test's (staccato_prose_lengths).
    maximum_mean = threshold_value(
        "no-staccato-sequences", "maximum_mean_sentence_words"
    )
    prose_found = [(s, at) for s, at in zip(prose_all, prose_places) if s.strip()]
    prose_sentences = [s for s, _ in prose_found]
    lengths = branches["mean"]["evidence"]["staccato_prose_lengths"]
    mean_sentence_words = sum(lengths) / len(lengths) if lengths else 0.0
    mean_failed = fired["mean"]
    # The finding is the document's average, but the reader still needs the
    # complete qualifying population rather than an arbitrary first-five
    # sample of the sentences sitting in the band.
    band_found = []
    if mean_failed:
        band_words = threshold_value(
            "no-staccato-sequences", "mean_band_sample_words"
        )
        band_found = [
            (s.strip(), at) for s, at in prose_found
            if abs(len(s.split()) - mean_sentence_words) <= band_words
        ]

    found = []
    if fired["run"] and max_run > 0:
        runs = []
        current_run = []
        for sentence, at in zip(sentences, sentence_places):
            if len(sentence.split()) < run_short_words:
                current_run.append((sentence, at))
                continue
            if len(current_run) >= minimum_run:
                runs.append(current_run)
            current_run = []
        if len(current_run) >= minimum_run:
            runs.append(current_run)
        found = [
            (sentence.strip(), at, "run")
            for run in runs
            for sentence, at in run
            if sentence.strip()
        ]
    found.extend((match, at, "opener") for match, at in zip(repeated_opening_runs, repeated_opening_places))
    found.extend((match, at, "formula") for match, at in zip(formula_matches, formula_places))
    if rate_failed:
        found.extend((match, at, "rate") for match, at in short_found)
    found.extend((match, at, "mean") for match, at in band_found)
    # A sentence is listed once per place it appears in the draft, so two
    # separate identical runs both stay while one sentence reached by two
    # branches is listed once, as a finding of each test that reached it at
    # that place: a branch's finding joins the listed entry at its own place,
    # else the first listed entry of the same words that branch has not yet
    # reached.
    remaining = {}
    listed = []
    for match, at, branch in found:
        if match not in remaining:
            remaining[match] = max(formula_text.count(match), 1)
        if remaining[match] > 0:
            listed.append((match, at, {branch}))
            remaining[match] -= 1
            continue
        same = [entry for entry in listed if entry[0] == match]
        entry = (next((e for e in same if at is not None and e[1] == at), None)
                 or next((e for e in same if branch not in e[2]), same[0]))
        entry[2].add(branch)
    matches = [match for match, _, _ in listed]
    # Each place is read by position, not searched for, so it is handed over as given: a sentence the counting skips
    # part of (a list number) is still quoted as the draft has it there.
    locations = [at for _, at, _ in listed]
    _carry_locations(locations)
    evidence = []
    if fired["run"]:
        evidence.append(f"sequence of {max_run} consecutive short sentences")
    if formula_matches:
        evidence.append(f"exact dramatic-fragment formula(s): {formula_matches}")
    if repeated_opening_runs:
        evidence.append(
            f"short-fragment run(s) sharing an opener: {repeated_opening_runs}"
        )
    if rate_failed:
        evidence.append(
            f"{short_sentence_count} sentences of ten words or fewer at "
            f"{short_rate:.1f} per 1000 words"
        )
    if mean_failed:
        evidence.append(
            f"mean sentence length {mean_sentence_words:.1f} words "
            f"(target: {maximum_mean:g} or more)"
        )
    return {
        "matches": matches,
        "locations": locations,
        "match_tests": [_tests_named("no-staccato-sequences", branches) for _, _, branches in listed],
        "evidence": (
            f"Found {'; '.join(evidence)}"
            if evidence
            else f"Max consecutive short sentences: {max_run}"
        ),
    }


# Openers that never count as anaphora repetition, shared by the sentence and
# paragraph checks so the two can never drift apart. Extracted for the app
# build (the app build's extraction manifest); the leading underscore
# keeps this exclusion list out of the generated watch lists.
# In the order the catalogue's line shows them.
_ANAPHORA_OPENER_STOPWORDS = tuple(word_lists.get_list(_word_lists, "anaphora_opener_stopwords"))


_BARE_OPENING_QUOTE = re.compile(r"[\"“‘'«]+")


def _anaphora_opener(sentence):
    """A sentence's first word, lowercased. A bare opening quotation mark (`" A thousand thanks`,
    common in OCR text) is not a word: the word after it opens the sentence."""
    words = sentence.split()
    while words and _BARE_OPENING_QUOTE.fullmatch(words[0]):
        words = words[1:]
    return words[0].lower() if words else ""


def _opener_runs(openers):
    """The longest run of one opener repeated, a stopword never counting: `(run, opener, last
    index of the run)`; a run is at least 1."""
    max_run = 1
    current_run = 1
    worst_word = ""
    longest_run_end = 0
    for i in range(1, len(openers)):
        prev_start = openers[i - 1]
        curr_start = openers[i]
        if prev_start == curr_start and prev_start not in _ANAPHORA_OPENER_STOPWORDS:
            current_run += 1
            if current_run > max_run:
                max_run = current_run
                worst_word = curr_start
                longest_run_end = i
        else:
            current_run = 1
    return max_run, worst_word, longest_run_end


def _anaphora_reading(text):
    """The sentences and their longest same-opener run, read once per test run."""
    def read():
        sentences = split_sentences(text)
        return sentences, _opener_runs([_anaphora_opener(sentence) for sentence in sentences])
    return _once(("anaphora", text), read)


def sentence_anaphora_runs(text):
    """Detector sentence_anaphora_runs: the longest run of consecutive sentences opening on the
    same word (none when there is no sentence)."""
    sentences, (max_run, _, _) = _anaphora_reading(text)
    return [max_run] if sentences else []


def _activation_shortfall(requirement, needed, observed):
    return {"activation": {"requirement": requirement, "needed": needed, "observed": observed}}


# Patterns _paragraph_anaphora_reading and the functions after it read, named so the app's build can read them from here.
_BLOCK_NON_PROSE = re.compile(r'^(#{1,6}\s|[-*+]\s|\d+[.)]\s|>)')


def _paragraph_anaphora_reading(text):
    """Each prose paragraph's opening word with its first line, and the longest run of one
    opener, read once per test run."""
    def read():
        openers, starts = [], []
        offset = 0
        for piece in text.split('\n\n'):
            block, at = piece.strip(), offset + len(piece) - len(piece.lstrip())
            offset += len(piece) + 2
            if not block:
                continue
            first_line = block.split('\n', 1)[0].lstrip()
            # Headings, list items, and blockquotes are not prose paragraphs.
            if _BLOCK_NON_PROSE.match(first_line):
                continue
            words = block.split()
            if not words:
                continue
            word = words[0].strip('*_`"\'().,;:!?').lower()
            if word:
                openers.append((word, first_line))
                starts.append(at + len(block.split('\n', 1)[0]) - len(first_line))
        return openers, _opener_runs([word for word, _ in openers]), starts
    return _once(("paragraph anaphora", text), read)


def paragraph_anaphora_runs(text):
    """Detector paragraph_anaphora_runs: the longest run of consecutive prose paragraphs opening
    on the same word; headings, list items and quote lines are not prose paragraphs."""
    _, (max_run, _, _), _ = _paragraph_anaphora_reading(text)
    return [max_run]


def collaborative_artifact_spans(text):
    """Detector check_collaborative_artifacts: each assistant-residue phrase, noun readings dropped, overlaps merged (lowered_list_spans)."""
    return lowered_list_spans(text, COLLABORATIVE_ARTIFACTS)


CURLY_QUOTES = "\u201c\u201d\u2018\u2019"


def curly_quote_spans(text):
    """Detector check_curly_quotes: each curly quotation mark or apostrophe."""
    return character_spans(text, CURLY_QUOTES)


def sentence_lengths(text):
    """Detector sentence_lengths: the whitespace words of each counted sentence. List numbers and
    email metadata are not sentences (Q13)."""
    return [len(sentence.split()) for sentence in split_sentences(_counting_text(text))]


def decide_sentence_variance(evidence, text):
    """Test sentence-length-variance: at least minimum_words words of the text and
    minimum_sentences counted sentences, and the standard deviation of their lengths at or
    below minimum_stdev."""
    lengths = evidence["sentence_lengths"]
    if (len(lengths) < threshold_value("sentence-length-variance", "minimum_sentences")
            or len(text.split()) < threshold_value("sentence-length-variance", "minimum_words")):
        return False
    # DR-79A: the inherited threshold of 4 sat below the entire observed range
    # (the flattest document in either corpus reaches 4.4), so the check never
    # fired on real prose. Calibrated to 9 against the project corpora,
    # 2026-07-26: 72% of generated documents and 11% of human ones.
    return stdev(lengths) <= threshold_value("sentence-length-variance", "minimum_stdev")


def _literal_and_pattern_matches(text, literals, patterns):
    """Every occurrence of every watched literal, then every pattern hit.

    A watched word repeated four times is four findings, not one: the reader
    is shown each place they wrote it. A literal occurrence that a pattern hit
    already covers is dropped, so the same words are never reported twice.
    Returns `(literal hits, pattern hits)`, each `(start, end, text)`: a literal
    is found in `text.lower()`, by the list's order, and a pattern in `text`.
    """
    text_lower = text.lower()
    covered = []
    pattern_found = []
    for pattern in patterns:
        for match in re.finditer(pattern, text, re.IGNORECASE):
            covered.append((match.start(), match.end()))
            pattern_found.append((match.start(), match.end(), match.group(0)))
    found = []
    for word in literals:
        start = text_lower.find(word)
        while start >= 0:
            end = start + len(word)
            if not any(hit_start < end and start < hit_end for hit_start, hit_end in covered):
                found.append((start, end, word))
            start = text_lower.find(word, end)
    return found, pattern_found


def _promotional_reading(text):
    """The promotional words and patterns, read once per test run on the text with the clinical
    "profound hearing loss" blanked."""
    return _once(("promotional", text), lambda: _literal_and_pattern_matches(
        _mask_clinical_hearing_loss(text), PROMOTIONAL, PROMOTIONAL_PATTERNS))


def promotional_word_spans(text):
    """Detector PROMOTIONAL: each promotional word, outside the patterns' hits and the clinical
    "profound hearing loss"."""
    return lowered_source_spans(_mask_clinical_hearing_loss(text), _promotional_reading(text)[0])


def promotional_pattern_spans(text):
    """Detector PROMOTIONAL_PATTERNS: each promotional pattern's hit."""
    return source_spans(_mask_clinical_hearing_loss(text), _promotional_reading(text)[1])


def _significance_reading(text):
    """The significance words and emphasis frames, read once per test run."""
    return _once(("significance", text), lambda: _literal_and_pattern_matches(
        text, SIGNIFICANCE_INFLATION, SIGNIFICANCE_EMPHASIS_FRAMES))


def significance_word_spans(text):
    """Detector SIGNIFICANCE_INFLATION: each significance-inflating word, outside the frames' hits."""
    return lowered_source_spans(text, _significance_reading(text)[0])


def significance_pattern_spans(text):
    """Detector SIGNIFICANCE_EMPHASIS_FRAMES: each emphasis frame's hit."""
    return source_spans(text, _significance_reading(text)[1])


_clinical_hearing_loss = "|".join(
    r"\b" + row["word"] + r"(?=[ \t]+" + row["followed_by"].replace(" ", r"[ \t]+") + r"\b)"
    for row in word_lists.get_rows(_word_lists, "clinical_hearing_loss")
)


def _mask_clinical_hearing_loss(text):
    # Mae's U12 literal clinical exception; preserve offsets and other hits.
    return re.sub(_clinical_hearing_loss,
                  lambda match: " " * len(match.group()), text, flags=re.IGNORECASE)


def _np_pronoun_groups(pron_rows):
    non_third = [r["word"] for r in pron_rows if not r["third_person"]]
    third_pl = [r["word"] for r in pron_rows if r["third_person"] and r["plural"]]
    third_sg = [r["word"] for r in pron_rows if r["third_person"] and not r["plural"]]
    inanimate = [r["word"] for r in pron_rows if r["inanimate"]]
    third_sg_anim = [r["word"] for r in pron_rows if r["third_person"] and not r["plural"] and not r["inanimate"]]
    return (
        "|".join(non_third + third_pl + third_sg),
        "|".join(rf"{r['word']}\b" for r in pron_rows),
        "|".join(inanimate + third_sg_anim + third_pl),
        "|".join(inanimate + third_pl + third_sg_anim),
    )


def _np_ordered_articles_and_copulas(art_rows, copula_rows):
    articles = "|".join(row["word"] for row in art_rows)
    articles_def_first = "|".join([r["word"] for r in art_rows if r["definite"]] + [r["word"] for r in art_rows if not r["definite"]])
    copulas = "|".join(r["word"] for r in copula_rows)
    non_am_copulas = "|".join(r["word"] for r in copula_rows if r["non_am"])
    sg_copulas = "|".join(r["word"] for r in copula_rows if r["sg_tense"])
    sg_then_pl_copulas = "|".join(
        [r["word"] for r in copula_rows if r["sg_tense"]]
        + [r["word"] for r in copula_rows if r["non_am"] and not r["sg_tense"]]
    )
    return articles, articles_def_first, copulas, non_am_copulas, sg_copulas, sg_then_pl_copulas


def _negative_parallelism_fragments():
    apo = r"'"
    dash = r"[\-–—]"  # hyphen, en dash, em dash
    deictic_raw = "|".join(word_lists.get_list(_word_lists, "negative_parallelism_singular_deictics"))
    deictic = rf"(?:{deictic_raw})"
    subj_nouns = "|".join(word_lists.get_list(_word_lists, "negative_parallelism_subject_nouns"))
    subject = rf"(?:{deictic_raw}|the (?:{subj_nouns}))"
    short_neg_rows = word_lists.get_rows(_word_lists, "negative_parallelism_short_negations")
    short_negs = "|".join(r["short"] for r in short_neg_rows)
    copula_negs = "|".join(rf"{r['stem']}{apo}t|{r['expanded']}" for r in short_neg_rows)
    neg_core = rf"{copula_negs}|{short_negs}"
    present_sing_neg = "|".join(
        r["stem"] + apo + "t|" + r["expanded"].replace(" ", r"\s+")
        for r in short_neg_rows if r["singular_present"]
    )
    deictic_short_negs = "|".join([
        *(rf"{r['stem']}{apo}t" for r in short_neg_rows if r["singular"]),
        *(r["short"] for r in short_neg_rows if r["singular"]),
    ])
    copula_rows = word_lists.get_rows(_word_lists, "negative_parallelism_copulas")
    art_rows = word_lists.get_rows(_word_lists, "negative_parallelism_articles")
    articles, articles_def_first, copulas, non_am_copulas, sg_copulas, sg_then_pl_copulas = (
        _np_ordered_articles_and_copulas(art_rows, copula_rows)
    )
    pol_rows = word_lists.get_rows(_word_lists, "negative_parallelism_polarity_adverbs")
    not_never = "|".join(r["word"] for r in pol_rows if r["pair_with_aux"])
    reversal_end = "|".join(r["word"] for r in pol_rows if r["standalone_reversal"])
    neg = rf"(?:not|{neg_core})"
    soft = "|".join(word_lists.get_list(_word_lists, "negative_parallelism_emphasis_softeners"))
    abstract = "|".join(word_lists.get_list(_word_lists, "negative_parallelism_abstract_nouns"))
    becomes_map = word_lists.get_map(_word_lists, "negative_parallelism_become_forms")
    becomes = "|".join(becomes_map.values())
    first_become = becomes_map["become"]
    affirm_openers = "|".join(word_lists.get_list(_word_lists, "negative_parallelism_affirm_openers"))
    become_openers = "|".join(rf"{w} {first_become}" for w in word_lists.get_list(_word_lists, "negative_parallelism_singular_deictics"))
    pron = rf"(?:{affirm_openers}|{become_openers})"
    deictic_positive = rf"{deictic}(?:{apo}s|\s+(?:{sg_copulas}|{first_become}))"
    deictic_negative = rf"{deictic}(?:{apo}s\s+(?:{not_never})|\s+(?:{sg_copulas})\s+(?:{not_never})|\s+(?:{deictic_short_negs}))"
    nonparallel_adj = "|".join(word_lists.get_list(_word_lists, "negative_parallelism_nonparallel_adjectives"))
    nonparallel_prep = "|".join(word_lists.get_list(_word_lists, "negative_parallelism_nonparallel_preps"))
    nonparallel_open = "|".join(p.replace(" ", r"\s+") for p in word_lists.get_list(_word_lists, "negative_parallelism_nonparallel_openings"))
    nonparallel_opening = rf"(?:{nonparallel_adj})\s+(?:{nonparallel_prep})\b|until\b|{nonparallel_open}\b"
    negative_predicate = rf"(?!\s*(?:{nonparallel_opening}))\s*(?P<nv>[A-Za-z][\w’'-]*)[^;:.!?\n]{{0,119}}"
    part_suf = "|".join(word_lists.get_list(_word_lists, "negative_parallelism_participle_suffixes"))
    participle_excl = "|".join(word_lists.get_list(_word_lists, "negative_parallelism_participle_exclusions"))
    noun_resume_predicate = rf"(?!\s*(?:{nonparallel_opening}|[A-Za-z][\w’'-]*(?:{part_suf})\b|{participle_excl}\b))\s*(?P<nv>[A-Za-z][\w’'-]*)[^;:.!?\n]{{0,119}}"
    aux = "|".join(word_lists.get_list(_word_lists, "relative_auxiliary_tail"))
    extra_aux = "|".join(word_lists.get_list(_word_lists, "negative_parallelism_extra_auxiliaries"))
    stems = "|".join(word_lists.get_list(_word_lists, "negative_parallelism_contracted_stems"))
    negative_aux = rf"(?P<nx>{aux}|{extra_aux})(?:\s+(?:{not_never})|n{apo}t|not)"
    positive_verb = rf"(?!(?:(?:{aux})\s+(?:{not_never})|(?:{stems}){apo}t)\b)(?:{aux}|[A-Za-z][\w’'-]*)"
    connectors = "|".join(p.replace(" ", r"\s+") for p in word_lists.get_list(_word_lists, "negative_parallelism_connectors"))
    rev_aux = "|".join(word_lists.get_list(_word_lists, "negative_parallelism_reversal_auxiliaries"))
    rev_stems = "|".join(word_lists.get_list(_word_lists, "negative_parallelism_reversal_stems"))
    reversal_negative_aux = rf"(?:(?:{rev_aux})\s+(?:{not_never})|(?:{rev_stems}){apo}t|{reversal_end})"
    pron_list, pronoun_lookahead, noun_resume_pronouns, clause_resume_pronouns = _np_pronoun_groups(
        word_lists.get_rows(_word_lists, "negative_parallelism_pronoun_subjects")
    )
    subj_mods = "|".join(word_lists.get_list(_word_lists, "negative_parallelism_subject_modifiers"))
    return SimpleNamespace(
        apo=apo, dash=dash, subject=subject, neg=neg, neg_core=neg_core,
        present_sing_neg=present_sing_neg, soft=rf"(?:{soft})",
        core_soft="(?:" + "|".join(word_lists.get_list(_word_lists, "negative_parallelism_softeners")) + ")",
        abstract=rf"(?:{abstract})", pron=pron, sep=rf"[;:,{dash[1:-1]}]",
        deictic_positive=deictic_positive, deictic_negative=deictic_negative,
        negative_predicate=negative_predicate, noun_resume_predicate=noun_resume_predicate,
        negative_aux=negative_aux, positive_verb=positive_verb,
        reversal_connector=rf"(?:{connectors})",
        noun_subject=rf"(?P<np_subject>(?:{subj_mods})\s+[A-Za-z][\w’'-]*(?:\s+[A-Za-z][\w’'-]*){{0,2}})",
        reversal_subject=r"(?P<reversal_subject>[A-Za-z][\w’'-]*(?:\s+[A-Za-z][\w’'-]*){0,3}?)",
        reversal_negative_aux=reversal_negative_aux,
        reversal_clause_boundary=r"[;.!?]\s*(?:[\"'”’*_`)\]]+\s*)?",
        resumptive_subject=rf"(?!{pronoun_lookahead})[A-Za-z][\w’'-]*(?:\s+[A-Za-z][\w’'-]*){{0,11}}?",
        copulas=copulas, non_am_copulas=non_am_copulas, sg_copulas=sg_copulas, sg_then_pl_copulas=sg_then_pl_copulas,
        becomes=becomes, becomes_one=first_become,
        not_never=not_never,
        subordinators="|".join(word_lists.get_list(_word_lists, "negative_parallelism_subordinators")),
        focus_adverbs="|".join(word_lists.get_list(_word_lists, "negative_parallelism_focus_adverbs")),
        contrast_adverbs="|".join(word_lists.get_list(_word_lists, "negative_parallelism_contrast_adverbs")),
        do_aux="|".join(word_lists.get_list(_word_lists, "finite_do_forms")),
        deictic=deictic, deictic_raw=deictic_raw,
        plural_deictics="|".join(word_lists.get_list(_word_lists, "negative_parallelism_plural_deictics")),
        pron_list=pron_list,
        noun_resume_pronouns=noun_resume_pronouns,
        clause_resume_pronouns=clause_resume_pronouns,
        verb_suffixes="|".join(word_lists.get_list(_word_lists, "negative_parallelism_verb_suffixes")),
        articles=articles,
        articles_def_first=articles_def_first,
        third_sing_pronouns=word_lists.get_list(_word_lists, "negative_parallelism_third_singular_pronouns"),
        surface_open="|".join(word_lists.get_list(_word_lists, "negative_parallelism_surface_openers")),
        reality_pivots="|".join(word_lists.get_list(_word_lists, "negative_parallelism_reality_pivots")),
        reframe_nouns="|".join(word_lists.get_list(_word_lists, "negative_parallelism_reframe_nouns")),
        reframe_comp="|".join(word_lists.get_list(_word_lists, "negative_parallelism_reframe_comparatives")),
        reframe_real="|".join(word_lists.get_list(_word_lists, "negative_parallelism_reframe_real_nouns")),
        reframe_open="|".join(word_lists.get_list(_word_lists, "negative_parallelism_reframe_openers")),
        reframe_contrast="|".join(word_lists.get_list(_word_lists, "negative_parallelism_reframe_contrast_markers")),
        slogan=word_lists.get_map(_word_lists, "negative_parallelism_slogan_phrases"),
    )


def _negative_parallelism_pattern_lists():
    # Patterns are written against the original text directly. Smart-quote
    # apostrophes and em/en dashes are accepted explicitly so the regex
    # detects the same cases the old normalize-then-match path caught, and
    # `m.group(0)` returns a verbatim slice of the original input — the
    # audit-shape verbatim-quote check requires it (PR #15 lesson).
    f = _negative_parallelism_fragments()
    apo, dash, sep = f.apo, f.dash, f.sep
    s = f.slogan

    def sp(key):
        return s[key].replace(" ", r"\s+")

    def parallel_after_stop(parallel):
        return (
            rf"(?:{sep}\s*(?:{f.reversal_connector}\s*,?\s*)?"
            rf"|[.!?]\s*{f.reversal_connector}\s*,?\s*"
            rf"|[.!?]\s*(?=(?:[\w’'-]+\s+){{0,5}}(?:{parallel})\b)"
            rf"|[.!?]\s*(?=(?:[\w’'-]+,?[ \t]+){{1,5}}[\w’'-]+[.!?;]))"
        )

    repeated_verb = rf"(?P=nv)(?:{f.verb_suffixes})?"
    structural_sep = parallel_after_stop(rf"(?P=nx)|{repeated_verb}")
    structural_sep_nv = parallel_after_stop(rf"{repeated_verb}|{f.copulas}")
    structural_sep_apos = parallel_after_stop(rf"{repeated_verb}|{f.non_am_copulas}|[\w’'-]+{apo}(?:s|re)")
    subject_parenthetical = r"(?:,\s+[^,;.!?\n]{1,40},)?"
    resumption_lead = r"[A-Za-z][\w’'-]*(?:[ \t]+[A-Za-z][\w’'-]*){0,4},[ \t]+"
    bridge = rf"(?:{structural_sep}|(?:{sep}|[.!])[ \t]*{resumption_lead})"
    bridge_nv = rf"(?:{structural_sep_nv}|(?:{sep}|[.!])[ \t]*{resumption_lead})"
    resumption_start = r"(?:^|(?<=[.!?])|(?<=\n))\s*[\"'“‘*_`(\[]*"
    np_end = rf"{f.negative_predicate}{structural_sep}"
    resumptive_tail = rf"{bridge_nv}(?:{f.clause_resume_pronouns})(?:{apo}s|{apo}re|\s+{f.positive_verb})\b"
    clause_gap = r"[^.!?\n]{1,80}"

    hard_patterns = [
        (
            rf"(?:^|(?<=[.!?;]))\s*[\"'“‘*_`(\[]*{f.reversal_subject}\s+{f.reversal_negative_aux}\s+[^;.!?\n]{{1,120}}"
            rf"{f.reversal_clause_boundary}(?:(?P=reversal_subject)\s+{f.reversal_negative_aux}\s+[^;.!?\n]{{1,120}}"
            rf"{f.reversal_clause_boundary})+(?:{f.reversal_connector}\s*,?\s*(?P=reversal_subject)\s+"
            rf"(?!{f.reversal_negative_aux}\b)[^;.!?\n]{{1,120}}|(?P=reversal_subject)\s+(?:{f.do_aux})\s+(?!not\b)[^;.!?\n]{{1,120}}"
            rf"|what\s+(?P=reversal_subject)\s+(?:(?:{f.do_aux})\s+)?have\s+is\s+[^;.!?\n]{{1,120}})(?:[;.!?]|$)"
        ),
        rf"\b{sp('stop_thinking')}\s+[^.!?\n]{{1,80}}[.!?]\s+{sp('start_thinking')}\s+[^.!?\n]{{1,80}}",
        rf"(?:^|(?<=[.!?]))\s*[^.!?\n]{{1,80}}\s+(?:{f.present_sing_neg})\s+{sp('future')}[.!?]\s+[^.!?\n]{{1,80}}\s+is(?:[.!?]|$)",
        rf"(?:^|(?<=[.!?]))\s*[^.!?\n]{{1,80}}\s+{sp('dead')}[.!?]\s+[^.!?\n]{{1,80}}\s+is\s+what{apo}s\s+{s['next']}(?:[.!?]|$)",
        rf"\b{s['forget']}\s+[^.!?\n]{{1,80}}[.!?]\s+{sp('focus')}\s+[^.!?\n]{{1,80}}",
        rf"\b(?:{f.pron_list}) {s['stopped']} {clause_gap} and {s['started']} {clause_gap}",
        rf"\b(?P<dr135_subject>[A-Za-z][\w’'-]*(?:\s+[A-Za-z][\w’'-]*){{0,2}}?)\s+that\s+[^.!?\n]{{1,80}}\s+{s['thrive']}[.!?]\s+(?P=dr135_subject)\s+that {s['dont']} {s['left_behind']}",
        rf"\bnot\s+{f.core_soft}\b.{{0,120}}?\bbut(?: {s['also']})?\b",
        rf"\b(?:{f.neg_core})\s+{f.core_soft}\b.{{0,120}}?\bbut(?: {s['also']})?\b",
        rf"\bnot\s+so\s+{s['much']}\b.{{0,120}}\bas\b",
        rf"\b{f.subject}\s+{f.neg}\s+{f.soft}\s+.{{0,120}}{sep}\s+{f.pron}\b",
        rf"\b{f.subject}\s+{f.neg}\s+.{{0,120}}{sep}\s+{f.pron}\b[^.!?\n]{{0,120}}\b{f.abstract}\b",
        rf"\b{f.neg}\s+(?:(?:{f.contrast_adverbs})\s+)?about\b.{{0,120}}[.!?]\s+{f.deictic}\s+(?:{f.sg_copulas}|{f.becomes_one})\s+about\b[^.!?\n]{{0,120}}\b{f.abstract}\b",
        rf"\b(?:{f.non_am_copulas}|{f.becomes_one})\s+{s['less']}\s+about\b.{{0,120}}\bthan\s+(?:about\s+)?",
        rf"\b(?:{f.non_am_copulas}|{f.becomes_one})\s+{s['more']}\s+about\b.{{0,120}}\bthan\s+(?:about\s+)?",
        rf"\b(?:{f.non_am_copulas}|{f.becomes_one})\s+(?:{s['less']}|{s['more']})\s+a\b.{{0,120}}\bthan\s+a\b",
        rf"\bno\s+[^.!?\n]{{1,50}}[.!?]\s+no\s+[^.!?\n]{{1,50}}[.!?]\s+{s['just']}\s+",
        rf"\bnot\s+[^.!?\n]{{1,50}}[.!?]\s+not\s+[^.!?\n]{{1,50}}[.!?]\s+{s['just']}\s+",
        rf"\b(?:{f.surface_open})\b.{{0,120}}\b(?:{f.reality_pivots})\b",
        rf"\b{f.deictic_negative}\b{f.negative_predicate}{sep}\s*(?:but\s+)?{f.deictic_positive}\b",
        rf"\b{f.deictic_negative}\b{f.negative_predicate}[.!?]\s*{f.deictic_positive}\b",
        rf"\b{f.noun_subject}\s+{f.negative_aux}\s+{np_end}(?P=np_subject)\s+{f.positive_verb}\b",
        rf"\b{f.noun_subject}\s+{f.negative_aux}\s+{f.noun_resume_predicate}{structural_sep}(?:{f.noun_resume_pronouns})(?:{apo}s|{apo}re|\s+{f.positive_verb})\b",
        rf"\bwe\s+{f.negative_aux}\s+{np_end}(?:we{apo}re|we\s+{f.positive_verb})\b",
        rf"(?:^|[.!?]\s+)([A-Za-z][\w'’-]*)\s+{f.negative_aux}\s+(?:{f.contrast_adverbs})\s+{np_end}{f.deictic}(?:{apo}s|\s+{f.positive_verb})\b",
        rf"\b({f.plural_deictics}){apo}re\s+not\s+{f.negative_predicate}{structural_sep_apos}(?:\1{apo}re|\1\s+{f.positive_verb})\b",
        rf"\b({f.deictic_raw}){apo}s\s+not\s+{f.negative_predicate}{structural_sep_apos}(?:\1{apo}s|\1\s+{f.positive_verb})\b",
        rf"\bthey\s+{f.negative_aux}\s+{np_end}(?:they{apo}re|they\s+{f.positive_verb})\b",
        rf"\byou\s+{f.negative_aux}\s+{np_end}(?:you{apo}re|you\s+{f.positive_verb})\b",
        *[
            rf"\b{p}\s+{f.negative_aux}\s+{np_end}(?:{p}{apo}s|{p}\s+{f.positive_verb})\b"
            for p in f.third_sing_pronouns
        ],
        rf"\b{f.deictic}\s+{f.negative_aux}\s+{f.negative_predicate}{bridge}{f.deictic}(?:{apo}s|\s+{f.positive_verb})\b",
        rf"{resumption_start}{f.resumptive_subject}{subject_parenthetical}\s+{f.reversal_negative_aux}\s+{f.negative_predicate}{resumptive_tail}",
        rf"\b(?:{f.subordinators})\s+{f.resumptive_subject}{subject_parenthetical}\s+{f.reversal_negative_aux}\s+\s*(?P<nv>[A-Za-z][\w’'-]*)[^,;:.!?\n]{{0,79}}{resumptive_tail}",
        rf"\bnot\s+(?!until\b)[^,;.!?\n]{{1,80}}\s+but\s+(?:{s['also']}\s+)?[^,;.!?\n]{{1,80}}",
        rf"\bnot\s+(?!until\b)[^,;:.!?\n]{{1,80}}\s*(?:[,;:]|{dash})\s*but\s+[^,;:.!?\n]{{1,100}}",
        r"(?:^|(?<=[;.!?]))\s*[^,;.!?\n]{1,100},\s*not\s+(?!until\b)[^,;.!?\n]{1,80}",
        rf"\b{sp('rather_than')}\b",
        r"\bto\s+[^;.!?\n]{1,80}\s+is\s+not\s+to\s+[^;.!?\n]{1,80}[;.!?]\s*to\s+[^;.!?\n]{1,80}\s+is\s+to\b",
        rf"\bno\s+[^,;.!?\n]{{1,50}}(?:\s*[,;]\s*no\s+[^,;.!?\n]{{1,50}})+\s*[,;]\s*{s['just']}\s+[^.!?\n]{{1,80}}",
        rf"\b(?:there\s+(?:{f.sg_copulas})\s+)?no\s+[^.!?\n]{{1,60}}(?:\s+and\s+|\s*,\s*)no\s+[^.!?\n]{{1,60}}{sep}\s*(?:{f.focus_adverbs})\s+[^.!?\n]{{1,80}}",
        rf"\bnot\s+[^,;.!?\n]{{1,50}},\s*not\s+[^,;.!?\n]{{1,50}},\s*(?:{f.focus_adverbs})\s+[^.!?\n]{{1,80}}",
        rf"\b{s['more']}\s+[^,;.!?\n]{{1,60}}\s+than\s+[^,;.!?\n]{{1,60}},\s*{s['less']}\s+[^,;.!?\n]{{1,60}}\s+than\s+[^,;.!?\n]{{1,60}}",
        rf"\b(?:{f.non_am_copulas})\s+(?:{f.not_never})\b[^.!?\n]{{1,100}},\s*but\s+(?!\b(?:{f.articles_def_first})\s+\w+\s+(?:{f.sg_then_pl_copulas})\b)[^.!?\n]{{1,100}}",
        rf"\b(?:{f.non_am_copulas}|{f.becomes_one})\s+[^,;.!?\n]{{1,80}},\s*not\s+(?!{s['only']}\b)[^,;.!?\n]{{1,80}}",
        r"\bto\s+[^,;.!?\n]{1,100},\s*not\s+to\s+[^,;.!?\n]{1,100}",
        r"\bnot\s+that\b[^.!?\n]{1,120},\s*but\s+that\b[^.!?\n]{1,120}",
    ]
    abstract_reframe_patterns = [
        rf"\b(?:{f.non_am_copulas}|{f.becomes})\b[^.!?\n]{{0,90}}\b{f.abstract}\b[^.!?\n]{{0,80}},?\s+(?:{f.reframe_contrast})\b",
        rf"\b(?:{f.articles})\s+(?:{f.reframe_nouns})\s+of\s+{f.abstract}\b[^.!?\n]{{0,80}},?\s+(?:{f.reframe_contrast})\b",
        rf"\b(?:{f.reframe_comp})\b[^.!?\n]{{1,80}},?\s+(?:{f.subject}\s+)?(?:{f.sg_copulas}|{f.becomes})\b[^.!?\n]{{0,90}}\b{f.abstract}\b",
        rf"\b(?:{f.reframe_open}|the {s['real']} (?:{f.reframe_real}) is)\b[^.!?\n]{{0,120}}\b{f.abstract}\b",
    ]
    return hard_patterns, abstract_reframe_patterns


# B3's deny-then-affirm clause templates, lifted to module constants so the
# app build can extract them (its extraction manifest) and
# render them as the pattern's trigger phrases.
NEGATIVE_PARALLELISM_TEMPLATES, NEGATIVE_PARALLELISM_REFRAME_TEMPLATES = (
    _negative_parallelism_pattern_lists()
)


def negative_parallelism_spans(text):
    """Detector check_negative_parallelisms: each deny-then-affirm frame, overlaps merged."""
    candidates = []
    for pat in NEGATIVE_PARALLELISM_TEMPLATES + NEGATIVE_PARALLELISM_REFRAME_TEMPLATES:
        for m in re.finditer(pat, text, flags=re.IGNORECASE | re.DOTALL):
            candidates.append((m.start(), m.end()))
    return source_spans(text, _collapse_overlapping_matches(text, candidates))


# The opening-sentence "X refers to" lead, lifted to a module constant so the
# app build can extract it (its extraction manifest). The
# leading underscore keeps it out of the generated watch lists, which render
# only the COPULA_AVOIDANCE catalogue.
# The nouns after "The" that open a "refers to" definition lead; the pattern is built from them.
_COPULA_LEAD_NOUNS = word_lists.get_list(_word_lists, "definition_lead_nouns")
_definition_lead_verb = _alt_group(word_lists.get_alternatives(_word_lists, "definition_lead_verb"))
_COPULA_LEAD_RE = re.compile(
    r"^((?:The (?:" + "|".join(_COPULA_LEAD_NOUNS) + r")|"
    r"[A-Z][\w-]*(?:\s+[A-Z][\w-]*){0,4})\s+" + _definition_lead_verb + r"\b)"
)


# Patterns _person_reference_lead and the functions after it read, named so the app's build can read them from here.
_PERSON_REFERENCE_VERB_END = re.compile(r"\s+" + _definition_lead_verb + r"$")


def _person_reference_lead(lead):
    if lead.startswith("The "):
        return False
    subject = _PERSON_REFERENCE_VERB_END.sub("", lead)
    return subject.lower() in KNOWN_PERSON_NAMES or subject.split()[0].lower() in KNOWN_PERSON_NAMES


def copula_pattern_spans(text):
    """Detector copula_pattern_spans/patterns: each copula-avoidance expression and base-form
    "feature" after a modal, noun readings dropped, overlaps merged (lowered_list_spans)."""
    return lowered_list_spans(text, COPULA_AVOIDANCE + _COPULA_FEATURE_BASE)


def _copula_lead_reading(text):
    """The "X refers to" lead of the first sentence of the first prose paragraph, unless it names
    a person, and where it stands (within that sentence's stretch); None when there is none. Read once per
    test run."""
    def read():
        regions = prose_paragraph_regions(text)
        if not regions:
            return None
        paragraph, start, end = regions[0]
        first_sentences = split_sentences(paragraph)
        if not first_sentences:
            return None
        lead_match = _COPULA_LEAD_RE.match(first_sentences[0])
        if lead_match and not _person_reference_lead(lead_match.group(1)):
            lead = lead_match.group(1)
            sentence = _aligned_in(text, first_sentences[:1], start, end)[0]
            return lead, (_aligned_in(text, [lead], *sentence)[0] if sentence else None)
        return None
    return _once(("copula lead", text), read)


def copula_lead_spans(text):
    """Detector copula_lead_spans/lead: the opening "X refers to" lead, where it stands."""
    found = _copula_lead_reading(text)
    if found is None or found[1] is None:
        return []
    start, end = found[1]
    return [{"start": start, "end": end, "text": text[start:end]}]


def filler_phrase_spans(text):
    """Detector check_filler_phrases: each filler phrase, noun readings dropped, overlaps merged (lowered_list_spans)."""
    return lowered_list_spans(text, FILLER_PHRASES)


def _generic_conclusion_reading(text):
    """The stock closings that reach the last two sentences, in the lowered text."""
    return _once(("generic conclusions", text), lambda: _generic_conclusion_matches(text))


def _generic_conclusion_matches(text):
    # Only stock wording that reaches the last two sentences is a conclusion
    # (Mae, 2026-09-14), so a one-sentence sign-off cannot hide it.
    lowered = text.lower()
    # Sentences come from the source, as the app reads them; `lower()` can change a
    # character's length ("İ"), so the start is carried into the lowered text.
    sentence_starts = [0] + [
        separator_end
        for _, separator_end in _sentence_boundaries(text)
        if text[separator_end:].strip()
    ]
    final_start = len(text[:sentence_starts[-2]].lower()) if len(sentence_starts) >= 2 else 0
    # Markdown underscore emphasis is not part of a word, so a stock closing
    # inside `__…__` or `_…_` still meets its word boundary.
    matchable = lowered.replace("_", " ")
    candidates = [
        (match.start(), match.end())
        for pattern in GENERIC_CONCLUSIONS
        for match in re.finditer(pattern, matchable)
        if match.end() > final_start
    ]
    return _collapse_overlapping_matches(lowered, candidates)


def generic_conclusion_spans(text):
    """Detector generic_conclusion_spans: each stock closing that reaches the last two sentences."""
    return lowered_source_spans(text, _generic_conclusion_reading(text))


def false_concession_spans(text):
    """Detector check_false_concession: each false-concession hedge, noun readings dropped, overlaps merged (lowered_list_spans)."""
    return lowered_list_spans(text, FALSE_CONCESSION_PATTERNS)


def placeholder_spans(text):
    """Detector check_placeholder_residue: each unfilled template placeholder, noun readings dropped, overlaps merged (lowered_list_spans)."""
    return lowered_list_spans(text, PLACEHOLDER_PATTERNS)


def soft_phrase_spans(text):
    """Detector soft_phrase_spans: each soft scaffold phrase, noun readings dropped, overlaps
    merged (lowered_list_spans)."""
    return lowered_list_spans(text, SOFT_SCAFFOLD_PHRASES)


def _report_opener_reading(text):
    """Each prose paragraph's report-scaffold opener: `(span, opener as the paragraph has it)`."""
    def read():
        found = []
        cursor = 0
        for paragraph in prose_paragraphs(text):
            for pattern in REPORT_SCAFFOLD_OPENERS:
                match = re.match(pattern, paragraph, flags=re.IGNORECASE)
                if match:
                    span = located_span(text, match.group(0), cursor)
                    cursor = span["end"]
                    found.append((span, match.group(0)))
                    break
        return found
    return _once(("report openers", text), read)


def soft_report_openers(text):
    """Detector soft_report_openers: each prose paragraph that opens with a report scaffold."""
    return [span for span, _ in _report_opener_reading(text)]


def _orphaned_demonstrative_patterns():
    """A demonstrative followed directly by one of the vague verbs."""
    return [
        r"\b(?:" + "|".join(_demonstratives) + r")\s+(?:"
        + "|".join(re.escape(v) for v in ORPHANED_DEMONSTRATIVE_VERBS)
        + r")\b"
    ]


def _relative_that_refused(text_lower, match):
    """A "that" straight after a noun opens a relative clause ("the process that creates the
    index"): it is no demonstrative subject."""
    if not match.group(0).startswith("that"):
        return False
    sentence_start, sentence = _sentence_around(text_lower, match.start())
    tokens = _tag_sentence(sentence)
    at = match.start() - sentence_start
    index = next((k for k, (_, _, offset) in enumerate(tokens) if offset == at), None)
    return index is not None and index > 0 and tokens[index - 1][1] in ("NN", "NNS", "NNP", "NNPS")


def orphaned_demonstrative_spans(text):
    """Detector check_orphaned_demonstratives: each demonstrative directly before a vague verb,
    noun readings and relative "that" dropped, overlaps merged (lowered_list_spans)."""
    return lowered_list_spans(text, _orphaned_demonstrative_patterns(), _relative_that_refused)


TRIAD_STOPWORD = r"(?:" + "|".join(word_lists.get_list(_word_lists, "triad_stopwords")) + r")"
TRIAD_ITEM = rf"[A-Za-z][\w'-]*(?:\s+(?!{TRIAD_STOPWORD}\b)[A-Za-z][\w'-]*){{0,2}}"
TRIAD_THIRD_ITEM = rf"[A-Za-z][\w'-]*(?:\s+(?!{TRIAD_STOPWORD}\b)[A-Za-z][\w'-]*){{0,2}}?"
_triad_coordinators = "|".join(word_lists.get_list(_word_lists, "triad_coordinators"))
TRIAD_RE = re.compile(
    rf"\b({TRIAD_ITEM}),\s+({TRIAD_ITEM}),?\s+(?:{_triad_coordinators})\s+({TRIAD_THIRD_ITEM})\b"
    rf"(?=\s+{TRIAD_STOPWORD}\b|[.!?;:\n\"”]|$)",
    re.IGNORECASE,
)

def _build_extended_triads():
    wh = "|".join(word_lists.get_list(_word_lists, "extended_triad_wh_words"))
    modals = "|".join(word_lists.get_list(_word_lists, "modal_auxiliaries"))
    excluded = "|".join(word_lists.get_list(_word_lists, "extended_triad_excluded_linkers"))
    preps = "|".join(word_lists.get_list(_word_lists, "extended_triad_prepositions"))
    coord = "|".join(word_lists.get_list(_word_lists, "triad_coordinators"))
    sections = _rows_by_section(
        word_lists.get_rows(_word_lists, "extended_triad_patterns"),
        lambda row: row["pattern"],
    )
    patterns = [
        *sections.get("negated_triad", []),
        rf"\b(?:{wh})\b[^,;.!?\n]{{1,60}},\s+(?:{wh})\b[^,;.!?\n]{{1,60}},?\s+(?:{coord})\s+(?:{wh})\b[^,;.!?\n]{{1,60}}(?=[.!?;:\n—–]|$)",
        *sections.get("participial_and_relative", []),
        rf"\b(?:{modals})\s+[A-Za-z][\w'-]*(?:\s+[^,;.!?\n]{{0,50}})?,\s+(?!(?:{excluded})\b)[A-Za-z][\w'-]*(?:\s+[^,;.!?\n]{{0,50}})?,?\s+(?:{coord})\s+[A-Za-z][\w'-]*(?:\s+[^,;.!?\n]{{0,70}})?(?=[.!?;:\n—–]|$)",
        rf"\b({preps})\s+[^,;.!?\n]{{1,60}},\s+\1\s+[^,;.!?\n]{{1,60}},?\s+(?:{coord})\s+\1\s+[^,;.!?\n]{{1,80}}(?=[.!?;:\n—–]|$)",
    ]
    return tuple(re.compile(pattern, re.IGNORECASE) for pattern in patterns)


# Additional grammatical forms that the compact item matcher cannot express.
# These stay narrow so incidental parentheticals are not counted as triads.
TRIAD_EXTENDED_RES = _build_extended_triads()


def extract_triad_candidates(text):
    """Return verbatim three-part item, phrase, and clause coordinations."""
    spans = _triad_candidates(text)
    return [value for _, _, value in sorted(spans)]


def _triad_candidates(text):
    """Each three-part coordination as `(start, end, verbatim text)`, in order."""
    spans = []
    for match in TRIAD_RE.finditer(text):
        items = [item.split() for item in match.groups()]
        # The regex can enter the sentence up to two words before the first
        # list item. Balance that capture against the later items so evidence
        # starts at the coordination itself, not its lead-in.
        original_starts = [words[0].casefold() for words in items]
        parallel_to = len(set(original_starts)) == 1 and original_starts[0] == "to"
        if not parallel_to:
            first_limit = max(len(items[1]), len(items[2]))
            items[0] = items[0][-first_limit:]
        first_item = " ".join(items[0])
        # rfind returns -1 when the space-joined item is not a verbatim slice
        # of the capture (the item wrapped across a line); the span must then
        # start at the capture, not one character before it.
        first_offset = max(match.group(1).rfind(first_item), 0)
        start = match.start(1) + first_offset
        spans.append((start, match.end(), text[start:match.end()]))
    for pattern in TRIAD_EXTENDED_RES:
        for match in pattern.finditer(text):
            start, end = match.span()
            if any(not (end <= old_start or start >= old_end) for old_start, old_end, _ in spans):
                continue
            spans.append((start, end, match.group(0).strip()))
    return sorted(spans)


def threshold_value(check_id, key):
    """Read a named threshold from the authoritative threshold catalogue, CHECK_THRESHOLDS, its one owner: a
    check or key it does not hold is an error, never a typed fallback."""
    return CHECK_THRESHOLDS[check_id][key]


def _triad_reading(text):
    """The three-part coordinations, read once per test run."""
    return _once(("triads", text), lambda: _triad_candidates(text))


def triad_spans(text):
    """Detector triad_spans: each three-part item, phrase or clause coordination."""
    return source_spans(text, _triad_reading(text))


def decide_forced_triads(evidence, text):
    """Test no-forced-triads: `_rate_gate` on the triads, words counted in the whole text."""
    return _rate_gate("no-forced-triads", len(evidence["triad_spans"]), len(text.split()))["fired"]


# --- Reinhart/Biber rate checks (DR-159) ---
#
# Reinhart et al. (PNAS, Feb 2025) measured 66 Biber features over paired
# human/LLM text and found instruction-tuned models overuse a noun-heavy
# cluster. Three of those features are recoverable from surface form without a
# parser and reproduce on this project's corpora; thresholds come from the
# rate calibration of 2026-07-26. Phrasal coordination, the
# paper's fourth headline feature, is deliberately absent: it runs the other way
# here, so no check was built for it.

# --- B7 nominalisation, the landed detector (Mae, 2026-09-18) ------------
#
# "B7 flags an action, process, state or quality encoded as an abstract noun derived from a
# verb or adjective. It does not flag an occurrence where that form is functioning as a
# concrete entity, document, result or other lexicalised thing."
#
# What this is, in Mae's own words: a generated lexical candidate detector, with a broad
# WordNet sense prior and a small contextual correction layer. It is NOT an occurrence-level
# semantic detector. The prior is the lemma's dominant WordNet sense and is therefore stable
# for a given word; the only thing that can treat one word differently in two sentences is the
# contextual rescue or veto below, and those touched 6 of 500 adjudicated occurrences.
#
# Three layers, in order:
#   1. NOMINALISATION_WORDS proposes. It reads forms from nominalisation-candidates.json, which build_b7_nominalisations.py
#      generates from WordNet 3.0: a noun in one of fifteen suffix families with a shorter derived verb or
#      adjective sharing its opening, plus a listed supplement, minus a listed exclusion set, plus
#      the generated British spellings and the re- derivations, which resolve in three ordered
#      steps so that "replacement" derives from "replace" and never from "placement". Never
#      hand-typed.
#   2. NOMINALISATION_ABSTRACT reads abstract_forms from the same file. These forms' dominant senses sit in
#      the ten abstraction families (act, process, event, state, attribute, feeling, motive,
#      phenomenon, cognition, communication). Cognition and communication are mixed families,
#      each holding a process side and a contents side, and are in because each contains
#      legitimate process, state or quality nominalisations, not because they improved the score.
#      Every family's justification is in human-eyes/scripts/b7-nominalisations.json.
#   3. The frames below correct the prior per occurrence. An act-frame rescues a thing-prior word;
#      a thing-frame vetoes an abstraction-prior word. Where neither fires the prior stands: there
#      is no third verdict.
#
# Measured on 500 adjudicated occurrences against 264 true findings: 249 found, 120 false
# findings, 15 missed. Those 120 are a recorded limitation of a coarse sense prior, "statement"
# and "information" among them. Mae, 2026-09-18: do not add ad hoc lexical exclusions to chase
# measured precision; any future lexical exception needs an independently justified linguistic
# boundary and evidence.
#
# The frame word lists below are editorial, not generated: they are the four act-frames and three
# thing-frames measured in the detector review on 2026-09-18. A fourth thing-frame,
# plural-or-counted-indefinite, was measured and dropped at 47.6% correct against a 40.8% base rate.

_nominalisation_nominalisations = json.loads(Path(__file__).with_name("nominalisation-candidates.json").read_text(encoding="utf-8"))
NOMINALISATION_WORDS = frozenset(_nominalisation_nominalisations["forms"])
NOMINALISATION_ABSTRACT = frozenset(_nominalisation_nominalisations["abstract_forms"])
del _nominalisation_nominalisations


# Words, not tags: the measured contextual layer reads a six-word window each side and needs no
# part-of-speech pass. Any determiner, number or adjective-shaped word between the frame word and
# the noun is stepped over, but a frame word itself never is.
NOMINALISATION_WORD_RE = re.compile(r"[A-Za-z][A-Za-z'\-]*")
NOMINALISATION_WINDOW = 6
# Penn tag classes, once: the six verb tags, the finite ones with the modal, the noun tags and the adverb tags. B7, B8,
# B9, the relative-clause reader and the passive's by-gap take their views of them.
PENN_VERB_TAGS = ("VB", "VBD", "VBG", "VBN", "VBP", "VBZ")
PENN_FINITE_TAGS = ("VBZ", "VBD", "VBP", "MD")
# A determiner or a possessive determiner.
DETERMINER_TAGS = frozenset({"DT", "PRP$"})
# The verb endings before which a final consonant doubles ("setting", "stopped"), in the order they are tried.
DOUBLING_SUFFIXES = ("ing", "ed")
# The finite tags but the modal: a verb that carries its own tense.
TENSED_TAGS = frozenset(PENN_FINITE_TAGS) - {"MD"}
PENN_NOUN_TAGS = ("NN", "NNS", "NNP", "NNPS")
PENN_ADVERB_TAGS = ("RB", "RBR", "RBS")

# The frame lists are matched in lower case, so a lexical hit is not by itself verb evidence: the
# surname in "an invitation for Mr Lay to speak" hits "lay" in the thing predicates and vetoes a
# real finding, and a mid-sentence "Reads", "Left", "Cost", "Signed", "Print" or "Post" hits its
# own list the same way. A word supplies act-frame or thing-frame VERB evidence only when the
# Treebank tagger establishes that it is working as a verb there (Mae, 2026-09-18). Where the
# tagger cannot establish the function it supplies nothing: no lexical fallback, no reading of
# capitalisation, one rule. Measured before that rule landed, the fallback ran on 19 of 23,623
# frame words, was wrong 8 times in 17 when it accepted, and decided 0 of 7,093 findings, so
# removing it costs nothing and closes a branch that turned lexical membership into grammar.
# Nothing here touches the candidate layer, so a capitalised "Agreement" is still proposed, and
# nothing here touches the determiner, preposition or modifier lists.
NOMINALISATION_VERB_TAGS = frozenset(PENN_VERB_TAGS + ("MD",))
NOMINALISATION_DETERMINERS = ARTICLES_AND_POSSESSIVES | DEMONSTRATIVES | frozenset(
    word_lists.get_list(_word_lists, "nominalisation_quantity_determiners")
)
NOMINALISATION_ADJECTIVE_SHAPE = re.compile(
    r"^[a-z][a-z\-']*(?:" + "|".join(word_lists.get_list(_word_lists, "nominalisation_adjective_suffixes")) + r")$"
)
# act-frame 1: a light verb governing the noun phrase expresses the act ("we completed an assessment").
NOMINALISATION_LIGHT_VERBS = frozenset(word_lists.get_list(_word_lists, "nominalisation_light_verbs"))
NOMINALISATION_CARRY = frozenset(word_lists.get_list(_word_lists, "carry_verb_forms"))
# act-frame 2: a process predicate after it ("the assessment took three weeks").
NOMINALISATION_PROCESS_PREDICATES = frozenset(word_lists.get_list(_word_lists, "nominalisation_process_verbs"))
NOMINALISATION_BE = frozenset(word_lists.get_list(_word_lists, "nominalisation_state_verbs"))
NOMINALISATION_UNDER_WAY = frozenset(word_lists.get_list(_word_lists, "nominalisation_process_states"))
# act-frame 3: a preposition that takes an act ("during the inspection", "involved in the shipment").
NOMINALISATION_ACT_PREPOSITIONS = frozenset(word_lists.get_list(_word_lists, "nominalisation_action_prepositions"))
NOMINALISATION_ACT_PHRASES = frozenset(word_lists.get_list(_word_lists, "nominalisation_action_phrases"))
# act-frame 4: a modifier only an act takes ("careful assessment"), or a duration phrase after it.
NOMINALISATION_ACT_MODIFIERS = frozenset(word_lists.get_list(_word_lists, "nominalisation_action_modifiers"))
NOMINALISATION_DURATION_HEADS = frozenset(word_lists.get_list(_word_lists, "duration_prepositions"))
NOMINALISATION_TIME_WORDS = re.compile(
    r"^(?:" + "|".join(word_lists.get_alternatives(_word_lists, "duration_units")) + r")$",
)
# thing-frame 1: a predicate only a thing takes ("the assessment runs to forty pages").
NOMINALISATION_THING_PREDICATES = frozenset(word_lists.get_list(_word_lists, "nominalisation_thing_verbs"))
NOMINALISATION_THING_STATES = frozenset(word_lists.get_list(_word_lists, "nominalisation_thing_states"))
# thing-frame 2: a verb that takes documents governing it ("read the assessment").
NOMINALISATION_DOCUMENT_VERBS = frozenset(word_lists.get_list(_word_lists, "nominalisation_document_verbs"))
# thing-frame 3: a modifier only a thing takes, or a page count after it.
NOMINALISATION_THING_MODIFIERS = frozenset(word_lists.get_list(_word_lists, "nominalisation_thing_modifiers"))
NOMINALISATION_PAGE_COUNTS = re.compile(
    r"^(?:" + "|".join(word_lists.get_alternatives(_word_lists, "document_count_units")) + r")$",
)
# Every word whose frame evidence is verbal, and so has to be working as that verb here. The
# determiner, preposition, modifier, state and duration lists are not in it: they are not verbs.
NOMINALISATION_FRAME_VERBS = frozenset().union(
    NOMINALISATION_LIGHT_VERBS, NOMINALISATION_CARRY, NOMINALISATION_PROCESS_PREDICATES, NOMINALISATION_BE, NOMINALISATION_THING_PREDICATES, NOMINALISATION_DOCUMENT_VERBS)


def _nominalisation_head(left):
    """The index of the first word of the noun phrase, stepping back over determiners and adjectives."""
    index = len(left)
    while index > 0:
        word = left[index - 1]
        if (word in NOMINALISATION_LIGHT_VERBS or word in NOMINALISATION_ACT_PREPOSITIONS or word in NOMINALISATION_ACT_MODIFIERS
                or word in NOMINALISATION_DOCUMENT_VERBS or word in NOMINALISATION_THING_MODIFIERS):
            break
        if word in NOMINALISATION_DETERMINERS or word.isdigit() or NOMINALISATION_ADJECTIVE_SHAPE.match(word):
            index -= 1
        else:
            break
    return index


def _nominalisation_first_predicate(right, verbs, wanted, other):
    """Whether the first finite verb after the noun phrase is in `wanted` rather than `other`.

    `right` reads the non-verb lists, `verbs` the verb lists: a word that is not working as its
    verb here is blank in `verbs`, so it neither answers nor blocks the scan.
    """
    if not right:
        return False
    # An "of X" or "in X" complement may sit between the noun and its predicate.
    reach = len(right) if right[0] in _NOMINALISATION_COMPLEMENT_PREPOSITIONS else 1
    for step in range(min(reach, len(right))):
        if verbs[step] in wanted:
            return True
        if verbs[step] in other:
            return False
    return False


def _nominalisation_act_frame(left, right, verb_left, verb_right):
    """Whether this occurrence carries positive evidence of an act."""
    head = _nominalisation_head(left)
    if head > 0:
        before = left[head - 1]
        if verb_left[head - 1] in NOMINALISATION_LIGHT_VERBS or before in NOMINALISATION_ACT_PREPOSITIONS:
            return True
        if before == "out" and head >= 2 and verb_left[head - 2] in NOMINALISATION_CARRY:
            return True
        if head >= 2 and f"{left[head - 2]} {left[head - 1]}" in NOMINALISATION_ACT_PHRASES:
            return True
    if left[-1:] and left[-1] in NOMINALISATION_ACT_MODIFIERS:
        return True
    if len(left) >= 2 and left[-2] in NOMINALISATION_ACT_MODIFIERS:
        return True
    for step in range(len(right) - 1):
        if right[step] in NOMINALISATION_DURATION_HEADS and (
                NOMINALISATION_TIME_WORDS.match(right[step + 1])
                or (step + 2 < len(right) and NOMINALISATION_TIME_WORDS.match(right[step + 2]))):
            return True
    if _nominalisation_first_predicate(right, verb_right, NOMINALISATION_PROCESS_PREDICATES, NOMINALISATION_THING_PREDICATES):
        return True
    for step in range(min(2, len(right)) - 1):
        if verb_right[step] in NOMINALISATION_BE and right[step + 1] in NOMINALISATION_UNDER_WAY:
            return True
    return False


# The prepositions before a count of pages or a number ("to 300 pages", "of 12").
_NOMINALISATION_MEASURE_PREPOSITIONS = frozenset(word_lists.get_list(_word_lists, "nominalisation_measure_prepositions"))

def _nominalisation_thing_frame(left, right, verb_left, verb_right):
    """Whether this occurrence carries positive evidence of a thing, document or result."""
    head = _nominalisation_head(left)
    if head > 0 and verb_left[head - 1] in NOMINALISATION_DOCUMENT_VERBS:
        return True
    if left[-1:] and left[-1] in NOMINALISATION_THING_MODIFIERS:
        return True
    if len(left) >= 2 and left[-2] in NOMINALISATION_THING_MODIFIERS:
        return True
    for step in range(len(right) - 1):
        if right[step] in _NOMINALISATION_MEASURE_PREPOSITIONS or right[step].isdigit():
            if NOMINALISATION_PAGE_COUNTS.match(right[step + 1]) or (
                    step + 2 < len(right) and NOMINALISATION_PAGE_COUNTS.match(right[step + 2])):
                return True
    if _nominalisation_first_predicate(right, verb_right, NOMINALISATION_THING_PREDICATES, NOMINALISATION_PROCESS_PREDICATES):
        return True
    for step in range(min(2, len(right)) - 1):
        if verb_right[step] in NOMINALISATION_BE and right[step + 1] in NOMINALISATION_THING_STATES:
            return True
    return False


def _nominalisation_verb_evidence(source, start):
    """Whether the tagger establishes that the frame word at `start` is working as a verb."""
    return _tag_at(source, start) in NOMINALISATION_VERB_TAGS


# Two detector fixes accepted on 2026-09-27,
# each with safety rules, applied after the frames above, in both twins:
#   Fix 1a. A word the tagger reads as a verb, adjective or adverb is not flagged ("you'd need
#           doctors"), unless WordNet gives the spelling no verb, adjective or adverb reading at all,
#           so the tagger is simply wrong ("due to absence", "our collective passion").
#   Fix 1b. A word inside a two-or-more-word WordNet adverb ("in practice", "at first glance") is not
#           flagged, unless a verb directly before the phrase governs it ("have no doubt"). Adjective
#           phrases do not count: they name a state ("in agreement").
#   Fix 2.  A word directly followed by a word the tagger calls a noun is not flagged ("stress
#           levels"), unless anything but spaces sits between them (a dash, a line break) or WordNet
#           gives the next word no noun reading ("attention worldwide").
# WordNet facts come from nominalisation-wordnet.json (build_b7_wordnet.py); the inflection rules are WordNet's
# own morphy detachments, below.
# Irregular verb forms (verb-forms.json): each family's base, simple past and participles. The passive head reads
# the participles (IRREGULAR_PARTICIPLES). The WordNet pairs a family marks are left out of that-relative-wordnet.json and
# nominalisation-wordnet.json by their builders and added back here, so each pair is written once.
_VERB_FORMS = json.loads(Path(__file__).with_name("verb-forms.json").read_text(encoding="utf-8"))["families"]
_THAT_RELATIVE_WORDNET = json.loads(Path(__file__).with_name("that-relative-wordnet.json").read_text(encoding="utf-8"))


def _verb_exception_forms(residual: dict) -> dict:
    """WordNet's verb.exc pairs: the builder's residual and the pairs verb-forms.json marks, in form order."""
    merged = {form: set(bases) for form, bases in residual.items()}
    for family in _VERB_FORMS:
        for spelling in family["wordnet"]:
            merged.setdefault(spelling, set()).add(family["base"])
    return {form: sorted(bases) for form, bases in sorted(merged.items())}


_THAT_RELATIVE_VERB_EXCEPTIONS = _verb_exception_forms(_THAT_RELATIVE_WORDNET["verb_exception_forms"])
_NOMINALISATION_WORDNET = json.loads(Path(__file__).with_name("nominalisation-wordnet.json").read_text(encoding="utf-8"))
NOMINALISATION_WN_NOUNS = frozenset(_NOMINALISATION_WORDNET["nouns"])
NOMINALISATION_WN_NOUN_EXCEPTIONS = frozenset(_NOMINALISATION_WORDNET["noun_exception_forms"])
NOMINALISATION_WN_VERBS = frozenset(_NOMINALISATION_WORDNET["verbs"])
# The builder keeps only the forms B8's pairs do not give: those with a base in WordNet's verbs are added back.
NOMINALISATION_WN_VERB_EXCEPTIONS = frozenset(_NOMINALISATION_WORDNET["verb_exception_forms"]) | frozenset(
    form for form, bases in _THAT_RELATIVE_VERB_EXCEPTIONS.items() if NOMINALISATION_WN_VERBS.intersection(bases))
NOMINALISATION_WN_ADJECTIVES = frozenset(_NOMINALISATION_WORDNET["adjectives"])
NOMINALISATION_WN_ADJECTIVE_EXCEPTIONS = frozenset(_NOMINALISATION_WORDNET["adjective_exception_forms"])
NOMINALISATION_WN_ADVERBS = frozenset(_NOMINALISATION_WORDNET["adverbs"])
NOMINALISATION_ADVERB_PHRASES = frozenset(_NOMINALISATION_WORDNET["adverb_phrases"])
del _NOMINALISATION_WORDNET
NOMINALISATION_PHRASE_WORD_RE = re.compile(r"[A-Za-z][A-Za-z'-]*")
NOMINALISATION_FOLLOWING_WORD_RE = re.compile(r"[ \t]+([A-Za-z][A-Za-z'-]*)")
NOMINALISATION_NOUN_TAGS = frozenset(PENN_NOUN_TAGS)
# The tags each word of a conjunct before a coordinated noun may carry ("data and policy makers").
NOMINALISATION_CONJUNCT_TAGS = frozenset(("NN", "NNS", "NNP", "JJ"))
# The prepositions of a complement that may sit between a noun and its predicate ("of X", "in X").
_NOMINALISATION_COMPLEMENT_PREPOSITIONS = frozenset(word_lists.get_list(_word_lists, "nominalisation_complement_prepositions"))
NOMINALISATION_GOVERNING_VERB_TAGS = frozenset(PENN_VERB_TAGS)
_NOMINALISATION_VERB_DETACH = (("s", ""), ("ies", "y"), ("es", "e"), ("es", ""), ("ed", "e"), ("ed", ""),
                   ("ing", "e"), ("ing", ""))
_NOMINALISATION_ADJECTIVE_DETACH = code_labels.NOMINALISATION_ADJECTIVE_DETACH
_NOMINALISATION_NOUN_DETACH = tuple(
    (row["suffix"], row["ending"] or "")
    for row in word_lists.get_rows(_word_lists, "nominalisation_noun_detach_rules")
)
_NOMINALISATION_PHRASES_BY_WORD = {}
for _phrase in sorted(NOMINALISATION_ADVERB_PHRASES):
    _words = tuple(_phrase.split(" "))
    if any("'s" in _word for _word in _words):
        # As measured: the reference split a possessive off its word, so these never matched a line.
        continue
    for _word in dict.fromkeys(_words):
        _NOMINALISATION_PHRASES_BY_WORD.setdefault(_word, []).append(_words)


def _nominalisation_detaches(word, rules, lemmas):
    return any(word.endswith(suffix) and word[:len(word) - len(suffix)] + ending in lemmas
               for suffix, ending in rules)


def _nominalisation_can_be_verb(word):
    """Whether WordNet can read this lower-case spelling as any form of a verb."""
    if word in NOMINALISATION_WN_VERBS or word in NOMINALISATION_WN_VERB_EXCEPTIONS or _nominalisation_detaches(word, _NOMINALISATION_VERB_DETACH, NOMINALISATION_WN_VERBS):
        return True
    for suffix in DOUBLING_SUFFIXES:  # a doubled final consonant: "setting", "stopped"
        cut = len(suffix)
        if (word.endswith(suffix) and len(word) > cut + 2 and word[-cut - 1] == word[-cut - 2]
                and word[:-cut - 1] in NOMINALISATION_WN_VERBS):
            return True
    return False


def _nominalisation_can_be_adjective(word):
    return (word in NOMINALISATION_WN_ADJECTIVES or word in NOMINALISATION_WN_ADJECTIVE_EXCEPTIONS
            or _nominalisation_detaches(word, _NOMINALISATION_ADJECTIVE_DETACH, NOMINALISATION_WN_ADJECTIVES))


def _nominalisation_can_be_noun(word):
    return word in NOMINALISATION_WN_NOUNS or word in NOMINALISATION_WN_NOUN_EXCEPTIONS or _nominalisation_detaches(word, _NOMINALISATION_NOUN_DETACH, NOMINALISATION_WN_NOUNS)


def _nominalisation_only_noun(word):
    """Fix 1a's safety rule: WordNet gives this spelling no verb, adjective or adverb reading at all."""
    return not _nominalisation_can_be_verb(word) and not _nominalisation_can_be_adjective(word) and word not in NOMINALISATION_WN_ADVERBS


def _nominalisation_tag_window(source, start):
    """The tagged sentence around `start` (tokens, and the index of the token starting there)."""
    sentence_start, sentence = _sentence_around(source, start)
    tokens = _tag_sentence(sentence)
    at = start - sentence_start
    for index, (_, _, offset) in enumerate(tokens):
        if offset == at:
            return tokens, index
    return tokens, None


def _nominalisation_in_adverb_phrase(source, start, tokens, index):
    """Fix 1b: inside a WordNet adverb phrase on its own line, and no verb directly governs the phrase."""
    line_start = source.rfind("\n", 0, start) + 1
    line_end = source.find("\n", start)
    line = source[line_start:len(source) if line_end < 0 else line_end]
    found = list(NOMINALISATION_PHRASE_WORD_RE.finditer(line))
    words = [match.group(0).lower() for match in found]
    offsets = [match.start() for match in found]
    try:
        position = offsets.index(start - line_start)
    except ValueError:
        return False
    for phrase in _NOMINALISATION_PHRASES_BY_WORD.get(words[position], ()):
        size = len(phrase)
        for first in range(max(0, position - size + 1), position + 1):
            if tuple(words[first:first + size]) != phrase:
                continue
            if first == 0 or index is None:
                return True
            before = words[first - 1]
            # The word before the phrase, read from the tag window as the measured rule read it:
            # one or two tokens before the flagged word.
            for back in (1, 2):
                if index - back >= 0 and tokens[index - back][0].lower() == before:
                    return tokens[index - back][1] not in NOMINALISATION_GOVERNING_VERB_TAGS
            return True
    return False


def nominalisation_refusal(source, start, end, rules=code_labels.NOMINALISATION_REFUSAL_RULES):
    """Which of the 2026-09-27 fixes refuses the flag at source[start:end], or None.

    "tagger" is fix 1a, "phrase" fix 1b and "premodifier" fix 2, each with its safety rule. The app
    runs all three on AMBIGUOUS-routed words and "phrase" on ALWAYS-routed ones, whose own tag check
    already covers the other two; this twin runs all three on every flag it raises.
    """
    tokens, index = _nominalisation_tag_window(source, start)
    if "tagger" in rules and index is not None:
        tag = tokens[index][1]
        if tag and not tag.startswith("NN") and not _nominalisation_only_noun(source[start:end].lower()):
            return "tagger"
    if "phrase" in rules and _nominalisation_in_adverb_phrase(source, start, tokens, index):
        return "phrase"
    if "premodifier" in rules and index is not None and index + 1 < len(tokens):
        following, following_tag, _ = tokens[index + 1]
        if following_tag in NOMINALISATION_NOUN_TAGS and NOMINALISATION_PHRASE_WORD_RE.fullmatch(following):
            after = NOMINALISATION_FOLLOWING_WORD_RE.match(source, end)
            adjacent = after is not None and after.group(1).lower() == following.lower()
            if adjacent and _nominalisation_can_be_noun(following.lower()):
                return "premodifier"
    return None


# B7's definitional stops (the 2026-09-29 definition, PRODUCT.md): occurrences the definition itself
# excludes, stopped before any weighing, as the app stops them before Stage 3 (statistical.ts,
# nominalisationDefinitionStop). Each test is exact rather than a judgement of meaning:
#   "phrase"        the word sits inside a listed fixed phrase whose meaning is not the noun's
#                   ("in a dose-dependent manner", "in terms of"); the words are joined by spaces only,
#                   and * in a listed phrase stands for zero to three words.
#   "coordination"  the word premodifies a coordinated compound: a singular common noun, then "and" or
#                   "or", then two or three adjective or noun words ending in a noun and a plural noun
#                   ("intelligence and law enforcement agencies").
#   "title"         a capitalised word that does not start its sentence, next to another capitalised word
#                   across listed function words only ("Request for Personnel Action"), on a line that
#                   is running text: a line whose only lower-case words are those function words is a
#                   heading, and a heading's nouns are not names.
# The phrase list and the title words are nominalisation-definition-stops.json, dumped for the app.
_NOMINALISATION_STOPS = json.loads(Path(__file__).with_name("nominalisation-definition-stops.json").read_text(encoding="utf-8"))
NOMINALISATION_FIXED_PHRASES = frozenset(_NOMINALISATION_STOPS["phrases"])
NOMINALISATION_TITLE_FUNCTION_WORDS = frozenset(_NOMINALISATION_STOPS["title_function_words"])
# The coordinators, once: "and" and "or" join like items (B7's coordination stop, the passive's gap); B8 reads all six.
LIKE_ITEM_COORDINATORS = tuple(word_lists.get_list(_word_lists, "triad_coordinators"))
COORDINATORS = LIKE_ITEM_COORDINATORS + tuple(word_lists.get_list(_word_lists, "contrast_and_result_coordinators"))
NOMINALISATION_COORDINATORS = frozenset(LIKE_ITEM_COORDINATORS)
del _NOMINALISATION_STOPS
NOMINALISATION_STOP_SENTENCE_BREAK_RE = re.compile(r'[.!?:;\n"\u201c(\[]')
NOMINALISATION_STOP_WILDCARD_MAX = 3


def _nominalisation_phrase_expansions(phrase):
    """A listed phrase as word lists, each * replaced by zero to three wildcard words (None)."""
    out = [[]]
    for word in phrase.split(" "):
        if word == "*":
            out = [done + [None] * count for done in out for count in range(NOMINALISATION_STOP_WILDCARD_MAX + 1)]
        else:
            out = [done + [word] for done in out]
    return out


_NOMINALISATION_STOP_PHRASES_BY_WORD = {}
for _phrase in sorted(NOMINALISATION_FIXED_PHRASES):
    for _expansion in _nominalisation_phrase_expansions(_phrase):
        for _position, _word in enumerate(_expansion):
            if _word is not None:
                _NOMINALISATION_STOP_PHRASES_BY_WORD.setdefault(_word, []).append((_expansion, _position))


def _nominalisation_stop_words(source, start):
    """The sentence's words as (text, absolute start, absolute end), and the index of the word at `start`."""
    sentence_start, sentence = _sentence_around(source, start)
    words = [(m.group(0), sentence_start + m.start(), sentence_start + m.end())
             for m in NOMINALISATION_PHRASE_WORD_RE.finditer(sentence)]
    index = next((k for k, word in enumerate(words) if word[1] == start), None)
    return words, index


def _nominalisation_joined(source, words, first, last):
    """Whether words[first..last] are separated by spaces and tabs only."""
    return all(re.fullmatch(r"[ \t]+", source[words[k][2]:words[k + 1][1]]) for k in range(first, last))


def _nominalisation_in_fixed_phrase(source, words, index):
    for expansion, position in _NOMINALISATION_STOP_PHRASES_BY_WORD.get(words[index][0].lower(), ()):
        first = index - position
        last = first + len(expansion) - 1
        if first < 0 or last >= len(words):
            continue
        if all(want is None or words[first + k][0].lower() == want for k, want in enumerate(expansion)) \
                and _nominalisation_joined(source, words, first, last):
            return True
    return False


def _nominalisation_capitalised(word):
    return word[0].isupper()


def _nominalisation_starts_sentence(source, words, index):
    return index == 0 or NOMINALISATION_STOP_SENTENCE_BREAK_RE.search(source[words[index - 1][2]:words[index][1]]) is not None


def _nominalisation_heading_line(source, start):
    """Whether the line holding `start` has no lower-case word but the listed function words (a heading)."""
    line_start = source.rfind("\n", 0, start) + 1
    line_end = source.find("\n", start)
    line = source[line_start:len(source) if line_end < 0 else line_end]
    return not any(m.group(0)[0].islower() and m.group(0) not in NOMINALISATION_TITLE_FUNCTION_WORDS
                   for m in NOMINALISATION_PHRASE_WORD_RE.finditer(line))


def _nominalisation_in_title(source, words, index):
    if not _nominalisation_capitalised(words[index][0]) or _nominalisation_starts_sentence(source, words, index):
        return False
    if _nominalisation_heading_line(source, words[index][1]):
        return False
    for step in (-1, 1):
        k = index + step
        while 0 <= k < len(words):
            near, far = (k, index) if step < 0 else (index, k)
            if not _nominalisation_joined(source, words, near, far):
                break
            text = words[k][0]
            if _nominalisation_capitalised(text):
                if not _nominalisation_starts_sentence(source, words, k):
                    return True
                break
            if text not in NOMINALISATION_TITLE_FUNCTION_WORDS:
                break
            k += step
    return False


def _nominalisation_premodifies_coordination(source, start):
    sentence_start, sentence = _sentence_around(source, start)
    tokens = _tag_sentence(sentence)
    at = start - sentence_start
    index = next((k for k, (_, _, offset) in enumerate(tokens) if offset == at), None)
    if index is None or tokens[index][1] != "NN":
        return False
    if index + 1 >= len(tokens) or tokens[index + 1][0].lower() not in NOMINALISATION_COORDINATORS:
        return False
    for head in (index + 3, index + 4):
        if head >= len(tokens):
            break
        conjunct = tokens[index + 2:head + 1]
        if not all(tag in NOMINALISATION_CONJUNCT_TAGS for _, tag, _ in conjunct):
            break
        if tokens[head][1] != "NNS" or tokens[head - 1][1] not in ("NN", "NNP"):
            continue
        if head + 1 < len(tokens) and tokens[head + 1][1] in NOMINALISATION_NOUN_TAGS:
            continue
        span = tokens[index:head + 1]
        if any(offset is None for _, _, offset in span):
            return False
        gaps = (source[sentence_start + a[2] + len(a[0]):sentence_start + b[2]] for a, b in zip(span, span[1:]))
        if all(re.fullmatch(r"[ \t]+", gap) for gap in gaps):
            return True
    return False


def nominalisation_definition_stop(source, start, end, rules=code_labels.NOMINALISATION_DEFINITION_STOP_RULES):
    """Which definitional stop excludes the occurrence at source[start:end], or None."""
    words, index = _nominalisation_stop_words(source, start)
    if index is None:
        return None
    if "phrase" in rules and _nominalisation_in_fixed_phrase(source, words, index):
        return "phrase"
    if "coordination" in rules and _nominalisation_premodifies_coordination(source, start):
        return "coordination"
    if "title" in rules and _nominalisation_in_title(source, words, index):
        return "title"
    return None


def nominalisation_matches(source, extents=None):
    """Every occurrence B7 flags: candidate, then the lemma's prior, then the frame correction.
    `extents`, when given, receives each occurrence's (start, end) in `source`."""
    spans = list(NOMINALISATION_WORD_RE.finditer(source))
    tokens = [match.group(0) for match in spans]
    window = [token.lower() for token in tokens]
    # The same window as the frames' verb lists read it: a listed word that is not working as its
    # verb here is blank, so it is evidence for no frame. The tagger is asked only about a word
    # that is on a verb list, which keeps it off the hot path.
    verbs = [
        word if word not in NOMINALISATION_FRAME_VERBS or _nominalisation_verb_evidence(source, match.start()) else ""
        for word, match in zip(window, spans)
    ]
    found = []
    for index, word in enumerate(tokens):
        lowered = word.lower()
        if lowered not in NOMINALISATION_WORDS:
            continue
        low, high = max(0, index - NOMINALISATION_WINDOW), index + 1 + NOMINALISATION_WINDOW
        left, verb_left = window[low:index], verbs[low:index]
        right, verb_right = window[index + 1:high], verbs[index + 1:high]
        if lowered in NOMINALISATION_ABSTRACT:
            if (_nominalisation_thing_frame(left, right, verb_left, verb_right)
                    and not _nominalisation_act_frame(left, right, verb_left, verb_right)):
                continue
        elif not _nominalisation_act_frame(left, right, verb_left, verb_right):
            continue
        if nominalisation_refusal(source, spans[index].start(), spans[index].end()) is not None:
            continue
        if nominalisation_definition_stop(source, spans[index].start(), spans[index].end()) is not None:
            continue
        found.append(word)
        if extents is not None:
            extents.append(spans[index].span())
    return found


# DR-78: Cyrillic and Greek characters that are visually identical to Latin
# ones. A Latin word carrying one is a homoglyph substitution, which defeats
# search, screen readers, and copy-paste whatever put it there. Characters that
# merely belong to another script are not enough: scientific notation mixes
# Greek and Latin legitimately ("\u0394H1", "\u03b7j"), so only confusables count.
LATIN_LETTER_RE = re.compile(r"[A-Za-z]")
CONFUSABLE_LATIN_EQUIVALENTS = {"\u0410": "A", "\u0412": "B", "\u0415": "E", "\u041a": "K", "\u041c": "M", "\u041d": "H", "\u041e": "O", "\u0420": "P", "\u0421": "C", "\u0422": "T", "\u0423": "Y", "\u0425": "X",  # Cyrillic capitals; each confusable to the Latin letter it stands for
    "\u0430": "a", "\u0435": "e", "\u043e": "o", "\u0440": "p", "\u0441": "c", "\u0443": "y", "\u0445": "x", "\u0456": "i", "\u0458": "j", "\u0455": "s",  # Cyrillic small
    "\u0391": "A", "\u0392": "B", "\u0395": "E", "\u0396": "Z", "\u0397": "H", "\u0399": "I", "\u039a": "K", "\u039c": "M", "\u039d": "N", "\u039f": "O", "\u03a1": "P", "\u03a4": "T", "\u03a5": "Y", "\u03a7": "X",  # Greek capitals
    "\u03bf": "o", "\u03c1": "p", "\u03bd": "v",  # Greek small omicron, rho, nu
}
CONFUSABLE_LETTERS = "".join(CONFUSABLE_LATIN_EQUIVALENTS)
CONFUSABLE_RE = re.compile("[" + CONFUSABLE_LETTERS + "]")
WORD_UNICODE_RE = re.compile(r"\w+", re.UNICODE)

# DR-97: word tokens for the mean-word-length measure. Letters and internal
# apostrophes only, so Markdown punctuation and numerals do not distort the mean.
WORD_TOKEN_RE = re.compile(r"[A-Za-z]+(?:'[A-Za-z]+)*")

# DR-21: Latinate verbs used where a plain verb would do ("obtain" for "get",
# "commence" for "start"). Unlike the nominalisations above there is no suffix
# that marks them, so this is a curated list and grows only by hand. The stems
# are grouped by inflection so the pattern matches verb forms and not the nouns
# and adjectives built on the same stems ("information", "assistant",
# "department", "residents", "alternative").
_LATINATE_DROP_E = tuple(word_lists.get_list(_word_lists, "latinate_drop_e_stems"))
_LATINATE_PLAIN = tuple(word_lists.get_list(_word_lists, "latinate_regular_stems"))
_LATINATE_SIBILANT = tuple(word_lists.get_list(_word_lists, "latinate_sibilant_stems"))
_LATINATE_Y = tuple(word_lists.get_list(_word_lists, "latinate_y_stems"))
_LATINATE_DOUBLING = tuple(word_lists.get_list(_word_lists, "latinate_doubling_stems"))
LATINATE_VERB_RE = re.compile(
    r"\b(?:"
    + "|".join(stem + r"(?:e|es|ed|ing)" for stem in _LATINATE_DROP_E)
    + "|" + "|".join(stem + r"(?:s|ed|ing)?" for stem in _LATINATE_PLAIN)
    + "|" + "|".join(stem + r"(?:es|ed|ing)?" for stem in _LATINATE_SIBILANT)
    + "|" + "|".join(stem + r"(?:y|ies|ied|ying)" for stem in _LATINATE_Y)
    + "|" + "|".join(stem + r"(?:s|ted|ting)?" for stem in _LATINATE_DOUBLING)
    + r")\b",
    re.IGNORECASE,
)

# "That" relative clauses in SUBJECT position ("the dog that bit me"), where
# `that` is followed directly by the relative clause's verb. Object-position
# relatives ("the dog that I saw") are a separate Biber feature and run the
# opposite way in the corpora, so they are excluded by the negative lookahead.
# Verb forms that can head a relative clause. Irregular pasts are listed
# explicitly because the defining example is "the dog that bit me".
_REL_IRREGULAR = (
    "|".join(word_lists.get_list(_word_lists, "relative_irregular_verbs"))
)
# A preceding word from this set means a `that` complement clause ("I know that
# sounds odd") or a demonstrative ("though that helps"). Biber counts `that`
# verb and adjective complements as their own features. The list holds only
# forms that are almost never a head noun, so ambiguous noun/verb words such as
# "report" or "claim" still count as relative heads.
_REL_COMPLEMENT_HEAD = (
    "|".join(word_lists.get_list(_word_lists, "relative_complement_heads"))
)
# Adverbs the regex lets stand between the relativiser and the verb. R1 below
# reads the same list, so the two cannot drift apart.
_REL_ADVERB = r"\w+ly|" + "|".join(word_lists.get_list(_word_lists, "relative_intervening_adverbs"))
_rel_subject_markers = word_lists.get_list(_word_lists, "subject_relative_markers")
_rel_auxiliary_clitic = r"'(?:s|re|ve|ll|d)"
THAT_SUBJECT_RELATIVE_RE = re.compile(
    r"\b\w+(?:[`’”])?(?:\s+\([^()\n]*\))?\s+(?:" + "|".join(_rel_subject_markers) + ")"
    + r"(?:" + _rel_auxiliary_clitic + r"|\s+(?:(?:" + _REL_ADVERB + r")\s+)*\w+(?:'t)?)\b",
    re.IGNORECASE,
)

# The same complement-head forms as a word list, for the app build (MANIFEST
# in the app build's extraction manifest); the regex above and this list share one
# source string so they cannot drift apart.
REL_COMPLEMENT_HEADS = _REL_COMPLEMENT_HEAD.split("|")
REL_IRREGULAR_VERBS = _REL_IRREGULAR.split("|")

# Present participial clauses used adverbially, per Biber's example "Stuffing his
# mouth with cookies, Joe ran out the door". Gerunds are a separate feature and
# progressives are not participial clauses at all, so both are excluded.
_PARTICIPIAL_AUX = (
    r"(?:" + "|".join(word_lists.get_alternatives(_word_lists, "participial_progressive_auxiliaries")) + ")"
)
_PARTICIPIAL_PROGRESSIVE_RE = re.compile(
    # Only an uninterrupted three-verb series after be shares its auxiliary:
    # "were screaming, hollering, flashing lights". A single comma-led
    # clause after a progressive or aspectual host remains a B9 adjunct:
    # "was leaving, waving goodbye"; "started running, hoping to catch up".
    r"\b(?:" + "|".join(word_lists.get_list(_word_lists, "unnegated_be_forms"))
    + r")\s+(?:\w+ly\s+)?[a-z]+ing\b"
    r"(?:\s*,\s*[a-z]+ing\b){2,}"
    + r"|\b" + _PARTICIPIAL_AUX + r"\s+(?:\w+ly\s+)?[a-z]+ing\b",
    re.IGNORECASE,
)
_PARTICIPIAL_INITIAL_RE = re.compile(
    r"(?:^|(?<=[.!?]\s))\s*([A-Za-z]+ing)\b[^.!?\n]{3,90}?,",
    re.MULTILINE | re.IGNORECASE,
)
_PARTICIPIAL_MEDIAL_RE = re.compile(r"[,;]\s+([a-z]+ing)\b", re.IGNORECASE)
# The words that join a participial clause to its sentence; the pattern is built from them.
_PARTICIPIAL_SUBORDINATORS = tuple(word_lists.get_list(_word_lists, "participial_subordinators"))
_PARTICIPIAL_SUBORD_RE = re.compile(
    r"\b(?:" + "|".join(_PARTICIPIAL_SUBORDINATORS)
    + r")\s+(?:(?:[a-z]+ly|" + "|".join(word_lists.get_list(_word_lists, "participial_subordinator_adverbs"))
    + r")\s+)?([a-z]+ing)\b",
    re.IGNORECASE,
)
# -ing tokens that are ordinary nouns, adjectives, or prepositions. Listed
# explicitly so a miss is visible rather than silently folded into the rate.
PARTICIPIAL_STOPWORDS = word_lists.get_set(_word_lists, "participial_stopwords")

# Mae, 2026-10-24 (prepositional -ing words): an -ing word that works as a
# preposition is not a participial clause, but the Treebank convention tags
# such words VBG (Santorini 1990, 4.1), so the stopword test above never
# applies to them. No word is excluded everywhere: `_participial_prepositional_use`
# recognises the prepositional construction from the words and tags around
# the head, and a genuine verb use of the same word still counts ("owing to
# the storm" is excluded; "owing the landlord money" counts).
#
# Fixed complements: the -ing word and the word straight after it form one
# preposition or one conjunction ("according to", "owing to", "depending
# on"; "depending whether/how ...", the elliptical "it depends whether").
# An adverb between them marks the verb ("depending entirely on his hands").
PARTICIPIAL_CLAUSE_PREPOSITIONAL_COMPLEMENTS = word_lists.get_set(_word_lists, "participial_fixed_prepositions")
# "failing that" (if that does not happen), "following this" (after this):
# a pro-form as the whole complement. "failing that test" is the verb; the
# pro-form must end the phrase.
PARTICIPIAL_CLAUSE_PROFORM_COMPLEMENTS = word_lists.get_set(_word_lists, "participial_proform_complements")
# Tags that can open a noun-phrase complement of a preposition.
PARTICIPIAL_CLAUSE_NOUN_PHRASE_START_TAGS = {
    "DT", "PDT", "PRP$", "JJ", "JJR", "JJS", "NN", "NNS", "NNP", "NNPS",
    "CD", "VBG", "``", "$", "WDT", "WP", "WP$",
}
# An object pronoun straight after the -ing word is the object of a verb a
# person performs ("regarding him coldly", "barring them from office").
PARTICIPIAL_CLAUSE_OBJECT_PRONOUNS = word_lists.get_set(_word_lists, "participial_object_pronouns")
# A verb's second complement after an object pronoun: "including them in the
# plan", "excluding him from the list", "regarding the laws as unjust".
PARTICIPIAL_CLAUSE_VERB_SECOND_COMPLEMENTS = word_lists.get_set(_word_lists, "participial_second_complements")
# The subject personal pronouns, once; B9, B8 and the relative-clause reader take their views of it.
SUBJECT_PRONOUNS = frozenset(word_lists.get_list(_word_lists, "subject_pronouns"))
# Subjects that can perform the -ing action themselves; a host clause with one
# of these (or a proper name) may own the participle.
PARTICIPIAL_CLAUSE_AGENT_PRONOUNS = word_lists.get_set(_word_lists, "participial_agent_pronouns")
# Copular verbs: a host clause whose predicate is one of these says what its
# subject is, and so cannot be the doer of "considering" or "following"
# ("This is a blessing, considering ...").
PARTICIPIAL_CLAUSE_COPULAR_FORMS = word_lists.get_set(_word_lists, "participial_copular_forms")
# "barring" in its "unless there is" reading takes an indefinite or
# non-specific event: "barring any delay", "barring a miracle".
PARTICIPIAL_CLAUSE_CONDITIONAL_DETERMINERS = word_lists.get_set(_word_lists, "participial_conditional_determiners")
# Nominal endings that name an event or process, the object the "after"
# reading of "following" and the "unless" reading of "barring" take
# ("following the collapse"/"his resignation", "barring intervention").
PARTICIPIAL_CLAUSE_EVENTIVE_SUFFIXES = word_lists.get_set(_word_lists, "participial_eventive_suffixes")
# Endings shared by event nouns and by things or states ("settlement" and
# "parchment", "activity" and "city", "departure" and "literature"). For
# "following" they mark an event only with an argument: a possessor ("his
# departure") or an of/from/by phrase ("the implementation of the fee
# schedule"); for "barring" they decide alone ("barring tectonic activity").
PARTICIPIAL_CLAUSE_ARGUMENT_SUFFIXES = word_lists.get_set(_word_lists, "participial_argument_suffixes")
# Determiners of one specific thing, the object a doer acts on before
# "including"/"excluding" ("They widened the squad, including ...").
_singular_demonstratives = word_lists.get_set(_word_lists, "singular_demonstratives")
PARTICIPIAL_CLAUSE_SPECIFIC_DETERMINERS = set(ARTICLES_AND_POSSESSIVES) | _singular_demonstratives
# Host verbs that state what something has or contains: "The museum has many
# works, including two Monets" stays the list reading.
PARTICIPIAL_CLAUSE_CONTAINMENT_VERBS = word_lists.get_set(_word_lists, "participial_containment_verbs")
# Indefinite persons as object: "The rumours kept spreading, concerning
# everyone in the office" is the verb "concern" (worry).
PARTICIPIAL_CLAUSE_PERSON_OBJECTS = word_lists.get_set(_word_lists, "participial_person_objects")
# Event and period nouns without those endings, for the same two readings:
# "following his death", "following the war", "barring a miracle". The verb
# reading takes a path, guide or person instead ("following his gaze").
PARTICIPIAL_CLAUSE_EVENT_NOUNS = word_lists.get_set(_word_lists, "participial_event_nouns")


# Mae, 2026-10-24 (app and skill parity review): B9 reads contractions for what
# they stand for. A curly apostrophe inside a word is an apostrophe, so the
# Treebank tokenizer sees "She'd" as she + 'd rather than "She", "’", "d";
# 'd is had/would and 'll will (finite modals or auxiliaries), 'm, 're and
# 've are am, are and have; 's is is/has after a subject pronoun or before a
# verb form, and otherwise the possessive marker; an apostrophe on its own
# is punctuation, never a verb.
PARTICIPIAL_CLAUSE_S_CONTRACTION_SUBJECTS = word_lists.get_set(_word_lists, "apostrophe_s_subjects")
# The verb that takes a contracted "'s" for "us" ("let's"): not a subject, so B9 leaves it out; the construction
# rewrite reads it with the subjects as a word whose "'s" is not a possessive.
S_CONTRACTION_VERBS = tuple(word_lists.get_list(_word_lists, "apostrophe_s_verbs"))
# Words ending in "-thing" (the indefinite pronouns and "thing" itself): no
# verb stem precedes the "-ing", so they are never participles, whatever tag
# a capital earns them.
PARTICIPIAL_NON_VERB_ING_HEADS = word_lists.get_set(_word_lists, "participial_indefinite_heads")
# Mae, 2026-10-25 (gerund subjects): words that open a finite subordinate
# clause. A finite verb whose subject follows one of them belongs to that
# clause, not to the main clause the opener needs ("Walking home, if it
# rains, she waves"; "Hoping that the rain would stop, she waited").
PARTICIPIAL_CLAUSE_CLAUSE_OPENERS = word_lists.get_set(_word_lists, "participial_host_clause_openers")
# The recipient of a double-object -ing verb: in "Giving yourself a proper
# break doesn't require a long meal" the noun phrase after the pronoun is
# the verb's second object, not a separate subject.
PARTICIPIAL_CLAUSE_RECIPIENT_PRONOUNS = word_lists.get_set(_word_lists, "participial_recipient_pronouns")
_PARTICIPIAL_CLAUSE_CONTRACTION_TAGS = word_lists.get_map(_word_lists, "participial_contraction_tags")


# The tags after a plural noun that read it as a verb instead ("the Fed raises in ...").
_PARTICIPIAL_CLAUSE_AFTER_VERB_TAGS = frozenset({"IN", "DT", "TO", "PRP$"})

def _participial_clause_read_tagged(text):
    """Treebank (token, tag, offset) triples for `text`, contractions read.

    Besides the contraction readings above, a determiner and a singular
    proper noun followed by an -s word the tagger calls a plural noun, then a
    preposition or determiner, are subject and verb ("The Onion reports on
    ..."); without the determiner the proper noun may modify the plural
    ("Douglas-fir seedlings in British Columbia").
    """
    tokens = [list(token) for token in _tag_sentence(text)]
    for k, token in enumerate(tokens):
        word = token[0].lower()
        if word in _PARTICIPIAL_CLAUSE_CONTRACTION_TAGS:
            token[1] = _PARTICIPIAL_CLAUSE_CONTRACTION_TAGS[word]
        elif word == "'s":
            before = tokens[k - 1][0].lower() if k else ""
            after = tokens[k + 1][1] if k + 1 < len(tokens) else ""
            # A participle straight before a noun is an adjective: "Mary's
            # working notes" is the possessive.
            after_next = tokens[k + 2][1] if k + 2 < len(tokens) else ""
            verb_after = after.startswith("VB") and not (after in {"VBG", "VBN"} and after_next in {"NN", "NNS"})
            token[1] = "VBZ" if before in PARTICIPIAL_CLAUSE_S_CONTRACTION_SUBJECTS or verb_after else "POS"
        elif word in {"'", "`"}:
            token[1] = "''"
        elif (token[1] == "NNS" and word.endswith("s") and 1 < k < len(tokens) - 1
              and tokens[k - 1][1] == "NNP" and tokens[k - 2][1] == "DT"
              and tokens[k + 1][1] in _PARTICIPIAL_CLAUSE_AFTER_VERB_TAGS):
            token[1] = "VBZ"
    return tuple(tuple(token) for token in tokens)


def _participial_clause_tag_window(text, start):
    """`_nominalisation_tag_window` over the contraction-read tokens."""
    sentence_start, sentence = _sentence_around(text, start)
    tokens = _participial_clause_read_tagged(sentence)
    at = start - sentence_start
    for index, (_, _, offset) in enumerate(tokens):
        if offset == at:
            return tokens, index
    return tokens, None


# The tags of the words between an opening gerund or participle and the word that heads it ("Having quickly picked").
_PARTICIPIAL_CLAUSE_OPENER_MODIFIER_TAGS = frozenset({"RB", "JJ", "VBN"})
# A coordinator or a quotation mark: after one, an opener is itself a clause.
_PARTICIPIAL_CLAUSE_COORDINATOR_OR_QUOTE_TAGS = frozenset({"CC", "``", "''"})

_participial_clause_gerund_opener_auxiliaries = word_lists.get_set(_word_lists, "participle_opener_auxiliaries")


def _participial_clause_initial_gerund_subject(head, opener, rest_tokens):
    """Whether a sentence-initial -ing word is the subject of a finite verb.

    `opener` holds the word tokens after the head up to the first comma. The
    -ing word, with at most adverbs or an adjective or participle complement
    between, runs straight into a finite verb: "Kneading isn't just
    stirring"; "Budgeting may seem tedious"; "Getting drunk wasn't an
    option". After "having" or "being" a past form is the participle
    ("Having picked the winner").
    """
    k = 0
    while k < len(opener) and opener[k][1] in _PARTICIPIAL_CLAUSE_OPENER_MODIFIER_TAGS:
        k += 1
    if k >= len(opener):
        return False
    tag = opener[k][1]
    if tag == "VBD" and k == 0 and head.lower() in _participial_clause_gerund_opener_auxiliaries:
        return False
    # A past form ending the opener, with a main clause after the comma, is
    # the -ing word's own complement misread as a verb ("Turning left, he
    # stopped"); a present form there is the gerund's own verb ("Smoking
    # kills, I think"). When a coordinator or a quotation follows instead, the
    # opener is itself a clause ("Morning came, and ..."; "Rowling once
    # said, \"...").
    if tag == "VBD" and k == len(opener) - 1 and rest_tokens and rest_tokens[0][1] not in _PARTICIPIAL_CLAUSE_COORDINATOR_OR_QUOTE_TAGS:
        return False
    return tag in {"VBD", "VBP", "VBZ", "MD"}


_PARTICIPIAL_CLAUSE_SUBJECT_END_TAGS = {"NN", "NNS", "NNP", "NNPS", "PRP"}
_PARTICIPIAL_CLAUSE_SUBJECT_PRONOUNS = set(SUBJECT_PRONOUNS)
_PARTICIPIAL_CLAUSE_NOUN_PHRASE_TAGS = {"JJ", "JJR", "JJS", "NN", "NNS", "NNP", "NNPS", "CD", "VBG", "VBN", "POS"}
_PARTICIPIAL_CLAUSE_NOUN_PHRASE_OPENERS = {"DT", "PDT", "PRP$"}
_PARTICIPIAL_CLAUSE_ADVERB_TAGS = set(PENN_ADVERB_TAGS)
_PARTICIPIAL_CLAUSE_ADJECTIVE_TAGS = {"JJ", "JJR", "JJS"}
# A wh-word: it opens a question or a subordinate clause.
WH_WORD_TAGS = {"WRB", "WDT", "WP"}
# A first word that leaves the phrase bare: no determiner before it.
_PARTICIPIAL_CLAUSE_BARE_FIRST_TAGS = {"NN", "NNS", "JJ", "JJR", "JJS", "VBG", "CD"}
# A first word that can open a pending subject phrase.
_PARTICIPIAL_CLAUSE_PENDING_FIRST_TAGS = _PARTICIPIAL_CLAUSE_NOUN_PHRASE_OPENERS | {"NN", "NNS", "NNP", "NNPS", "PRP", "JJ", "JJR", "JJS", "CD"}
# A word that makes the phrase determined rather than bare.
_PARTICIPIAL_CLAUSE_DETERMINED_PHRASE_TAGS = _PARTICIPIAL_CLAUSE_NOUN_PHRASE_OPENERS | {"POS", "NNP", "NNPS", "PRP"}
# A word before the participle that makes the opener a host clause.
_PARTICIPIAL_CLAUSE_HOST_BEFORE_TAGS = _PARTICIPIAL_CLAUSE_SUBJECT_END_TAGS | {"CD", "VB", "VBD", "VBZ", "VBP", "MD"}


def _participial_clause_subject_phrase(subject):
    """The noun phrase ending `subject` (a token list), with any noun phrases
    coordinated to it: (start index, coordinator or None). A pronoun stands
    alone; a determiner or possessive begins a phrase ("the party"; "cars and
    buses"). "that" before a name is the complementizer, not a determiner
    ("that Denduron is in danger")."""
    start = len(subject) - 1
    coordinator = None
    while True:
        if subject[start][1] != "PRP":
            # A year before a name is a date, not part of the name ("in
            # 2015 Mussell Savage became").
            while start > 0 and subject[start][1] not in _PARTICIPIAL_CLAUSE_NOUN_PHRASE_OPENERS:
                previous = subject[start - 1][1]
                # An adverb modifies the adjective after it ("TAP's
                # incrementally slow pace").
                if previous in _PARTICIPIAL_CLAUSE_ADVERB_TAGS and subject[start][1] in _PARTICIPIAL_CLAUSE_ADJECTIVE_TAGS:
                    start -= 1
                    continue
                if previous not in _PARTICIPIAL_CLAUSE_NOUN_PHRASE_TAGS or (previous == "CD" and subject[start][1] in {"NNP", "NNPS"}):
                    break
                # A name straight after a complete common noun phrase (one
                # with a determiner or an adjective) begins its own phrase,
                # the subject of a clause with no comma before it ("Looking
                # at those greedy eyes Cair was glad"; "the information
                # Harkness had managed to secure"). A bare noun before a name
                # is often a verb the tagger misread ("Polling shows Moore").
                if previous in {"NN", "NNS"} and subject[start][1] in {"NNP", "NNPS"}:
                    j = start - 1
                    while j >= 0 and subject[j][1] in _PARTICIPIAL_CLAUSE_NOUN_PHRASE_TAGS | _PARTICIPIAL_CLAUSE_NOUN_PHRASE_OPENERS:
                        if subject[j][1] in _PARTICIPIAL_CLAUSE_NOUN_PHRASE_OPENERS | _PARTICIPIAL_CLAUSE_ADJECTIVE_TAGS:
                            break
                        j -= 1
                    if j >= 0 and subject[j][1] in _PARTICIPIAL_CLAUSE_NOUN_PHRASE_OPENERS | _PARTICIPIAL_CLAUSE_ADJECTIVE_TAGS:
                        break
                start -= 1
            if (start > 0 and subject[start - 1][1] in _PARTICIPIAL_CLAUSE_NOUN_PHRASE_OPENERS
                    and not (subject[start - 1][0].lower() == "that" and subject[start][1] in {"NNP", "NNPS"})):
                start -= 1
        if start > 1 and subject[start - 1][1] == "CC" and subject[start - 2][1] in _PARTICIPIAL_CLAUSE_SUBJECT_END_TAGS | {"CD"}:
            coordinator = subject[start - 1][0].lower()
            start -= 2
            continue
        return start, coordinator


# The tags a quantifier heading its of-phrase carries ("several of the crew followed").
_PARTICIPIAL_CLAUSE_QUANTIFIER_TAGS = frozenset({"JJ", "DT", "PDT", "CD"})

# A preposition or "to": the tags that open a prepositional phrase.
_PARTICIPIAL_CLAUSE_PREPOSITION_TAGS = frozenset({"IN", "TO"})

_participial_clause_ambiguous_subject_pronouns = word_lists.get_set(_word_lists, "participial_ambiguous_pronouns")


def _participial_clause_subject_chain(subject):
    """The subject phrase before the verb, read back through the prepositional
    phrases that postmodify it ("the economic cost of the crisis has"): the
    list of (start, end, coordinator) for each noun phrase in the chain, outermost
    last, and how the chain ends: "start" when it reaches the beginning of
    the segment, "preposition" when a preposition at the beginning does
    ("Riding in that cockpit was"), "other" when it stops at a word that is
    neither a noun phrase nor a preposition ("Being reminded of mine is"),
    with that word's index."""
    chain = []
    end = len(subject)
    while True:
        start, coordinator = _participial_clause_subject_phrase(subject[:end])
        chain.append((start, end, coordinator))
        before = start - 1
        while before >= 0 and subject[before][1] in _PARTICIPIAL_CLAUSE_ADVERB_TAGS:
            before -= 1
        if before < 0:
            return chain, "start", before
        word, tag = subject[before]
        # A subject pronoun cannot be a preposition's object, so the word
        # before it is a conjunction ("for he stiled himself a prophet").
        subject_pronoun = subject[start][1] == "PRP" and subject[start][0].lower() in _PARTICIPIAL_CLAUSE_SUBJECT_PRONOUNS - _participial_clause_ambiguous_subject_pronouns
        if tag not in _PARTICIPIAL_CLAUSE_PREPOSITION_TAGS or word.lower() in PARTICIPIAL_CLAUSE_CLAUSE_OPENERS or subject_pronoun:
            return chain, "other", before
        inner = before - 1
        while inner >= 0 and subject[inner][1] in _PARTICIPIAL_CLAUSE_ADVERB_TAGS:
            inner -= 1
        if inner < 0:
            return chain, "preposition", before
        # A quantifier heads its of-phrase ("several of the crew followed").
        if word.lower() == "of" and subject[inner][1] in _PARTICIPIAL_CLAUSE_QUANTIFIER_TAGS:
            end = inner + 1
            continue
        if subject[inner][1] not in _PARTICIPIAL_CLAUSE_SUBJECT_END_TAGS | {"CD"}:
            # A reduced relative postmodifies the noun phrase before it ("the
            # sequence required for activity was confirmed"); the chain
            # goes on from that phrase. Any other word ends it.
            noun = inner - 1
            while noun >= 0 and subject[noun][1] == "RB":
                noun -= 1
            if subject[inner][1] == "VBN" and noun >= 0 and subject[noun][1] in _PARTICIPIAL_CLAUSE_SUBJECT_END_TAGS | {"CD"}:
                end = inner
                continue
            return chain, "other", before
        end = inner + 1


# Besides a noun phrase's own tags, the tags a pending bare segment may hold.
_PARTICIPIAL_CLAUSE_PENDING_SEGMENT_TAGS = frozenset({"RB", "PRP", "IN", "TO", "CC"})
# The quantifiers that close a list before its verb and mark a plural subject ("tail rocker, and bottom concave all").
_PARTICIPIAL_CLAUSE_CLOSING_QUANTIFIERS = frozenset(word_lists.get_list(_word_lists, "participial_closing_quantifiers"))

_participial_clause_elapsed_time_adverbs = word_lists.get_set(_word_lists, "elapsed_time_adverbs")


def _participial_clause_opener_host(tokens, opener, opener_last, after_self=False):
    """How the finite verbs in `tokens` relate to a sentence-initial -ing phrase.

    Mae, 2026-10-25: a genuine opener has a separate subject noun phrase
    between the -ing phrase and the finite verb ("Turning the corner, cars
    and buses blocked the road"); a gerund subject runs into its finite verb,
    possibly through a comma-separated list inside the phrase, with no
    separate subject ("Eating fruit, vegetables, and nuts improves health").

    `tokens` are the (word, tag) pairs of the opener after its head (`opener`
    True) or of the sentence after the opener's comma (False), commas kept;
    `opener_last` is the opener's last word; `after_self` says the opener ran
    into a finite verb of its own. Returns "host" when a finite verb has a
    separate subject, "gerund" when the -ing phrase is the subject of a
    finite verb, "self" (opener only) when the opener's own object is the
    subject of a finite verb inside it, and None when nothing is visible.
    Comma-delimited segments are read in turn; the first decisive one
    answers:
    - a bare verb opening a later segment has the -ing phrase as its subject
      ("..., I think, is really important"; "Helping someone flee, even if
      they're being abused, can be illegal"), unless a noun phrase waits for
      its verb ("Duffy, who has signed a deal, said") or an earlier clause
      was left unread; after a coordinator it is a coordinated predicate
      ("cars honked, and blocked"); opening the first segment it is an
      imperative or an inversion, read by the caller;
    - a list item after a coordinator (no determiner, pronoun or name)
      running into a verb continues the opener's list (", and nuts
      improves"; ", or cycling increases"); so does a coordinated subject
      that does not agree with its verb ("vegetables and nuts improves"), or
      a series of bare -ing words after an -ing word;
    - a subject phrase whose prepositional chain begins the segment is a
      preposition's object ("Riding in that cockpit was"; ", or in the sea
      is"); one that postmodifies a noun phrase is read as that phrase ("the
      economic cost of the crisis has");
    - a subject phrase after a clause opener belongs to that clause ("even if
      they're being abused"); it is kept as weak evidence of a finite host
      when nothing else decides ("Realizing that he could ..., Mr. Singh
      dedicated himself");
    - in the opener, a subject phrase straight after the head is the head's
      object: a plural noun with a singular verb makes the -ing phrase the
      subject ("Weaving connections has"), a subject pronoun is a separate
      subject ("Sitting here I imagine"), and otherwise the reading is "self",
      since "Watching Death Bed is like ..." and "Knowing the risk was high,
      she went" share the shape and the main clause settles it; a noun phrase
      after a recipient pronoun is the -ing verb's second object ("Giving
      yourself a proper break doesn't"); a past form closing the opener is a
      participle complement ("Sitting with his eyes closed,");
    - otherwise the subject phrase is separate: it follows another noun
      phrase, a verb or an adverb ("Nearing the cabin the party moved").
    """
    segments = [[]]
    for token in tokens:
        if token[0] == ",":
            segments.append([])
        else:
            segments[-1].append(token)
    pending_determined = False
    pending_bare = False
    blocked = False
    weak = False
    for index, segment in enumerate(segments):
        k = 0
        while k < len(segment) and segment[k][1] == "RB":
            k += 1
        continuation = k < len(segment) and segment[k][1] == "CC"
        if continuation:
            k += 1
            while k < len(segment) and segment[k][1] == "RB":
                k += 1
        segment = segment[k:]
        if not segment:
            continue
        first_word, first_tag = segment[0]
        subordinate = first_word.lower() in PARTICIPIAL_CLAUSE_CLAUSE_OPENERS or first_tag in WH_WORD_TAGS
        bare_first = first_tag in _PARTICIPIAL_CLAUSE_BARE_FIRST_TAGS
        finite = [k for k, (_, tag) in enumerate(segment) if tag in _PARTICIPIAL_CLAUSE_FINITE_TAGS]
        # A past form closing the opener is a participle complement, not a
        # finite verb ("Sitting with his eyes closed,"; "Having the car
        # fixed,"); one straight after the head is the adjacency rule's
        # ("Turning left,"). After a noun phrase that follows another noun
        # phrase it is a finite verb with a separate subject ("Changing his
        # course the table moved,").
        if opener and finite and finite[-1] == len(segment) - 1 and segment[-1][1] == "VBD" and finite[-1] > 0:
            phrase_start, _ = _participial_clause_subject_phrase(segment[:-1])
            if not (phrase_start > 0 and segment[phrase_start - 1][1] in _PARTICIPIAL_CLAUSE_SUBJECT_END_TAGS | {"CD"}):
                finite = finite[:-1]
        if not finite:
            if not opener and not subordinate:
                if continuation and bare_first:
                    pending_bare = False
                elif (not continuation and first_tag in _PARTICIPIAL_CLAUSE_PENDING_FIRST_TAGS
                        and all(tag in _PARTICIPIAL_CLAUSE_NOUN_PHRASE_TAGS | _PARTICIPIAL_CLAUSE_NOUN_PHRASE_OPENERS | _PARTICIPIAL_CLAUSE_PENDING_SEGMENT_TAGS for _, tag in segment)
                        and segment[-1][1] in _PARTICIPIAL_CLAUSE_SUBJECT_END_TAGS):
                    # A noun phrase waiting for its verb ("Duffy, who has
                    # signed a deal, said"; "bars like La Floridita, where
                    # ..., are"); one with a determiner, name, pronoun or
                    # postmodifier is a subject, while bare items are the
                    # opener's list ("Floating cities, space travel, and even
                    # flying cars, have").
                    pending_determined = pending_determined or not bare_first or any(tag in _PARTICIPIAL_CLAUSE_PREPOSITION_TAGS for _, tag in segment)
                    pending_bare = pending_bare or not pending_determined
            continue
        # A comment clause between commas ("..., I think, is really
        # important"): a pronoun and a present verb, then a verb-led segment.
        if (not opener and len(segment) <= 3 and segment[0][1] == "PRP" and segment[1][1] == "VBP"
                and all(tag == "RB" for _, tag in segment[2:]) and index + 1 < len(segments)):
            following = [tag for _, tag in segments[index + 1] if tag != "RB"]
            if following and following[0] in _PARTICIPIAL_CLAUSE_FINITE_TAGS:
                continue
        if (not opener and continuation and bare_first
                and not any(word.lower() in PARTICIPIAL_CLAUSE_CLAUSE_OPENERS or tag in WH_WORD_TAGS for word, tag in segment[:finite[0]])):
            # A list item running into the verb. A coordinated participle
            # with a clause of its own is read below ("Weighing the matter,
            # and seeing that whichever candidate was chosen, I ...").
            return "host" if pending_determined else "gerund"
        for verb in finite:
            verb_tag = segment[verb][1]
            subject = segment[:verb]
            adverbial = False
            while subject and subject[-1][1] in _PARTICIPIAL_CLAUSE_ADVERB_TAGS:
                # "a decade ago": a time adverbial, not the subject.
                adverbial = adverbial or subject[-1][0].lower() in _participial_clause_elapsed_time_adverbs
                subject = subject[:-1]
            if not subject:
                if opener:
                    return None
                if continuation or index == 0:
                    continue
                # A present plural form after a bare noun phrase is an
                # imperative whose opener held a comma ("Using a mixer with
                # clean, dry beaters, whip the mixture").
                if pending_determined or blocked or (verb_tag == "VBP" and pending_bare):
                    return "host"
                return "gerund"
            last_word, last_tag = subject[-1]
            if adverbial or (last_tag not in _PARTICIPIAL_CLAUSE_SUBJECT_END_TAGS | {"CD", "DT"} and last_word.lower() not in _PARTICIPIAL_CLAUSE_SUBJECT_PRONOUNS):
                continue
            # An object pronoun is not a subject; after a preposition it ends
            # a postmodifier that the chain below reads ("Mocking people with
            # them is shallow").
            if last_word.lower() in PLAIN_RELATIVES or (
                    last_word.lower() in PARTICIPIAL_CLAUSE_OBJECT_PRONOUNS and not (len(subject) > 1 and subject[-2][1] in _PARTICIPIAL_CLAUSE_PREPOSITION_TAGS)):
                continue
            if subordinate and verb == finite[0]:
                weak = True
                continue
            # A quantifier closing a list before its verb marks a plural
            # subject ("the tail width, tail rocker, and bottom concave all
            # influence").
            if not opener and last_word.lower() in _PARTICIPIAL_CLAUSE_CLOSING_QUANTIFIERS:
                return "host"
            if last_tag == "DT":
                continue
            chain, boundary_kind, before = _participial_clause_subject_chain(subject)
            if boundary_kind == "preposition":
                return "gerund"
            if boundary_kind == "start":
                outer_start, outer_end, coordinator = chain[-1]
                phrase = subject[outer_start:outer_end]
                if opener:
                    if last_tag == "PRP" and last_word.lower() in _PARTICIPIAL_CLAUSE_SUBJECT_PRONOUNS - _participial_clause_ambiguous_subject_pronouns:
                        return "host"
                    if verb_tag == "VBZ" and any(subject[end - 1][1] in {"NNS", "NNPS"} for _, end, _ in chain):
                        return "gerund"
                    return "self"
                bare = not any(tag in _PARTICIPIAL_CLAUSE_DETERMINED_PHRASE_TAGS for _, tag in phrase)
                if continuation and (bare or after_self):
                    return "gerund"
                if coordinator is not None and verb_tag == "VBZ" and (coordinator == "and" or last_tag == "NNS"):
                    return "gerund"
                if (coordinator is not None and opener_last.lower().endswith("ing")
                        and all(word.lower().endswith("ing") or tag == "CC" for word, tag in phrase)):
                    return "gerund"
                return "host"
            word, tag = subject[before]
            if word.lower() in PARTICIPIAL_CLAUSE_CLAUSE_OPENERS or tag in WH_WORD_TAGS:
                weak = True
                continue
            if opener and word.lower() in PARTICIPIAL_CLAUSE_RECIPIENT_PRONOUNS and last_tag != "PRP":
                return "gerund"
            # A separate subject follows another noun phrase or a verb, or (in
            # the main clause) a reduced relative's participle ("the sequence
            # required for activity was confirmed"); after a preposition,
            # particle or adjective the structure is not read, and the search
            # goes on.
            if tag in _PARTICIPIAL_CLAUSE_HOST_BEFORE_TAGS or (not opener and tag == "VBN"):
                return "host"
        if not opener and not subordinate:
            blocked = True
    return "weak" if weak else None


# Patterns _participial_initial_is_clause and the functions after it read, named so the app's build can read them from here.
_PARTICIPIAL_CLAUSE_CLOSED_LINE = re.compile(r"[.!?][\"')\]]?$")
_PARTICIPIAL_CLAUSE_COMING_FROM_PERSON_NOUN = _alt_group(word_lists.get_list(_word_lists, "participial_source_person_nouns"))
_PARTICIPIAL_CLAUSE_COMING_FROM_PERSON = re.compile(
    r"\bfrom\s+(?:" + "|".join(word_lists.get_list(_word_lists, "viewpoint_articles")) + rf")\s+{_PARTICIPIAL_CLAUSE_COMING_FROM_PERSON_NOUN}\s+who\b",
    re.I,
)
_PARTICIPIAL_CLAUSE_FINITE_AFTER = re.compile(
    r"^\s*(?:" + "|".join(word_lists.get_list(_word_lists, "participial_finite_after_comma")) + r")\b",
    re.I,
)
_PARTICIPIAL_CLAUSE_OBJECT_PRONOUN_AFTER = re.compile(
    r"^\s*(?:" + "|".join(word_lists.get_list(_word_lists, "participial_object_pronouns")) + r")\b",
    re.I,
)
_PARTICIPIAL_CLAUSE_BARE_PRONOUN = re.compile(
    r"\s*(?:" + "|".join(word_lists.get_list(_word_lists, "participial_agent_pronouns")) + r")\s*",
    re.I,
)


# The finite tags but the simple past: a verb whose series a later segment continues.
_PARTICIPIAL_CLAUSE_PRESENT_FINITE_TAGS = frozenset({"VBZ", "VBP", "MD"})

_participial_clause_ing_lookalike_verbs = word_lists.get_list(_word_lists, "participial_ing_lookalike_verbs")
_participial_clause_coming_viewpoint_heads = word_lists.get_set(_word_lists, "coming_viewpoint_heads")
_participial_clause_politeness_markers = word_lists.get_set(_word_lists, "imperative_politeness_markers")
_participial_clause_imperative_verbs = word_lists.get_set(_word_lists, "participial_imperative_verbs")
_participial_clause_imperative_let_verbs = word_lists.get_set(_word_lists, "participial_imperative_lead_verbs")


def _participial_initial_is_clause(text, match, sentence, sentence_start):
    """Keep an opener only when its participant and a main predicate are visible."""
    head = match[1]
    if head.lower() in _participial_clause_ing_lookalike_verbs:
        return False
    if _tag_at(text, match.start(1)) in {"NN", "NNS", "JJ"}:
        return False
    # The historical initial scan includes the text through the first comma.
    # Its main subject may occur before that comma ("Nearing the cabin the
    # party moved more slowly, ..."), or after an embedded comma in the opener.
    prefix = text[match.start(1):match.end()]
    rest = text[match.end():sentence_start + len(sentence)]
    before = text[:match.start(1)]
    if before.endswith("\n") and before[:-1].split("\n")[-1].strip() and not _PARTICIPIAL_CLAUSE_CLOSED_LINE.search(before[:-1].rstrip()):
        return False
    if re.match(r"(?i)^(?:" + "|".join(_participial_clause_ing_lookalike_verbs) + r")\b", prefix):
        return False
    if head.lower() in _participial_clause_coming_viewpoint_heads and _PARTICIPIAL_CLAUSE_COMING_FROM_PERSON.search(prefix):
        return False
    # An -ing subject followed directly by a copula is a gerund subject, not
    # the adverbial opener in B9's declared domain.
    if _PARTICIPIAL_CLAUSE_FINITE_AFTER.match(rest):
        return False
    if _PARTICIPIAL_CLAUSE_OBJECT_PRONOUN_AFTER.match(rest):
        return False
    # The sentence is tagged once and split at the opener's comma, so each
    # side keeps its context ("Steven learned" tagged alone reads Steven as
    # an adverb).
    def words(tagged):
        return [(w, t) for w, t, _ in tagged if w[:1].isalpha() or w[:1].isdigit() or (w[:1] == "'" and w[1:2].isalpha()) or w == ","]
    tagged = _participial_clause_read_tagged(sentence)
    head_at = match.start(1) - sentence_start
    comma_at = match.end() - sentence_start
    pre_all, post_all = [], []
    at = -1
    for token in tagged:
        # A token the tokenizer rewrote (a quotation mark) has no offset and
        # stays on the side of the token before it.
        if token[2] is not None:
            at = token[2]
        if at >= comma_at:
            post_all.append(token)
        elif at >= head_at:
            pre_all.append(token)
    pre_tags = words(pre_all)
    post_tags = words(post_all)
    pre_words = [(w, t) for w, t in pre_tags[1:] if w != ","]
    if _participial_clause_initial_gerund_subject(head, pre_words, post_all):
        return False
    opener_last = pre_words[-1][0] if pre_words else head
    pre_host = _participial_clause_opener_host(pre_tags[1:], True, opener_last)
    if pre_host == "gerund":
        return False
    finite_pre = pre_host in code_labels.PARTICIPIAL_CLAUSE_HOST_STATES
    finite_post = False
    if not finite_pre:
        post_host = _participial_clause_opener_host(post_tags, False, opener_last, after_self=pre_host == "self")
        if post_host == "gerund":
            return False
        # An opener that ran into its own finite verb needs a main clause
        # after the comma, not only a subordinate clause's verb
        # ("Accompanying his article was a modified image, in which ...").
        finite_post = post_host == "host" or (post_host == "weak" and pre_host != "self")
    first_word, first_tag = next(
        ((w, t) for w, t in post_tags if t != "RB" and w != "," and w.lower() not in _participial_clause_politeness_markers),
        ("", ""),
    )
    # A present-tense verb opening the main clause with no subject before it
    # is an imperative whatever number the tagger gives it ("roll the dough").
    imperative = first_tag in {"VB", "VBP"} or first_word.lower() in _participial_clause_imperative_verbs
    # After an opener that ran into its own present or modal verb, a bare
    # verb opening the next segment continues that verb's series ("Reducing
    # support too soon could jeopardise the recovery, exacerbate ..."); only
    # "let" still opens an imperative ("Having touched upon ..., let me
    # turn").
    if (pre_host == "self" and first_word.lower() not in _participial_clause_imperative_let_verbs
            and any(t in _PARTICIPIAL_CLAUSE_PRESENT_FINITE_TAGS for _, t in pre_words)):
        imperative = False
    # A page-break excerpt in the saved development sample ends just after
    # the subject. Preserve that narrow interrupted form.
    interrupted = head.lower() == "having" and bool(_PARTICIPIAL_CLAUSE_BARE_PRONOUN.fullmatch(rest))
    return finite_pre or finite_post or imperative or interrupted


# Patterns _participial_medial_is_clause and the functions after it read, named so the app's build can read them from here.
# The -ing word modifies the next list item ("shopping bags, and books") or is itself the item
# before the last ("value, meaning, and purpose").
_PARTICIPIAL_CLAUSE_LIST_ITEM_AFTER = re.compile(
    r"\s+[a-z]+s?\s*,\s*(?:" + "|".join(LIKE_ITEM_COORDINATORS) + r")\b"
    + r"|\s*,\s*(?:" + "|".join(LIKE_ITEM_COORDINATORS) + r")\s+[a-z]",
    re.I,
)
_PARTICIPIAL_CLAUSE_ING_WORD = re.compile(r"\b[A-Za-z]+ing\b", re.I)
_PARTICIPIAL_CLAUSE_NESTED_TAIL_LINK = re.compile(
    r"\b(?:" + "|".join(word_lists.get_list(_word_lists, "participial_nested_tail_links")) + r")\b",
    re.I,
)
_PARTICIPIAL_CLAUSE_SERIES_JOIN = re.compile(
    r"\b(?:" + "|".join(word_lists.get_list(_word_lists, "participial_series_joins")) + r")\s+[A-Za-z]+ing\b",
    re.I,
)
_PARTICIPIAL_CLAUSE_CITATION_AFTER = re.compile(
    r"^\s*(?:" + "|".join(word_lists.get_list(_word_lists, "participial_citation_tails")) + r")\s*(?:no\.|by\b)",
    re.I,
)
_participial_clause_speech_nouns = word_lists.get_list(_word_lists, "participial_speech_nouns")
_participial_clause_speech_attribution = "|".join(word_lists.get_list(_word_lists, "participial_speech_attribution_words"))
_PARTICIPIAL_CLAUSE_SPEECH_AFTER = re.compile(
    r"^\s*(?:" + "|".join(_participial_clause_speech_nouns)
    + r")\s+(?:" + _participial_clause_speech_attribution + r")\b",
    re.I,
)
_PARTICIPIAL_CLAUSE_BYLINE_END = re.compile(r"\bby\s+[A-Z][a-z]+(?:\s+[A-Z][a-z]+)+\s*$")
_PARTICIPIAL_CLAUSE_FINITE_CAPS = re.compile(
    r"\b(?:" + "|".join(word_lists.get_list(_word_lists, "participial_uppercase_finites")) + r"|[A-Z]{3,}ED)\b",
)
_PARTICIPIAL_CLAUSE_NOUN_BEFORE_COMMA = re.compile(
    r"\b(?:" + "|".join(word_lists.get_list(_word_lists, "participial_nouns_before_comma")) + r")\s*,\s*$",
    re.I,
)
_PARTICIPIAL_CLAUSE_PEOPLE_ING_BEFORE = re.compile(
    r"\b(?:" + "|".join(word_lists.get_list(_word_lists, "participial_people_with_ing")) + r")\s+[A-Za-z]+ing\b[^,;]*,\s*$",
    re.I,
)
_PARTICIPIAL_CLAUSE_PERSON_BEFORE = re.compile(
    r"\b(?:" + "|".join(word_lists.get_list(_word_lists, "participial_person_antecedents"))
    + r")\s*,\s*(?:[^,;]+,\s*)?$",
    re.I,
)
_participial_clause_reduced_relative_heads = word_lists.get_set(_word_lists, "participial_reduced_relative_heads")
_participial_clause_noun_modifier_heads = word_lists.get_set(_word_lists, "participial_noun_modifier_heads")
_participial_clause_series_left_boundaries = re.compile(
    r":\s*[^.!?]*$|\b(?:" + "|".join(word_lists.get_list(_word_lists, "participial_series_left_boundaries"))
    + r")\s+[^.!?]*$",
    re.I,
)


def _participial_medial_is_clause(text, twin, match, sentence, sentence_start):
    """Exclude list items, titles and noun modifiers from comma-led B9."""
    start = match.start(1)
    left = text[sentence_start:start]
    right = text[match.end(1):sentence_start + len(sentence)]
    head = match[1]
    # A comma-led -ing modifier inside a noun list is not a second action:
    # "vegetables, shopping bags, and books" (raw assessment, fault B9-3).
    # The tag is read on the conventional casing: in capitals every word
    # tags as a name, and the case-reversed reading would count the item.
    if (_PARTICIPIAL_CLAUSE_LIST_ITEM_AFTER.match(right)
            and _participial_clause_conventional_reading(text, twin, lambda version: _tag_at(version, start) in {"NN", "NNS", "JJ"})):
        return False
    # Three coordinated -ing items are noun/list uses when introduced by a
    # label, a governor, or another item. A without-clause breaks that series.
    series_left = _PARTICIPIAL_CLAUSE_ING_WORD.findall(left)
    series_right = _PARTICIPIAL_CLAUSE_ING_WORD.findall(right)
    # Complement/temporal scopes own their inner series, not the outer head.
    first_inner = _PARTICIPIAL_CLAUSE_ING_WORD.search(right)
    before_inner = right[:first_inner.start()] if first_inner else ""
    nested_tail = bool(first_inner and not series_left and ":" not in left and
        (not before_inner.strip() or _PARTICIPIAL_CLAUSE_NESTED_TAIL_LINK.search(before_inner)) and
        any(tag in {"VBD", "VBP", "VBZ", "MD"} for _, tag, _ in _participial_clause_read_tagged(left)))
    if not nested_tail and not re.search(r"\bwithout\b", left, re.I) and len(series_left) + len(series_right) >= 2:
        if _participial_clause_series_left_boundaries.search(left) or _PARTICIPIAL_CLAUSE_SERIES_JOIN.search(right):
            return False
    if _PARTICIPIAL_CLAUSE_CITATION_AFTER.match(right):
        return False
    if _PARTICIPIAL_CLAUSE_SPEECH_AFTER.match(right):
        return False
    if ":" in left and _PARTICIPIAL_CLAUSE_BYLINE_END.search(right):
        return False
    # All-caps headings are headings only when they have cased letters;
    # scripts without case must not be rejected by this test.
    label = left.rsplit("\n", 1)[-1].strip()
    if label and not any(ch.islower() for ch in label) and any(ch.isupper() for ch in label) and (":" in label or len(label.split()) > 2):
        finite_caps = _PARTICIPIAL_CLAUSE_FINITE_CAPS.search(label) or any(
            word.lower() in REL_IRREGULAR_VERBS for word in re.findall(r"\b[A-Z]+\b", label)
        )
        if not finite_caps and not any(tag in {"VBD", "VBP", "VBZ", "MD"} for _, tag, _ in _participial_clause_read_tagged(label)):
            return False
    if head.lower() in _participial_clause_reduced_relative_heads and _PARTICIPIAL_CLAUSE_NOUN_BEFORE_COMMA.search(left):
        return False
    if _PARTICIPIAL_CLAUSE_PEOPLE_ING_BEFORE.search(left):
        return False
    # A definition or descriptive aside with an explicit noun immediately
    # before the comma modifies that noun, rather than the main subject.
    if _PARTICIPIAL_CLAUSE_PERSON_BEFORE.search(left):
        return False
    # A gerund subject: the -ing phrase runs, through a comment clause, into
    # a finite verb that has no other subject ("being able to do that
    # continuous security testing, I think, is really important").
    tail = _participial_clause_read_tagged(right)
    first_comma = next((k for k, (w, _, _) in enumerate(tail) if w == ","), None)
    if first_comma is not None and first_comma + 4 < len(tail):
        _, pronoun, verb, close = tail[first_comma:first_comma + 4]
        after = first_comma + 4
        while after < len(tail) and tail[after][1] == "RB":
            after += 1
        if (pronoun[1] == "PRP" and verb[1] in {"VBP", "VBD"} and close[0] == ","
                and after < len(tail) and tail[after][1] in {"VBZ", "VBD", "VBP", "MD"}):
            return False
    return True


# Patterns _participial_subordinate_is_clause and the functions after it read, named so the app's build can read them from here.
_PARTICIPIAL_CLAUSE_WITHOUT_END = re.compile(r"\bwithout\s*$", re.I)
_PARTICIPIAL_CLAUSE_WITH_ING = re.compile(r"\bwith\s+([A-Za-z]+ing)\b", re.I)
_PARTICIPIAL_CLAUSE_DIRECT_NOUN = re.compile(
    r"^\s+(?!" + "|".join(word + r"\b" for word in word_lists.get_list(_word_lists, "participial_bare_noun_exclusions"))
    + r")[A-Za-z]+\b",
    re.I,
)
_PARTICIPIAL_CLAUSE_PASSIVE_AGENT_END = re.compile(
    r"\b(?:" + "|".join(word_lists.get_list(_word_lists, "passive_agent_be_forms")) + r")\s+\w+(?:ed|en)\s+by\s*$",
    re.I,
)


def _participial_subordinate_is_clause(text, match, sentence, sentence_start):
    left = text[sentence_start:match.start(1)]
    right = text[match.end(1):sentence_start + len(sentence)]
    head = match[1]
    if _PARTICIPIAL_CLAUSE_WITHOUT_END.search(left):
        paired = _PARTICIPIAL_CLAUSE_WITH_ING.search(right)
        if paired and paired[1].lower() == head.lower():
            return False
    if re.search(r"(?i)\bby\s*$", left):
        if head.lower() in _participial_clause_noun_modifier_heads:
            direct_noun = _PARTICIPIAL_CLAUSE_DIRECT_NOUN.match(right)
            passive_agent = _PARTICIPIAL_CLAUSE_PASSIVE_AGENT_END.search(left)
            if direct_noun and (_tag_at(text, match.start(1)) == "JJ" or passive_agent):
                return False
    return True


_ASCII_CASE_REVERSAL = str.maketrans(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz",
)
_PARTICIPIAL_CLAUSE_PUNCT_TAGS = {",", ".", ":", "(", ")", "``", "''", "-LRB-", "-RRB-"}
_PARTICIPIAL_CLAUSE_FINITE_TAGS = set(PENN_FINITE_TAGS)
_PARTICIPIAL_CLAUSE_HOST_VERB_TAGS = _PARTICIPIAL_CLAUSE_FINITE_TAGS | {"VB"}
# A comma-led "regarding" is the topic preposition after a noun it is about
# or a word that opens its clause ("said that, regarding ...", "when,
# regarding ...").
_PARTICIPIAL_CLAUSE_TOPIC_ANCHOR_TAGS = {"NN", "NNS", "NNP", "NNPS", "IN", "CC", "DT", "WDT", "WRB"}


def _participial_clause_eventive_noun(word, argument=True):
    """An event or period: a listed event noun, or a nominal ending on a stem
    of three or more letters ("resignation"; not "dance"). The endings shared
    with things and states count only when `argument` is true."""
    word = word.lower()
    stem = word[:-1] if len(word) > 4 and word.endswith("s") else word
    if word in PARTICIPIAL_CLAUSE_EVENT_NOUNS or stem in PARTICIPIAL_CLAUSE_EVENT_NOUNS:
        return True
    endings = PARTICIPIAL_CLAUSE_EVENTIVE_SUFFIXES | PARTICIPIAL_CLAUSE_ARGUMENT_SUFFIXES if argument else PARTICIPIAL_CLAUSE_EVENTIVE_SUFFIXES
    return any(stem.endswith(end) and len(stem) - len(end) >= 3 for end in endings)


# The prepositions that give a complement its own argument ("the requirements of the law").
_PARTICIPIAL_CLAUSE_ARGUMENT_PREPOSITIONS = frozenset(word_lists.get_list(_word_lists, "participial_argument_prepositions"))

def _participial_clause_has_argument(phrase):
    """Whether a complement reads as an event rather than a thing: a
    possessor ("his departure", "the Union's collapse"), an of/from/by/in/to
    phrase ("the implementation of the fee schedule", "the developments in
    Europe"), a demonstrative ("these developments") or no determiner at all
    ("public exposure"). "the requirements" alone is a thing followed."""
    if not phrase or phrase[0][1] != "DT" or phrase[0][0].lower() in DEMONSTRATIVES:
        return True
    return any(tag in {"PRP$", "POS"} or word.lower() in _PARTICIPIAL_CLAUSE_ARGUMENT_PREPOSITIONS for word, tag, _ in phrase)


def _participial_clause_host_acts_on_object(left):
    """Whether the clause before the comma is a doer acting on one specific
    thing: a subject (a personal pronoun, a name, or a determiner and noun),
    a verb that does not state containment, then a determiner of one thing,
    any adjectives, and a singular noun ending the clause ("The committee
    narrowed the list,"; "They widened the squad,")."""
    k = len(left) - 1
    if k < 0 or left[k][1] != "NN":
        return False
    k -= 1
    while k >= 0 and left[k][1] == "JJ":
        k -= 1
    if k < 0 or left[k][1] not in DETERMINER_TAGS or left[k][0].lower() not in PARTICIPIAL_CLAUSE_SPECIFIC_DETERMINERS:
        return False
    k -= 1
    if k < 0 or left[k][1] not in TENSED_TAGS:
        return False
    verb = left[k][0].lower()
    if verb in PARTICIPIAL_CLAUSE_CONTAINMENT_VERBS or verb in PARTICIPIAL_CLAUSE_COPULAR_FORMS:
        return False
    k -= 1
    while k >= 0 and left[k][1] == "RB":
        k -= 1
    if k < 0:
        return False
    word, tag, _ = left[k]
    if word.lower() in PARTICIPIAL_CLAUSE_AGENT_PRONOUNS or tag in {"NNP", "NNPS"}:
        return True
    return tag in {"NN", "NNS"} and k > 0 and left[k - 1][1] == "DT"


def _participial_clause_second_complement(phrase, words):
    """Index of a second complement (in/into/from/as/among) after the
    -ing word's object noun phrase, or None: "including the new hires in
    the meeting", "excluding the twins from the photo"."""
    for k, (word, tag, _) in enumerate(phrase):
        if k and word.lower() in words:
            return k
        if tag in _PARTICIPIAL_CLAUSE_PREPOSITION_TAGS or (tag.startswith("VB") and tag != "VBG"):
            return None
    return None


# The tags that end a complement's noun phrase before its head: a preposition, "to" or a relative word.
_PARTICIPIAL_CLAUSE_PHRASE_HEAD_STOP_TAGS = frozenset({"IN", "TO", "WDT", "WP"})

def _participial_clause_phrase_head(phrase):
    """The complement's last noun before a preposition or verb ("the
    military coup in Baghdad" -> coup; "the Austro-Prussian War" -> War)."""
    head = None
    for word, tag, _ in phrase:
        if tag in _PARTICIPIAL_CLAUSE_PHRASE_HEAD_STOP_TAGS or tag.startswith("VB") and tag != "VBG":
            break
        if tag in {"NN", "NNS", "NNP", "NNPS"}:
            head = word
    return head


def _participial_clause_host_verb(host, last):
    """Index of the host clause's verb: its last verb (a comma-led participle
    follows the nearest clause) or first (an opener precedes its main clause).
    A bare verb after a modal resolves to the modal; an infinitive after "to"
    is skipped for the verb that governs it ("a nice way to cool down")."""
    verbs = [k for k, (_, tag, _) in enumerate(host) if tag in _PARTICIPIAL_CLAUSE_HOST_VERB_TAGS]
    for k in (reversed(verbs) if last else verbs):
        before = k - 1
        while before >= 0 and host[before][1] == "RB":
            before -= 1
        if host[k][1] == "VB" and before >= 0 and host[before][1] == "TO":
            continue
        if host[k][1] == "VB" and before >= 0 and host[before][1] == "MD":
            return before
        return k
    return None


def _participial_clause_host_lacks_agent(host, last, fragment):
    """Whether a host clause has no subject that could perform the -ing action.

    True for a copular predicate whose subject is not a person ("This is a
    blessing, considering ..."; "Using this rule, it is easy ..."), and, when
    `fragment` is set, for a verbless fragment ("And just in time,
    considering ..."). A lexical verb, a passive, an imperative (its doer is
    the reader) or a personal subject keeps the participle ("Dane frowned,
    considering the idea"; "Fry the eggs, using a spoon").
    """
    verb = _participial_clause_host_verb(host, last)
    if verb is None:
        return fragment
    subject = verb - 1
    while subject >= 0 and host[subject][1] == "RB":
        subject -= 1
    if host[verb][1] == "VB":
        return False
    if subject >= 0:
        word, tag, _ = host[subject]
        if word.lower() in PARTICIPIAL_CLAUSE_AGENT_PRONOUNS or tag in {"NNP", "NNPS"}:
            return False
    if host[verb][1] == "MD":
        verb += 1
        while verb < len(host) and host[verb][1] in {"RB", "MD"}:
            verb += 1
        if verb >= len(host):
            return False
    if host[verb][0].lower() not in PARTICIPIAL_CLAUSE_COPULAR_FORMS:
        return False
    after = verb + 1
    while after < len(host) and host[after][1] == "RB":
        after += 1
    return not (after < len(host) and host[after][1] in {"VBN", "VBG"})


# The tags that end the search for a finite verb: those that end a noun phrase's head, and "WRB".
_PARTICIPIAL_CLAUSE_FINITE_CLAUSE_STOP_TAGS = _PARTICIPIAL_CLAUSE_PHRASE_HEAD_STOP_TAGS | {"WRB"}

def _participial_clause_heads_finite_clause(phrase):
    """Whether "considering" introduces a finite clause, the conjunction
    "given that" ("Which was weird, considering he was 80"; "considering that
    the ball is already in the air")."""
    if phrase and phrase[0][0].lower() == "that" and phrase[0][1] == "IN":
        return True
    for word, tag, _ in phrase[:8]:
        if tag in _PARTICIPIAL_CLAUSE_FINITE_TAGS:
            return True
        if tag in _PARTICIPIAL_CLAUSE_FINITE_CLAUSE_STOP_TAGS:
            return False
    return False


# The marks after which an -ing word stands in the middle of a sentence.
_PARTICIPIAL_CLAUSE_MEDIAL_MARKS = frozenset({",", ";"})
# The prepositions that open the second complement of "regard" ("regarding the parchment with interest", "as unjust").
_PARTICIPIAL_CLAUSE_REGARD_COMPLEMENTS = frozenset(word_lists.get_list(_word_lists, "regard_verb_complements"))

_participial_clause_adverb_split_heads = word_lists.get_set(_word_lists, "participial_adverb_split_heads")
_participial_clause_prepositional_roles = word_lists.get_map(_word_lists, "participial_preposition_roles")
_participial_clause_proform_heads = word_lists.get_set(_word_lists, "participial_proform_heads")


def _participial_prepositional_use(text, start, initial):
    """Whether the -ing word at `start` is used as a preposition or conjunction.

    Mae, 2026-10-24: prepositional uses do not count; genuine verb uses of
    the same words do. `initial` is True for the sentence-opening branch,
    False for comma-led and subordinator-led matches.
    """
    tokens, index = _participial_clause_tag_window(text, start)
    if index is None:
        return False
    word = tokens[index][0].lower()
    role = _participial_clause_prepositional_roles.get(word)
    rest = tokens[index + 1:]
    nxt = rest[0][0].lower() if rest else ""
    nxt_tag = rest[0][1] if rest else ""
    end = next((k for k, (_, tag, _) in enumerate(rest) if tag in _PARTICIPIAL_CLAUSE_PUNCT_TAGS), len(rest))
    phrase = rest[:end]
    if f"{word} {nxt}" in PARTICIPIAL_CLAUSE_PREPOSITIONAL_COMPLEMENTS:
        return True
    # "owing mainly to", "according largely to": an adverb inside the fixed
    # preposition. "depending entirely on his hands" stays the verb.
    if (word in _participial_clause_adverb_split_heads and nxt_tag == "RB" and len(rest) > 1
            and f"{word} {rest[1][0].lower()}" in PARTICIPIAL_CLAUSE_PREPOSITIONAL_COMPLEMENTS):
        return True
    # "It varies, depending." The bare elliptical conjunction.
    if role == "elliptical" and not phrase:
        return True
    # "failing that" (if that does not happen), "following this" (after
    # this): a pro-form as the whole complement.
    if word in _participial_clause_proform_heads and len(phrase) == 1 and nxt in PARTICIPIAL_CLAUSE_PROFORM_COMPLEMENTS:
        return True
    # Notwithstanding takes a noun phrase or a that-clause, or stands after
    # its noun phrase as an adverb ("The convention, notwithstanding,
    # proceeded"); English has no verb it could be a participle of.
    if role == "unconditional":
        return True
    object_pronoun = nxt in PARTICIPIAL_CLAUSE_OBJECT_PRONOUNS and nxt_tag == "PRP"
    noun_phrase = nxt_tag in PARTICIPIAL_CLAUSE_NOUN_PHRASE_START_TAGS and not object_pronoun
    if role == "noun_phrase":
        return noun_phrase
    # The subordinator branch ("by including", "while considering") reads the
    # -ing word as a verb; only the fixed complements above apply there.
    medial = not initial and index > 0 and tokens[index - 1][0] in _PARTICIPIAL_CLAUSE_MEDIAL_MARKS
    if not (initial or medial):
        return False
    left = tokens[:index - 1] if medial else []
    left_has_verb = any(tag in _PARTICIPIAL_CLAUSE_HOST_VERB_TAGS for _, tag, _ in left)
    if initial:
        comma = next((k for k, (_, tag, _) in enumerate(rest) if tag == ","), None)
        host, last = (rest[comma + 1:] if comma is not None else []), False
    elif left_has_verb:
        host, last = left, True
    else:
        host, last = (rest[end + 1:] if end < len(rest) and rest[end][0] == "," else []), False
    phrase_words = [w.lower() for w, _, _ in phrase]
    head = _participial_clause_phrase_head(phrase)
    eventive = head is not None and _participial_clause_eventive_noun(head)
    event_with_argument = head is not None and _participial_clause_eventive_noun(head, argument=_participial_clause_has_argument(phrase))
    if role in ("list_inclusion", "list_exclusion"):
        # The detector reads these as the verb when they have a doer acting
        # on an object: the object with a second complement ("including the
        # new hires in the meeting", "excluding the twins from the photo",
        # "including them in the plan"), or a host clause whose doer acts on
        # one specific thing ("The committee narrowed the list, excluding
        # anyone without a degree"). Otherwise it reads them as introducing
        # a list or example of what precedes ("several risks, including
        # flooding"; "$114.6 billion, excluding supplemental
        # appropriations"; "including: ...").
        # After a comma only an object pronoun shows a second complement:
        # "athletes from Kenya" after a noun phrase is still the list.
        second = ("from",) if role == "list_exclusion" else PARTICIPIAL_CLAUSE_VERB_SECOND_COMPLEMENTS
        if not initial and not object_pronoun:
            second = set()
        if (object_pronoun or noun_phrase) and _participial_clause_second_complement(phrase, second) is not None:
            return False
        return not (medial and _participial_clause_host_acts_on_object(left))
    if role == "non_person_topic":
        # A person as object is the verb "concern": "concerning him deeply",
        # "concerning everyone in the office".
        return noun_phrase and nxt not in PARTICIPIAL_CLAUSE_PERSON_OBJECTS
    if role == "topic_preposition":
        # The topic preposition starts its clause ("Regarding the budget, we
        # ..."; "Now, regarding the feudal system"; "said that, regarding
        # comments ...") or follows a noun it is about ("We sent a note,
        # regarding the delay"). With "as" or "with" ("regarding the laws as
        # unjust", "regarding the parchment with interest"), a person as
        # object, or after a clause ending in a verb or adverb ("she said
        # reflectively, regarding the parchment"), it is the verb "regard".
        if not noun_phrase or _participial_clause_second_complement(phrase, _PARTICIPIAL_CLAUSE_REGARD_COMPLEMENTS) is not None:
            return False
        if initial or not left_has_verb:
            return True
        # A name straight after a verb is the speaker of an inverted quote
        # ("said Nektar, regarding the bubbling tank"), not a topic.
        anchor = left[-1][1]
        if anchor in {"NNP", "NNPS"} and len(left) > 1 and left[-2][1].startswith("VB"):
            return False
        return anchor in _PARTICIPIAL_CLAUSE_TOPIC_ANCHOR_TAGS
    if role == "exception_head":
        # "unless there is": an indefinite or eventive object, or a host
        # clause about what will or would happen ("It won't go out for a
        # thousand years, barring some catastrophic accident"). "barring X
        # from Y" and a person as object are the verb.
        if not noun_phrase or "from" in phrase_words:
            return False
        return nxt in PARTICIPIAL_CLAUSE_CONDITIONAL_DETERMINERS or eventive or any(tag == "MD" for _, tag, _ in host)
    if role == "temporal_head" and noun_phrase and event_with_argument:
        # "after": an event or period as object ("Following his death";
        # "following the collapse"), against a path, guide or person
        # ("following his gaze", "following her").
        return True
    if role == "stance_head" and _participial_clause_heads_finite_clause(phrase):
        return True
    # "using" has no construction here that separates a preposition from an
    # unattached verb ("Using this method, it is possible to ..." still has
    # an understood user), so it is left to count.
    # A person as object is followed or considered by someone: the verb
    # ("following him and nagging him").
    if role in ("temporal_head", "stance_head"):
        return not object_pronoun and _participial_clause_host_lacks_agent(host, last, fragment=role == "stance_head")
    return False


def _participial_clause_conventional_reading(text, twin, test):
    """`test` read on the conventionally cased version of the document.

    Mae, 2026-09-30: B9's verdict is invariant under case reversal, and the
    case-invariant count runs the detector on both `text` and its ASCII case
    reversal `twin`. The tagger reads ordinary casing, so both runs judge on
    whichever version has fewer ASCII capitals; on a tie both versions must
    pass. The choice is the same from either side of the reversal, and ASCII
    counts are the same in both runtimes.
    """
    upper = sum(1 for ch in text if "A" <= ch <= "Z")
    lower = sum(1 for ch in text if "a" <= ch <= "z")
    if upper < lower:
        return test(text)
    if upper > lower:
        return test(twin)
    return test(text) and test(twin)


def _participial_after_running_header(text, start):
    """Whether the head at `start` begins a lowercase line that follows a
    running header: the line continues a sentence broken by a page header
    ("C  SUNDAY   TALK" then "respecting  these  matters, ..."), so it is
    not a sentence opener. A running header is a short line of capitals
    without sentence punctuation."""
    line_start = text.rfind("\n", 0, start) + 1
    if text[line_start:start].strip() or not text[start:start + 1].islower():
        return False
    before = text[:line_start].rstrip()
    if not before:
        return False
    header = before[before.rfind("\n") + 1:].strip()
    letters = [ch for ch in header if ch.isalpha()]
    return (bool(letters) and len(header.split()) <= 8 and all(ch.isupper() for ch in letters)
            and not re.search(r"[.!?,;:]$", header))


def _participial_clause_prepositional_in_either_case(text, twin, start, initial):
    """`_participial_prepositional_use`, read on the conventionally cased version."""
    return _participial_clause_conventional_reading(text, twin, lambda version: _participial_prepositional_use(version, start, initial))


# Patterns _participial_clause_spans and the functions after it read, named so the app's build can read them from here.
_PARTICIPIAL_CLAUSE_SPEECH_TAIL = re.compile(
    r"^[^,;.!?]+,\s*(?:" + "|".join(_participial_clause_speech_nouns)
    + r")\s+(?:" + _participial_clause_speech_attribution + r")\b",
    re.I,
)
_PARTICIPIAL_CLAUSE_TITLED_SPEECH_TAIL = re.compile(
    r"^[A-Z]\w*ing\s+(?:[A-Z]\w*\s+){1,7}(?:"
    + "|".join(form for noun in _participial_clause_speech_nouns for form in (noun, noun.capitalize()))
    + r")\s+(?:" + _participial_clause_speech_attribution + r")\b",
)


@_case_scope
def _participial_clause_spans(text, branches=None):
    """Return original-source (head, start, end) for B9's direct detector. `branches`, when
    given, receives each one's branch: initial, medial or subordinate."""
    # Preserve offsets for the shared tagger qualification below.
    without_progressives = _PARTICIPIAL_PROGRESSIVE_RE.sub(lambda m: " " * len(m.group()), text)
    found = []
    twin = None
    for pattern in (
        _PARTICIPIAL_INITIAL_RE,
        _PARTICIPIAL_MEDIAL_RE,
        _PARTICIPIAL_SUBORD_RE,
    ):
        for match in pattern.finditer(without_progressives):
            head = match[1]
            start = match.start(1)
            if head.lower() in PARTICIPIAL_STOPWORDS and _tag_at(text, start) != "VBG":
                continue
            if head.lower() in PARTICIPIAL_NON_VERB_ING_HEADS:
                continue
            if twin is None:
                twin = _register_case_source(text.translate(_ASCII_CASE_REVERSAL), text)
            if _participial_clause_prepositional_in_either_case(text, twin, start, pattern is _PARTICIPIAL_INITIAL_RE):
                continue
            # The saved title ruling applies at the start as well as after a
            # comma. A scraped speech title is not the speaker doing its verb.
            sentence_start, sentence = _sentence_around(text, start)
            tail = sentence[start-sentence_start:]
            if (_PARTICIPIAL_CLAUSE_SPEECH_TAIL.search(tail) or _PARTICIPIAL_CLAUSE_TITLED_SPEECH_TAIL.search(tail)):
                continue
            if pattern is _PARTICIPIAL_INITIAL_RE:
                if _participial_clause_conventional_reading(text, twin, lambda version: _participial_after_running_header(version, start)):
                    continue
                if not _participial_initial_is_clause(text, match, sentence, sentence_start):
                    continue
            elif pattern is _PARTICIPIAL_MEDIAL_RE and not _participial_medial_is_clause(text, twin, match, sentence, sentence_start):
                continue
            elif pattern is _PARTICIPIAL_SUBORD_RE and not _participial_subordinate_is_clause(text, match, sentence, sentence_start):
                continue
            found.append((head, start, match.end(1)))
            if branches is not None:
                branches.append("initial" if pattern is _PARTICIPIAL_INITIAL_RE
                                else "medial" if pattern is _PARTICIPIAL_MEDIAL_RE else "subordinate")
    return found


def extract_participial_clauses(text):
    """Return adverbial present-participial clause heads (Biber's definition)."""
    return [head for head, _, _ in _participial_clause_spans(text)]


@_case_scope
def _case_invariant_participial_clause_spans(text, direct=None):
    """B9 thresholded heads at original offsets, including case reversal.

    Mae's 2026-09-30 ruling exempts the direct count from case equality but
    requires an unchanged document verdict. ASCII-only reversal preserves
    Python source positions and leaves Unicode case-length changes untouched.
    `direct`, when given, is `_participial_clause_spans(text)` already read.
    """
    direct = _participial_clause_spans(text) if direct is None else direct
    flipped = _register_case_source(text.translate(_ASCII_CASE_REVERSAL), text)
    seen = {(start, end) for _, start, end in direct}
    merged = list(direct)
    for _, start, end in _participial_clause_spans(flipped):
        if (start, end) in seen:
            continue
        seen.add((start, end))
        merged.append((text[start:end], start, end))
    if len(merged) == len(direct):
        return direct
    merged.sort(key=lambda entry: (entry[1], entry[2]))
    return merged


def _rate_gate(check_id, count, words):
    """The feature-rate decision: enough words, enough instances, and the rate at or over the flag.

    `count` is the instances found and `words` the front-matter-stripped whitespace words.
    """
    minimum_words = threshold_value(check_id, "minimum_words")
    minimum_candidates = threshold_value(check_id, "minimum_candidates")
    maximum_rate = threshold_value(check_id, "maximum_rate_per_1000")
    # Two activation floors: enough words for a per-1000 rate to mean anything,
    # and enough instances that a lone hit cannot spike the rate on short text.
    long_enough = words >= minimum_words
    enough_candidates = count >= minimum_candidates
    eligible = long_enough and enough_candidates
    rate = count / words * 1000 if words else 0.0
    return {
        "words": words,
        "minimum_words": minimum_words,
        "minimum_candidates": minimum_candidates,
        "maximum_rate": maximum_rate,
        "long_enough": long_enough,
        "enough_candidates": enough_candidates,
        "rate": rate,
        "fired": not (not eligible or rate < maximum_rate),
    }


def _rate_activation(gate, count):
    if not gate["long_enough"]:
        return _activation_shortfall("minimum_words", gate["minimum_words"], gate["words"])
    if not gate["enough_candidates"]:
        return _activation_shortfall("minimum_candidates", gate["minimum_candidates"], count)
    return {}


def _biber_rate_result(check_id, count, gate, label, fired):
    """The feature-rate checks' result: the density a reader is shown, and whether it flags."""
    words = gate["words"]
    minimum_words = gate["minimum_words"]
    minimum_candidates = gate["minimum_candidates"]
    maximum_rate = gate["maximum_rate"]
    long_enough = gate["long_enough"]
    enough_candidates = gate["enough_candidates"]
    rate = gate["rate"]
    # The finding is the density, so the density is what a reader is shown.
    # These checks used to hand back every hit, which meant a draft using `it`
    # 267 times was quoted `"It", "it", "it" (+264 more)` — a list that repeats
    # one word the writer already knows and buries the rate that is the point.
    # The count is kept in `candidate_count`, which the sweeps and the cut-off
    # test read.
    metric = f"{count} {label} at {rate:.1f} per 1000 words (flag at {maximum_rate})"
    if not long_enough:
        metric = (
            f"{label}: {count}; below minimum length "
            f"({words}/{minimum_words} words)"
        )
    elif not enough_candidates:
        metric = (
            f"{label}: {count}; below minimum count "
            f"({count}/{minimum_candidates})"
        )
    return {
        "text": check_id,
        "passed": not fired,
        "candidate_count": count,
        "metric": metric,
        "evidence": metric,
        **_rate_activation(gate, count),
    }


def front_matter_spans(text, extents_of):
    """Source spans of `text` for the (start, end) extents `extents_of(source)` gives, where
    `source` is `text` after its front matter."""
    source = strip_front_matter(text)
    offset = len(text) - len(source)
    return [
        {"start": offset + start, "end": offset + end, "text": source[start:end]}
        for start, end in extents_of(source)
    ]


def decide_feature_rate(check_id):
    """A feature-rate test: its detectors' finds, pooled, through `_rate_gate`, words counted
    after the front matter."""
    def decide_feature_rate(evidence, text):
        count = sum(len(spans) for spans in evidence.values())
        return _rate_gate(check_id, count, len(strip_front_matter(text).split()))["fired"]
    return decide_feature_rate


_RATE_TEST_LABELS = registries.load_vocabulary()["rate_test_labels"]


def project_rate_test(test_id, text):
    """Report a registered feature-rate test's decision as a density."""
    with _shared_readings():
        result = run_test(test_id, text)
        # The participial test also counts finds from the case-reversed reading.
        if test_id == "no-participial-clause-rate":
            count = _participial_count(text)
        else:
            count = sum(len(spans) for spans in result["evidence"].values())
    words = len(strip_front_matter(text).split())
    gate = _rate_gate(test_id, count, words)
    return _biber_rate_result(test_id, count, gate, _RATE_TEST_LABELS[test_id], result["fired"])


def recorded_extents(extract):
    """The (start, end) extents `extract(source, extents)` records as it finds each entry."""
    def extents_of(source):
        extents = []
        extract(source, extents)
        return extents
    return extents_of


def nominalisation_spans(text):
    """Detector nominalisation_spans: each nominalisation that passes the prior and frame checks,
    front matter skipped."""
    return front_matter_spans(text, recorded_extents(nominalisation_matches))


# "the claim that costs rose": after "that", a plural-shaped word the relative
# regex takes for the clause's verb is that clause's own subject when the
# sentence's next word is a finite verb ("costs rose", "plants feel", "costs
# are rising"). Only a word ending in -s can be that noun; an auxiliary ("the
# time that has happened"), a modal ("a solution that would do") or an
# irregular past is the relative's own verb. The sentence's shape decides
# first (an auxiliary or a modal after), the skill's tagger breaks the tie
# (VBZ, VBD, VBP, MD). The app uses the same rule in readsAsComplementSubject.
# The plain finite auxiliaries, once: be, have, do and the modals, without "am". The relative-clause reader, its
# joined-verb test and B8 take their views of it.
# "be" first: its plain finite forms are BE_FORMS', FINITE_BE's and NEGATED_BE_FORMS' roots too.
FINITE_BE_PLAIN = tuple(word_lists.get_list(_word_lists, "finite_be_forms"))
FINITE_HAVE = tuple(word_lists.get_list(_word_lists, "finite_have_forms"))
MODALS = tuple(word_lists.get_list(_word_lists, "modal_auxiliaries"))
FINITE_DO = tuple(word_lists.get_list(_word_lists, "finite_do_forms"))
FINITE_AUXILIARIES = FINITE_BE_PLAIN + FINITE_HAVE + FINITE_DO + MODALS
_REL_AUXILIARY = re.compile(r"^(?:" + "|".join(FINITE_AUXILIARIES) + r")$", re.IGNORECASE)
_REL_FINITE_TAGS = frozenset(PENN_FINITE_TAGS)


def _reads_as_complement_subject(text, start, end):
    """Whether the last word of text[start:end] is a clause subject, by the word after it."""
    sentence_start, sentence = _sentence_around(text, start)
    tokens = _tag_sentence(sentence)
    at = end - sentence_start
    index = next(
        (k for k, (token, _, offset) in enumerate(tokens) if offset is not None and offset + len(token) == at),
        -1,
    )
    if index < 0 or index + 1 >= len(tokens):
        return False
    candidate = tokens[index][0]
    if not candidate.lower().endswith("s") or _REL_AUXILIARY.match(candidate):
        return False
    following, tag, _ = tokens[index + 1]
    if not following[:1].isalpha():
        return False
    return bool(_REL_AUXILIARY.match(following)) or tag in _REL_FINITE_TAGS



# Saved 2026-09-29 broader B8 complement rule; noun-or-verb.ts is the twin.
_REL_PREDICATE_ADVERB = re.compile(
    r"^(?:" + "|".join(word_lists.get_list(_word_lists, "relative_predicate_adverbs")) + r")$",
    re.I,
)
_REL_CLAUSE_JOIN = re.compile(
    r"^(?:" + "|".join(word_lists.get_list(_word_lists, "relative_clause_joiners")) + r")$",
    re.I,
)


def _reads_as_noun_complement(text, start, end):
    sentence_start, sentence = _sentence_around(text, start)
    tokens = _tag_sentence(sentence)
    relative = next((i for i, (word, _, offset) in enumerate(tokens)
                     if offset is not None and start - sentence_start <= offset < end - sentence_start
                     and word.lower() in _rel_subject_markers), -1)
    if relative < 0 or tokens[relative][0].lower() != "that":
        return False
    if relative > 0 and tokens[relative - 1][0] in {")", "]"}:
        return True
    predicate = next((i for i, (word, _, offset) in enumerate(tokens)
                      if offset is not None and offset + len(word) == end - sentence_start), -1)
    # PD-399: a contracted negative is read as written out, so "the report that wasn't ready" ends its verb
    # at "was" as "the report that was not ready" does, and the "n't" is not taken for an adverb.
    if predicate > relative + 1 and tokens[predicate][0].lower() == "n't":
        predicate -= 1
    if predicate < relative:
        return False
    for word, tag, _ in tokens[relative + 1:predicate + 1]:
        if tag == "RB" and not word.lower().endswith("ly") and not _REL_PREDICATE_ADVERB.fullmatch(word):
            return True
    if tokens[predicate][1] not in {"VBD", "VBN"} or predicate + 1 >= len(tokens) or not tokens[predicate + 1][1].startswith("NN"):
        return False
    for index in range(predicate + 2, min(predicate + 9, len(tokens))):
        word, tag, _ = tokens[index]
        if not word[:1].isalpha() or _REL_CLAUSE_JOIN.fullmatch(word):
            break
        if _REL_AUXILIARY.fullmatch(word) or tag in _REL_FINITE_TAGS or (tag == "VB" and tokens[index - 1][0].lower() != "to"):
            return True
    return False


# Mae, 2026-10-24 (Q6 option 2): "the fact that gross margins are eroding"
# gives the clause after `that` its own subject; "a fact that caused her
# distress" does not. The word the regex took for the relative's verb is that
# subject when the tagger reads it as an adjective or singular noun opening a
# short noun phrase ("gross margins", "genus homo") that a finite verb then
# follows, or as a plural noun followed by a finite verb after one of the
# predicate adverbs ("MSMEs also need"; the bare plural case is
# `_reads_as_complement_subject`). The plural reading is for `that` only: a
# `who` clause has no content-clause subject ("The student who studies now
# passes later" stays a relative). The word must be one whole token, so the
# "t" of a split "doesn’t" is never read as a noun. noun-or-verb.ts's
# readsAsOwnClauseSubject is the twin.
_REL_SUBJECT_NOUN_TAGS = frozenset({"NN", "NNP", "JJ"})
_REL_PHRASE_TAGS = frozenset({"NN", "NNS", "NNP", "NNPS", "JJ", "POS"})


def _reads_as_own_clause_subject(text, start, end, relative_is_that):
    sentence_start, sentence = _sentence_around(text, start)
    tokens = _tag_sentence(sentence)
    index = next((k for k, (token, _, offset) in enumerate(tokens)
                  if offset == start - sentence_start and offset + len(token) == end - sentence_start), -1)
    if index < 0:
        return False
    tag = tokens[index][1]
    following = index + 1
    if tag in _REL_SUBJECT_NOUN_TAGS:
        while following < len(tokens) and following <= index + 3 and tokens[following][1] in _REL_PHRASE_TAGS:
            following += 1
        if following < len(tokens) and _REL_PREDICATE_ADVERB.match(tokens[following][0]):
            following += 1
    elif tag in {"NNS", "NNPS"} and relative_is_that:
        if following < len(tokens) and _REL_PREDICATE_ADVERB.match(tokens[following][0]):
            following += 1
        else:
            return False
    else:
        return False
    if following >= len(tokens) or not tokens[following][0][:1].isalpha():
        return False
    return bool(_REL_AUXILIARY.match(tokens[following][0])) or tokens[following][1] in _REL_FINITE_TAGS


# A subject pronoun or a contracted verb before the head ("I think that",
# "you're sure that"), with or without the hedge "kind of" ("I kind of thought
# that"), does not make the head a noun; the lowercased "i" otherwise tags JJ and licensed it.
_REL_UNLICENSING_BEFORE = re.compile(
    r"(?:\b(?:" + "|".join(word_lists.get_list(_word_lists, "participial_agent_pronouns")) + r")|'(?:re|ve|ll|m|d))"
    r"(?:\s+(?:" + "|".join(word_lists.get_list(_word_lists, "relative_hedge_nouns")) + r")\s+of)?\s*$",
    re.I,
)
# "no doubt that", "haven't a doubt that": the idiom's `that` clause completes
# the noun, or its `that` stands for an earlier idea. "no idea who" is an
# embedded question. "There is no idea that survives" stays a relative.
_REL_NEGATED_IDEA = re.compile(
    r"(?:\bno|(?:n't|" + "|".join(r"\b" + word for word in word_lists.get_list(_word_lists, "relative_negated_noun_markers"))
    + r")\s+(?:" + "|".join(word_lists.get_list(_word_lists, "relative_negated_noun_determiners")) + r"))\s+$",
    re.I,
)
_REL_IDEA_HEAD = re.compile(_alt_group(word_lists.get_alternatives(_word_lists, "relative_doubt_nouns")), re.I)
# An age after a possessive ("in his early 30s who left") is not the noun the
# clause describes; the person is.
_REL_AGE_HEAD = re.compile(
    r"\d0'?s|" + "|".join(word_lists.get_list(_word_lists, "relative_age_decades")),
    re.I,
)
_REL_AGE_BEFORE = re.compile(
    r"\b(?:" + "|".join(word_lists.get_list(_word_lists, "relative_age_possessives")) + r")\s+(?:(?:"
    + "|".join(word_lists.get_list(_word_lists, "relative_age_modifiers")) + r")\s+|mid-?\s*)?$",
    re.I,
)


# The verb test and the filters after it, shared by every route into a span.
_REL_VERB_TAGS = _REL_FINITE_TAGS | {"VB"}
_REL_AUXILIARY_TAIL = re.compile(
    r"(?:" + "|".join(word_lists.get_list(_word_lists, "relative_auxiliary_tail")) + r")(?:n't)?",
    re.I,
)
_REL_PRONOUN_TAIL = re.compile("|".join(word_lists.get_list(_word_lists, "relative_pronoun_tail")), re.I)
_REL_CONTENT_HEAD = re.compile(
    "|".join(word_lists.get_alternatives(_word_lists, "relative_content_nouns")),
    re.I,
)
_REL_CONTRACTED_AFTER = re.compile(_rel_auxiliary_clitic + r"\b", re.I)
_REL_TAIL_WORD = re.compile(r"\w+(?:'t)?$")
# Three changes from the B8 coverage review on 2026-10-25. Each acts on a regex match the tests above
# reject at one named stage; the admitted clause then passes the same filters
# as any other span. subject-relative.ts carries the same rules in the same order.
#   R1  the tail is an adverb the regex does not list ("Characters who first
#       seem"): the verb is the next word, after up to two more adverbs.
#   R2A a clause coordinated with a counted clause on the same noun
#       ("infrastructure that includes … and that is reinforced") counts as
#       its own occurrence, shown from the noun it shares.
#   R3  a WordNet verb the tagger reads as a singular noun after a plural head
#       ("anchors that structure", "reports that track") is the clause's verb.
_REL_LISTED_ADVERB = re.compile(_REL_ADVERB, re.I)
_REL_NEXT_WORD = re.compile(r"\s+(\w+(?:'t)?)\b")
_REL_COORDINATOR = re.compile(
    "|".join(word_lists.get_list(_word_lists, "relative_predicate_coordinators")),
    re.I,
)
_REL_COORDINATION_BREAK = re.compile(
    r"[;:!?]|\b(?:" + "|".join(word_lists.get_list(_word_lists, "relative_coordination_boundaries")) + r")\b",
    re.I,
)
_REL_DASH_BREAK = re.compile(r"[—–]|\s-\s")
_REL_CLEFT_OPENING = re.compile(
    r"^it(?:'s|\s+(?:" + "|".join(word_lists.get_list(_word_lists, "relative_cleft_openers")) + r"))"
    r"\s+(?!\s*an?\b)(?:\w+\s+){0,4}$",
    re.I,
)
# The joined relative after an object relative (route 4 in the B8 coverage review on
# 2026-10-25) also runs in the app's `joinedRelativeCandidate`. In
# "the body that I am meant to have and that is constitutive", the earlier clause is an
# object relative by B8's own reading (a personal-pronoun tail, the pronoun's verb next), so R2A
# has no counted clause to join; the joined clause counts when, besides R2A's text conditions:
#   - the earlier clause's head is tagged as a noun and is not a content noun ("the fact that");
#   - between the pronoun's verb and the coordinator there is one verb group: no second verb
#     starts a clause of its own ("The love that I have for you will burn …, but that will"), a
#     verb after an auxiliary, "to", a coordinator or a comma staying in the group;
#   - the earlier clause is not a cleft's ("It was as a spirit that she knew you, and that is");
#   - the parse makes the second `that`/`who` the subject of its clause (nsubj, nsubj:pass).
# Without a parse nothing is added.
_REL_PERSONAL_PRONOUNS = SUBJECT_PRONOUNS
_REL_JOINED_VERB_TAGS = frozenset(PENN_VERB_TAGS + ("MD",))
_REL_JOINED_GROUP_TAGS = frozenset(("VBD", "VBP", "VBZ", "MD", "VBN"))
_REL_JOINED_AUXILIARIES = frozenset(FINITE_AUXILIARIES) | word_lists.get_set(_word_lists, "relative_nonfinite_auxiliaries")
_REL_OPENING_MARKS = re.compile(r"^[\s\"“‘'(]+")
_REL_BOUND_TAIL_AFTER = re.compile(r"'s|\.\w|\(")


class _RelativeSpan:
    """A counted clause whose extent is not its regex match: an adverb clause
    extended to its verb ("Characters who first seem") or a coordinated clause
    shown from the noun it shares ("infrastructure that includes the financial
    markets and that is"). It answers the re.Match calls the callers make."""

    __slots__ = ("_text", "_start", "_end")

    def __init__(self, text, start, end):
        self._text, self._start, self._end = text, start, end

    def start(self):
        return self._start

    def end(self):
        return self._end

    def span(self):
        return self._start, self._end

    def group(self, index=0):
        if index != 0:
            raise IndexError("no such group")
        return self._text[self._start:self._end]

    def __repr__(self):
        return f"<_RelativeSpan span={self.span()}, match={self.group()!r}>"


def _rel_verb_reading(tagging_text, word, start, tag):
    """Whether `word` at `start`, tagged `tag` in context, can be the relative clause's verb."""
    lower = word.lower()
    base_verb = re.sub(r"(?<=sh)es$|(?<=ch)es$|(?<=x)es$|(?<=ss)es$|(?<=z)es$|(?<=o)es$|s$", "", re.sub(r"(?<=\w{2})ies$", "y", lower))
    return bool(_REL_AUXILIARY_TAIL.fullmatch(word)) or tag in _REL_VERB_TAGS or lower in REL_IRREGULAR_VERBS or (
        lower.endswith("s") and _tag_at(f"They {base_verb} them.", 5) in {"VB", "VBP"})


# Patterns _rel_clause_survives and the functions after it read, named so the app's build can read them from here.
_REL_COMMA_OBJECT_LIST = re.compile(r"\s+\w+\s*,\s*\w+")


def _rel_clause_survives(text, tagging_text, start, end, head, relative_is_that, tail_start, verb_tag):
    """The filters after the verb test: the clause's own subject, a complement subject, a noun complement."""
    if _reads_as_own_clause_subject(tagging_text, tail_start, end, relative_is_that):
        return False
    comma_object_list = bool(_REL_COMMA_OBJECT_LIST.match(text[end:]))
    content = bool(_REL_CONTENT_HEAD.fullmatch(head))
    if (verb_tag != "VBZ" or content) and _reads_as_complement_subject(tagging_text, start, end) and not (comma_object_list and not content):
        return False
    if content and _reads_as_noun_complement(tagging_text, start, end):
        return False
    return True


def _rel_adverb_extension(text, tagging_text, match, head, relative_is_that):
    """R1. The regex tail tags RB in context; the clause's verb is the next word
    after up to two more adverbs. A pronoun or determiner next means an object
    relative ("the book that once I read"). Returns the span's new end, or None."""
    position = match.end()
    for hop in range(3):
        next_word = _REL_NEXT_WORD.match(text, position)
        if not next_word:
            return None
        word, word_start = next_word.group(1), next_word.start(1)
        if _REL_PRONOUN_TAIL.fullmatch(word):
            return None
        tag = _tag_at(tagging_text, word_start)
        if hop < 2 and (tag == "RB" or _REL_LISTED_ADVERB.fullmatch(word)) and not _REL_AUXILIARY_TAIL.fullmatch(word):
            position = next_word.end()
            continue
        if not _rel_verb_reading(tagging_text, word, word_start, tag):
            return None
        end = next_word.end()
        return end if _rel_clause_survives(text, tagging_text, match.start(), end, head, relative_is_that, word_start, tag) else None
    return None


# Patterns _rel_coordinated_span and the functions after it read, named so the app's build can read them from here.
_REL_WHO_AFTER = re.compile(r"\s+who\b", re.I)


def _rel_coordinated_span(text, tagging_text, match, relative, prior, sentence_start, sentence):
    """R2A. The head is a coordinator and the previous regex match in the same
    sentence is a counted clause with the same relativiser; this clause shares
    its noun. Breaks: sentence punctuation, another relativiser or a dash
    between the clauses; a contracted "that's" (a demonstrative, in the read
    sample); "who" in a question. Returns (shared head start, end), or None."""
    rel = relative.group(1).lower()
    if not (prior and prior["accepted"] and prior["sentence_start"] == sentence_start and prior["rel"] == rel):
        return None
    between = text[prior["match_end"]:match.start()]
    if _REL_COORDINATION_BREAK.search(between) or _REL_DASH_BREAK.search(between):
        return None
    if rel == "who" and sentence.rstrip().endswith("?"):
        return None
    after = match.group()[relative.end():]
    if _REL_CONTRACTED_AFTER.match(after):
        # "Who's Who" is a title, not a clause.
        if rel == "that" or _REL_WHO_AFTER.match(text[match.end():]):
            return None
        return prior["head_start"], match.end()
    tail = _REL_TAIL_WORD.search(match.group())
    if not tail or _REL_PRONOUN_TAIL.fullmatch(tail.group()):
        return None
    tail_start = match.start() + tail.start()
    verb_tag = _tag_at(tagging_text, tail_start)
    if not _rel_verb_reading(tagging_text, tail.group(), tail_start, verb_tag):
        return None
    if not _rel_clause_survives(text, tagging_text, match.start(), match.end(), prior["head"], rel == "that", tail_start, verb_tag):
        return None
    return prior["head_start"], match.end()


def _rel_joined_relative(text, tagging_text, match, relative, prior, sentence_start, sentence):
    """The joined relative after an object relative, as far as the tags decide it (the comment at
    `_REL_PERSONAL_PRONOUNS`). Returns what the parser check needs, or None."""
    rel = relative.group(1).lower()
    if not (prior and not prior["accepted"] and prior.get("reached_tail") and prior["sentence_start"] == sentence_start and prior["rel"] == rel):
        return None
    between = text[prior["match_end"]:match.start()]
    if _REL_COORDINATION_BREAK.search(between) or _REL_DASH_BREAK.search(between):
        return None
    if rel == "who" and sentence.rstrip().endswith("?"):
        return None
    if _REL_CONTRACTED_AFTER.match(match.group()[relative.end():]):
        return None
    head = prior["head"] or ""
    if _REL_CONTENT_HEAD.fullmatch(head) or not (_tag_at(tagging_text, prior["head_start"]) or "").startswith("NN"):
        return None
    tail = _REL_TAIL_WORD.search(text[prior["head_start"]:prior["match_end"]])
    if not tail or tail.group().lower() not in _REL_PERSONAL_PRONOUNS:
        return None
    tail_start = prior["head_start"] + tail.start()
    prior_start, prior_sentence = _sentence_around(tagging_text, tail_start)
    if _REL_CLEFT_OPENING.search(_REL_OPENING_MARKS.sub("", prior_sentence[:prior["head_start"] - prior_start])):
        return None
    tokens = _tag_sentence(prior_sentence)
    pronoun = next((i for i, (_, _, offset) in enumerate(tokens) if offset is not None and prior_start + offset == tail_start), None)
    if pronoun is None:
        return None
    verb, adverbs = pronoun + 1, 0
    while verb < len(tokens) and tokens[verb][1] == "RB" and adverbs < 2:
        verb += 1
        adverbs += 1
    if verb >= len(tokens) or tokens[verb][1] not in _REL_JOINED_VERB_TAGS:
        return None
    for k in range(verb + 1, len(tokens)):
        if tokens[k][2] is None or prior_start + tokens[k][2] >= match.start():
            break
        if tokens[k][1] in _REL_JOINED_GROUP_TAGS:
            before = k - 1
            while before > verb and tokens[before][1] == "RB":
                before -= 1
            word, tag, _ = tokens[before]
            if not (word.lower() in _REL_JOINED_AUXILIARIES or tag in ("TO", "CC") or word == ","):
                return None
    return {"start": prior["head_start"], "end": match.end(), "relative_start": match.start() + relative.start()}


def _rel_noun_predicate(text, tagging_text, match, head, head_tag, relative_is_that, tail, tail_start):
    """R3. The tail tags NN but is the clause's verb: the head is plural (what
    licenses a base form: "anchors that structure", not "the anchor that
    structure"), WordNet lists the tail as a verb, and the tail is not bound to
    what follows ("notes that Elin's", "shows that ptr.pointee", "fears that
    j(wh)"). The clause-shape filters still read "rules that state officials
    follow" as a content clause."""
    if head_tag not in ("NNS", "NNPS") or tail.lower() not in NOMINALISATION_WN_VERBS:
        return False
    if _REL_BOUND_TAIL_AFTER.match(text, match.end()):
        return False
    return _rel_clause_survives(text, tagging_text, match.start(), match.end(), head, relative_is_that, tail_start, "VBP")


def _subject_relative_base_matches(text):
    """The restrictive that/who detector before the parser check; subject-relative.ts is its twin."""
    return _subject_relative_base(text)[0]


# Patterns _subject_relative_base and the functions after it read, named so the app's build can read them from here.
_REL_HEAD_WORD = re.compile(r"\w+")
_REL_CLOSED_HEAD = re.compile("|".join(word_lists.get_list(_word_lists, "relative_closed_heads")), re.I)
_REL_QUOTED_HEAD = re.compile(r"\w+`\s")
_REL_PREVIOUS_WORD = re.compile(r"\b(\w+)\s*$")
_REL_LICENSING_WORD = re.compile(
    "|".join(word_lists.get_list(_word_lists, "relative_nominal_licensers")),
    re.I,
)
_REL_LICENSING_TAG = re.compile(r"JJ|JJR|JJS|PRP\$|DT")
_REL_LICENSED_HEAD_TAG = re.compile(r"JJ|JJR|JJS|VB|VBD|VBN|VBP|VBZ")
_REL_REPORTED_BY = re.compile(
    r"\b(?:" + "|".join(word_lists.get_list(_word_lists, "relative_reported_by"))
    + r")\s+by\s+(?:(?:" + "|".join(word_lists.get_list(_word_lists, "relative_attribution_determiners"))
    + r")\s+)?$",
    re.I,
)
_REL_THAT_WORD_END = re.compile(r"\bthat\s+\w+$", re.I)
_REL_REPORTED_VERB_AFTER = re.compile(
    r"\s+(?:" + "|".join(word_lists.get_list(_word_lists, "relative_reported_verb_after")) + r")\b",
    re.I,
)
_rel_idea_before_who = word_lists.get_set(_word_lists, "ideas_before_relative_markers")
_rel_marker_pattern = r"\b(" + "|".join(_rel_subject_markers) + r")(?=\s|')"
_rel_marker = re.compile(_rel_marker_pattern, re.I)


@_case_scope
def _subject_relative_base(text):
    """The spans before the parser check, and the joined relatives the parser decides."""
    # Fold ASCII case for B8 tagging without changing source offsets.
    tagging_text = _register_case_source(text.translate(str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")), text)
    found = []
    joined = []
    # R2A reads the previous regex match: whether it was counted, in which
    # sentence, with which relativiser, and the noun it describes.
    last_record = None
    for match in THAT_SUBJECT_RELATIVE_RE.finditer(text):
        prior, record = last_record, {"accepted": False, "sentence_start": None, "rel": None, "head": None, "head_start": match.start(), "match_end": match.end()}
        last_record = record
        relative = _rel_marker.search(match.group())
        if not relative:
            continue
        head = _REL_HEAD_WORD.match(match.group()).group()
        start, sentence = _sentence_around(text, match.start())
        record.update(sentence_start=start, rel=relative.group(1).lower(), head=head)
        if _REL_CLOSED_HEAD.fullmatch(head):
            if _REL_COORDINATOR.fullmatch(head):
                coordinated = _rel_coordinated_span(text, tagging_text, match, relative, prior, start, sentence)
                if coordinated:
                    record.update(accepted=True, head=prior["head"], head_start=coordinated[0])
                    found.append(_RelativeSpan(text, *coordinated))
                else:
                    candidate = _rel_joined_relative(text, tagging_text, match, relative, prior, start, sentence)
                    if candidate:
                        joined.append(candidate)
            continue
        head_tag = _tag_at(tagging_text, match.start()) or ""
        quoted_head = bool(_REL_QUOTED_HEAD.match(match.group()) and "`" in text[max(start, match.start()-40):match.start()])
        previous = _REL_PREVIOUS_WORD.search(text[start:match.start()])
        licensed = previous and not _REL_UNLICENSING_BEFORE.search(text[start:match.start()]) and (_REL_LICENSING_WORD.fullmatch(previous[1]) or
            _REL_LICENSING_TAG.fullmatch((_tag_at(tagging_text, start + previous.start()) or "")))
        if not head_tag.startswith("NN") and not quoted_head and not (licensed and _REL_LICENSED_HEAD_TAG.fullmatch(head_tag)):
            continue
        if _REL_REPORTED_BY.search(text[start:match.start()]) and _REL_THAT_WORD_END.search(match.group()) and _REL_REPORTED_VERB_AFTER.match(text[match.end():]):
            continue
        if head.lower() in REL_COMPLEMENT_HEADS and not (licensed and head_tag.startswith("NN")):
            continue
        if (
            (_REL_IDEA_HEAD.fullmatch(head)
             or (head.lower() in _rel_idea_before_who and relative.group(1).lower() == "who"))
            and _REL_NEGATED_IDEA.search(text[start:match.start()])
        ):
            continue
        if _REL_AGE_HEAD.fullmatch(head) and _REL_AGE_BEFORE.search(text[start:match.start()]):
            continue
        if _REL_CLEFT_OPENING.search(sentence[:match.start()-start]):
            continue
        relative_is_that = relative.group(1).lower() == "that"
        after = match.group()[relative.end():]
        if _REL_CONTRACTED_AFTER.match(after):
            # "Who's Who" is a title, not a clause.
            if not relative_is_that and _REL_WHO_AFTER.match(text[match.end():]):
                continue
            record["accepted"] = True
            found.append(match)
            continue
        record["reached_tail"] = True
        tail = _REL_TAIL_WORD.search(match.group())
        if not tail or _REL_PRONOUN_TAIL.fullmatch(tail.group()):
            continue
        tail_start = match.start() + tail.start()
        verb_tag = _tag_at(tagging_text, tail_start)
        if not _rel_verb_reading(tagging_text, tail.group(), tail_start, verb_tag):
            if verb_tag == "RB":
                extended = _rel_adverb_extension(text, tagging_text, match, head, relative_is_that)
                if extended is not None:
                    record["accepted"] = True
                    found.append(_RelativeSpan(text, match.start(), extended))
            elif verb_tag == "NN" and _rel_noun_predicate(text, tagging_text, match, head, head_tag, relative_is_that, tail.group(), tail_start):
                record["accepted"] = True
                found.append(match)
            continue
        if not _rel_clause_survives(text, tagging_text, match.start(), match.end(), head, relative_is_that, tail_start, verb_tag):
            continue
        record["accepted"] = True
        found.append(match)
    return found, joined


# Object relatives with a noun-phrase subject (B8 parser repair on 2026-10-25). "I distrust words that travel
# brochures teach too quickly" and "The dogs that chase cats bark" have the same
# tags up to the second verb: in the first "brochures" is the subject of "teach"
# and `that` its object; in the second `that` is the subject of "chase". A tag
# shape selects a counted span; a removal needs positive evidence from the
# grammar, and when the structure is unclear the span is kept.
#   1 Selector (the owner's prototype): the tail word is tagged VB/VBP, one to
#     three alphabetic nouns follow, then a finite verb (the second verb) that is
#     not an auxiliary or a contraction stem and that WordNet lists, then, after
#     any adverbs, the clause ends.
#   2 Parse: the ASCII-lowercased sentence, by the parser. When the parser reads the
#     second verb as something other than a verb and WordNet gives that word no
#     common-noun sense (only a name, "Teach"), the noun reading is impossible:
#     the sentence is parsed again with the tags fixed to the selector's reading
#     (the noun run as nouns, the second verb as a verb); kniv takes no given
#     tags, so this re-parse is its own parse of the sentence. Two readings of
#     kniv's are first put back into the shape this decision reads
#     (_that_relative_normalise: a relative word and a later noun both subjects of one
#     relative verb; "that" read as the determiner of a plural subject). The parse must then read the clause as not a subject relative:
#     `that`/`who` is not nsubj/csubj, depends on the second verb as obj, iobj,
#     obl or mark, and that verb has its own nsubj/csubj after the tail word.
#   3 Object condition: an object relative leaves its noun needing a verb outside
#     the clause, so the noun must plainly be that verb's own object. Either
#     WordNet lists the tail word, but never as a verb (positive evidence that no
#     subject-relative reading exists: "multiple"), or all of:
#     - scanning back from the noun over its phrase and prepositions, the first
#       other token is an alphabetic verb (a comma, coordinator, wh-word,
#       punctuation or emoji first: no such verb);
#     - that verb's clause has no subordinating conjunction or wh-word; the parse
#       reads it as a verb (not an auxiliary, copula, adjective or noun); it has
#       its own subject before it, or the parse marks it imperative; and the
#       parse attaches no particle (compound:prt) to it;
#     - WordNet knows the verb. With a preposition between, some sense takes an
#       object or a prepositional phrase. Without one, it is not a linking verb
#       (frames 6, 7), some sense takes an object, no sense takes a clause (26,
#       29, 34, plus "mean" and "insist"), not every object-taking sense is a
#       verb of communication (verb.communication: warrant, signal, email), and,
#       when the second verb could be a bare infinitive, no sense takes one (25);
#     - the parse does not make the noun a subject.
# Whenever the parser is unavailable, still loading or fails, every span is kept
# and nothing is said: B8's output never mentions the parser (owner, 2026-10-25).
# The parser is kniv-v7-tiny-en (knivhost.py), the model the app runs (U29,
# 2026-11-05; UDPipe 1.4 with English GUM 2.5 before). The app runs it on
# onnxruntime-web's WASM build and grade.py on onnxruntime's CPU build: on 1,009
# test sentences 18 parses differ in some field, all near-ties, and on the 156
# samples the two give the same B8 counts.
THAT_RELATIVE_OBJECTLESS_VERBS = frozenset(_THAT_RELATIVE_WORDNET["objectless_verbs"])
THAT_RELATIVE_UNPREPOSITIONAL_VERBS = frozenset(_THAT_RELATIVE_WORDNET["unprepositional_verbs"])
THAT_RELATIVE_LINKING_VERBS = frozenset(_THAT_RELATIVE_WORDNET["linking_verbs"])
THAT_RELATIVE_BARE_INFINITIVE_VERBS = frozenset(_THAT_RELATIVE_WORDNET["bare_infinitive_verbs"])
THAT_RELATIVE_CLAUSE_VERBS = frozenset(_THAT_RELATIVE_WORDNET["clause_verbs"])
THAT_RELATIVE_COMMUNICATION_VERBS = frozenset(_THAT_RELATIVE_WORDNET["communication_verbs"])
THAT_RELATIVE_VERB_EXCEPTION_FORMS = {form: frozenset(bases) for form, bases in _THAT_RELATIVE_VERB_EXCEPTIONS.items()}
# The same pairs as "form<TAB>lemma" strings, for the app (dump_check_data.py exports lists, not maps).
THAT_RELATIVE_VERB_EXCEPTION_PAIRS = tuple(f"{form}\t{base}" for form, bases in _THAT_RELATIVE_VERB_EXCEPTIONS.items() for base in bases)
THAT_RELATIVE_PROPER_ONLY_NOUNS = frozenset(_THAT_RELATIVE_WORDNET["proper_only_nouns"])
THAT_RELATIVE_SUBORDINATORS = frozenset(word_lists.get_list(_word_lists, "object_relative_subordinators"))
THAT_RELATIVE_SUBJECT_PRONOUNS = SUBJECT_PRONOUNS
_THAT_RELATIVE_NOUN_TAGS = frozenset(PENN_NOUN_TAGS)
_THAT_RELATIVE_FIRST_VERB_TAGS = frozenset(("VB", "VBP"))
_THAT_RELATIVE_SECOND_VERB_TAGS = frozenset(("VB", "VBP", "VBZ", "VBD"))
_THAT_RELATIVE_AUXILIARIES = frozenset(FINITE_AUXILIARIES)
_THAT_RELATIVE_COORDINATORS = frozenset(COORDINATORS)
_THAT_RELATIVE_BOUNDARY_PUNCTUATION = frozenset((".", "!", "?", ";", ":", ",", "—", "–", "-", '"', "”", "’", ")", "]", "''", "``"))
_THAT_RELATIVE_FINITE_DETACHMENTS = (("s", ""), ("es", ""), ("es", "e"), ("ies", "y"), ("ed", ""), ("ed", "e"), ("ied", "y"))
_THAT_RELATIVE_VERB_DETACHMENTS = _THAT_RELATIVE_FINITE_DETACHMENTS + (("ing", ""), ("ing", "e"))
_THAT_RELATIVE_NOUN_DETACHMENTS = (("s", ""), ("es", ""), ("ies", "y"))
_THAT_RELATIVE_RELATIVE = re.compile(_rel_marker_pattern, re.I)
_THAT_RELATIVE_SUBJECT_RELATION = re.compile(r"(?:nsubj|csubj)(?::|$)")
_THAT_RELATIVE_OBJECT_RELATION = re.compile(r"(?:obj|iobj|obl)(?::|$)")
_THAT_RELATIVE_PHRASE_TAGS = frozenset(("DT", "PDT", "PRP$", "JJ", "JJR", "JJS", "NN", "NNS", "NNP", "NNPS", "CD", "POS"))
_THAT_RELATIVE_VERB_TAGS = frozenset(PENN_VERB_TAGS)
_THAT_RELATIVE_WH_TAGS = frozenset(("WRB", "WDT", "WP", "WP$"))
_THAT_RELATIVE_CLAUSE_SUBJECT_TAGS = frozenset(("NN", "NNS", "NNP", "NNPS", "PRP", "EX", "CD"))
_THAT_RELATIVE_PREPOSITION_TAGS = frozenset(("IN", "TO", "RP"))
_THAT_RELATIVE_VERB_FEATS = {"VB": "VerbForm=Inf", "VBP": "Mood=Ind|Tense=Pres|VerbForm=Fin", "VBD": "Mood=Ind|Tense=Past|VerbForm=Fin",
                  "VBZ": "Mood=Ind|Number=Sing|Person=3|Tense=Pres|VerbForm=Fin"}
_THAT_RELATIVE_NOUN_FEATS = {"NN": "Number=Sing", "NNS": "Number=Plur", "NNP": "Number=Sing", "NNPS": "Number=Plur"}
_that_relative_grammar_state = None


def _that_relative_load_grammar():
    """("ready", parser, None, re-parser) or ("unavailable", cause). Never raises.

    The parser is kniv-v7-tiny-en through knivhost.py, the model the app runs (U29, 2026-11-05). It takes no
    given tags: the re-parse that UDPipe ran with the tagger off answers with kniv's own parse of the same
    sentence, as the app does (kniv-core.ts)."""
    if os.environ.get("HUMAN_EYES_B8_GRAMMAR", "").lower() == "off":
        return ("unavailable", "turned off by HUMAN_EYES_B8_GRAMMAR=off")
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import knivhost
    except ImportError as error:
        return ("unavailable", f"the parser's runtime is not installed (onnxruntime, tokenizers, numpy): {error}")
    except Exception as error:  # missing or unpinned model files: unavailable, not a crash
        return ("unavailable", f"{type(error).__name__}: {error}")
    return ("ready", ("kniv", knivhost), None, ("kniv-reparse", knivhost))


def that_relative_grammar_status():
    """("ready", None) when the parser is loaded, or ("unavailable", cause). For tests and harnesses only."""
    global _that_relative_grammar_state
    if _that_relative_grammar_state is None:
        _that_relative_grammar_state = _that_relative_load_grammar()
    return (_that_relative_grammar_state[0], None if _that_relative_grammar_state[0] == code_labels.THAT_RELATIVE_STATUS_READY else _that_relative_grammar_state[1])


_KNIV_SENTENCE_OF = {}


def _kniv_forms(conllu):
    return tuple(l.split("\t")[1] for l in conllu.split("\n") if l and not l.startswith("#") and "\t" in l)


def _that_relative_process(pipeline, text):
    kind, host = pipeline
    if kind == "kniv":
        out = host.parse(text); _KNIV_SENTENCE_OF[_kniv_forms(out)] = text; return out
    # The re-parse: kniv's own parse of the sentence whose words the pre-tagged CoNLL-U carries.
    return host.parse(_KNIV_SENTENCE_OF[_kniv_forms(text)])


@lru_cache(maxsize=1024)
def that_relative_grammar_conllu(sentence):
    """The parser's CoNLL-U for one sentence. Call that_relative_grammar_status() first."""
    return _that_relative_process(_that_relative_grammar_state[1], sentence)


@lru_cache(maxsize=256)
def that_relative_grammar_reparse(conllu):
    """The parser's CoNLL-U for pre-tagged CoNLL-U input, its tagger off."""
    return _that_relative_process(_that_relative_grammar_state[3], conllu)


def that_relative_parse_conllu(conllu, sentence):
    """The parser's words, sentence by sentence, each with its offset in `sentence`.
    Raises ValueError when a word does not align with the text."""
    sentences, words = [], []
    for line in conllu.split("\n"):
        if not line:
            if words:
                sentences.append(words)
                words = []
            continue
        if line.startswith("#"):
            continue
        cols = line.split("\t")
        if len(cols) < 8 or not re.fullmatch(r"[0-9]+", cols[0]):
            continue
        words.append({"id": int(cols[0]), "form": cols[1], "upos": cols[3], "feats": cols[5], "head": int(cols[6]) if re.fullmatch(r"[0-9]+", cols[6]) else -1,
                      "deprel": "" if cols[7] == "_" else cols[7]})
    if words:
        sentences.append(words)
    cursor = 0
    for words in sentences:
        for word in words:
            start = sentence.find(word["form"], cursor)
            if start < 0 or sentence[cursor:start].strip():
                raise ValueError(f"source alignment unavailable for token {word['form']}")
            word["start"] = start
            cursor = start + len(word["form"])
    return sentences


def that_relative_pretagged_conllu(conllu, sentence, fixed):
    """`conllu` with the words at the sentence offsets in `fixed` given the tags there ({offset: (upos,
    xpos, feats)}) and every head and relation cleared, for a re-parse. Raises ValueError on misalignment."""
    out, cursor = [], 0
    for line in conllu.split("\n"):
        cols = line.split("\t")
        if len(cols) == 10 and re.fullmatch(r"[0-9]+", cols[0]):
            start = sentence.find(cols[1], cursor)
            if start < 0 or sentence[cursor:start].strip():
                raise ValueError(f"source alignment unavailable for token {cols[1]}")
            cursor = start + len(cols[1])
            if start in fixed:
                cols[3], cols[4], cols[5] = fixed[start]
            cols[6], cols[7] = "_", "_"
            line = "\t".join(cols)
        out.append(line)
    return "\n".join(out)


def _that_relative_detached_forms(word, detachments):
    lower = word.lower()
    forms = {lower}
    for suffix, ending in detachments:
        if lower.endswith(suffix) and len(lower) > len(suffix):
            stem = lower[:-len(suffix)]
            forms.add(stem + ending)
            # A doubled final consonant before -ed/-ing ("stopped", "stopping").
            if suffix in DOUBLING_SUFFIXES and len(stem) > 2 and stem[-1] == stem[-2]:
                forms.add(stem[:-1])
    return lower, forms


def _that_relative_wordnet_verb(word):
    lower = word.lower()
    forms = {lower}
    for suffix, ending in _THAT_RELATIVE_FINITE_DETACHMENTS:
        if lower.endswith(suffix) and len(lower) > len(suffix):
            forms.add(lower[:-len(suffix)] + ending)
    return bool(forms & NOMINALISATION_WN_VERBS) or lower in NOMINALISATION_WN_VERB_EXCEPTIONS


def _that_relative_verb_lemmas(word):
    """The WordNet verb lemmas `word` can be a form of (morphy detachments and verb.exc)."""
    lower, forms = _that_relative_detached_forms(word, _THAT_RELATIVE_VERB_DETACHMENTS)
    return frozenset(form for form in forms if form in NOMINALISATION_WN_VERBS) | THAT_RELATIVE_VERB_EXCEPTION_FORMS.get(lower, frozenset())


def _that_relative_tail_is_not_a_verb(word):
    """Positive evidence that the tail word has no verb reading: WordNet lists it under another part of
    speech and never as a verb ("multiple"). A word WordNet does not know at all is no evidence."""
    lower = word.lower()
    return not _nominalisation_can_be_verb(lower) and (_nominalisation_can_be_noun(lower) or _nominalisation_can_be_adjective(lower) or lower in NOMINALISATION_WN_ADVERBS)


def _that_relative_common_noun(word):
    """Whether WordNet gives `word` a common-noun reading: a noun lemma (after plural detachment, or an
    irregular plural) that is not only a name or an instance."""
    lower, forms = _that_relative_detached_forms(word, _THAT_RELATIVE_NOUN_DETACHMENTS)
    if lower in NOMINALISATION_WN_NOUN_EXCEPTIONS:
        return True
    return any(form in NOMINALISATION_WN_NOUNS and form not in THAT_RELATIVE_PROPER_ONLY_NOUNS for form in forms)


# The punctuation that ends the search back for a verb's subordinator.
_THAT_RELATIVE_CLAUSE_BREAKS = frozenset({",", ";", ":"})

def _that_relative_object_of_verb(tokens, head):
    """The object condition's tagger half, or None when the noun does not follow a verb: the verb's index,
    whether a preposition intervenes, and what the verb's own clause shows."""
    k = head - 1
    preposition = False
    while k >= 0:
        word, tag, _ = tokens[k]
        if tag in _THAT_RELATIVE_PHRASE_TAGS and (word.isalpha() or tag in ("POS", "CD")):
            k -= 1
            continue
        if tag in _THAT_RELATIVE_PREPOSITION_TAGS and word.isalpha() and word.lower() not in THAT_RELATIVE_SUBORDINATORS and word.lower() != "that":
            preposition = True
            k -= 1
            continue
        if tag in _THAT_RELATIVE_VERB_TAGS and word.isalpha():
            subordinate = subject = False
            j = k - 1
            while j >= 0 and tokens[j][0] not in _THAT_RELATIVE_CLAUSE_BREAKS:
                if tokens[j][0].lower() in THAT_RELATIVE_SUBORDINATORS or tokens[j][1] in _THAT_RELATIVE_WH_TAGS:
                    subordinate = True
                # The case-folded "i" tags JJ; it is the pronoun (as _REL_UNLICENSING_BEFORE reads it).
                if (tokens[j][1] in _THAT_RELATIVE_CLAUSE_SUBJECT_TAGS and (tokens[j][0].isalpha() or tokens[j][1] == "CD")) or tokens[j][0] in THAT_RELATIVE_SUBJECT_PRONOUNS:
                    subject = True
                j -= 1
            return k, preposition, subordinate, subject
        return None
    return None


def _that_relative_object_relative_candidate(text, tagging_text, match, locate=None):
    """The tag shape on a counted span, as the parser needs it, or None."""
    tail = _REL_TAIL_WORD.search(match.group())
    if tail is None:
        return None
    sentence_start, sentence = (locate or _sentence_locator(tagging_text))(match.start())
    tokens = _tag_sentence(sentence)
    tail_start = match.start() + tail.start()
    index = next((i for i, (word, _, offset) in enumerate(tokens)
                  if offset is not None and sentence_start + offset == tail_start
                  and sentence_start + offset + len(word) == match.end()), -1)
    if index < 0 or tokens[index][1] not in _THAT_RELATIVE_FIRST_VERB_TAGS:
        return None
    relatives = list(_THAT_RELATIVE_RELATIVE.finditer(text, max(match.start(), sentence_start), tail_start))
    if not relatives:
        return None
    position = index + 1
    nouns = []
    while position < len(tokens) and len(nouns) < 3 and tokens[position][1] in _THAT_RELATIVE_NOUN_TAGS and tokens[position][0].isalpha():
        nouns.append(position)
        position += 1
    if not nouns or position >= len(tokens):
        return None
    verb, verb_tag, verb_offset = tokens[position]
    if verb_tag not in _THAT_RELATIVE_SECOND_VERB_TAGS or not verb.isalpha() or verb.lower() in _THAT_RELATIVE_AUXILIARIES or verb_offset is None:
        return None
    verb_start = sentence_start + verb_offset
    if text[verb_start + len(verb):verb_start + len(verb) + 1] in ("'", "’") or not _that_relative_wordnet_verb(verb):
        return None
    after = position + 1
    while after < len(tokens) and tokens[after][1] == "RB":
        after += 1
    if after < len(tokens) and tokens[after][0] not in _THAT_RELATIVE_BOUNDARY_PUNCTUATION and tokens[after][0].lower() not in _THAT_RELATIVE_COORDINATORS:
        return None
    head = next((i for i, (_, _, offset) in enumerate(tokens) if offset is not None and sentence_start + offset == match.start()), None)
    found = _that_relative_object_of_verb(tokens, head) if head is not None else None
    governing = None
    if found is not None:
        k, preposition, subordinate, subject = found
        lemmas = _that_relative_verb_lemmas(tokens[k][0])
        governing = {"word": tokens[k][0], "start": sentence_start + tokens[k][2], "through_preposition": preposition,
                     "subordinate_clause": subordinate, "has_subject": subject, "in_wordnet": bool(lemmas),
                     "takes_object": any(lemma not in THAT_RELATIVE_OBJECTLESS_VERBS for lemma in lemmas),
                     "takes_object_or_phrase": any(lemma not in THAT_RELATIVE_UNPREPOSITIONAL_VERBS for lemma in lemmas),
                     "linking": bool(lemmas & THAT_RELATIVE_LINKING_VERBS), "bare_infinitive": bool(lemmas & THAT_RELATIVE_BARE_INFINITIVE_VERBS),
                     "takes_clause": bool(lemmas & THAT_RELATIVE_CLAUSE_VERBS),
                     "communication": bool(lemmas) and lemmas <= THAT_RELATIVE_COMMUNICATION_VERBS}
    return {"sentence_start": sentence_start, "sentence": sentence, "relative_start": relatives[-1].start(),
            "head_start": match.start(), "tail_start": tail_start, "verb_start": verb_start, "verb_tag": verb_tag,
            "verb_is_common_noun": _that_relative_common_noun(verb), "verb_is_base_form": verb.lower() in _that_relative_verb_lemmas(verb),
            "noun_run": [[sentence_start + tokens[i][2], tokens[i][1]] for i in nouns],
            "tail_is_not_a_verb": _that_relative_tail_is_not_a_verb(tokens[index][0]), "governing_verb": governing}


def _that_relative_object_evidence(candidate, words, offset):
    """The object condition: None when it holds, else the reason the span is kept."""
    if candidate["tail_is_not_a_verb"]:
        return None
    governing = candidate["governing_verb"]
    if governing is None:
        return "noun_not_after_a_verb"
    if governing["subordinate_clause"]:
        return "verb_in_a_subordinate_clause"
    parsed_verb = next((word for word in words if word["start"] + offset == governing["start"]), None)
    if parsed_verb is None or parsed_verb["upos"] != "VERB":
        return "verb_not_read_as_a_verb"
    # An imperative's subject is understood ("Avoid words that …"); the parse marks it Mood=Imp.
    if not governing["has_subject"] and "Mood=Imp" not in parsed_verb["feats"].split("|"):
        return "verb_without_its_own_subject"
    following = next((word for word in words if word["id"] == parsed_verb["id"] + 1), None)
    if following is not None and following["head"] == parsed_verb["id"] and following["deprel"] == "compound:prt":
        return "verb_with_a_particle"
    if not governing["in_wordnet"]:
        return "verb_not_in_wordnet"
    if governing["through_preposition"]:
        if not governing["takes_object_or_phrase"]:
            return "verb_takes_no_object"
    else:
        if governing["linking"]:
            return "linking_verb"
        if not governing["takes_object"]:
            return "verb_takes_no_object"
        if governing["takes_clause"]:
            return "verb_takes_a_clause"
        if governing["communication"]:
            return "communication_verb"
        if governing["bare_infinitive"] and candidate["verb_is_base_form"]:
            return "verb_takes_an_infinitive"
    noun = next((word for word in words if word["start"] + offset == candidate["head_start"]), None)
    if noun is not None and _THAT_RELATIVE_SUBJECT_RELATION.match(noun["deprel"]):
        return "parse_makes_noun_a_subject"
    return None



_that_relative_subject_markers = word_lists.get_set(_word_lists, "object_relative_subject_markers")


def _that_relative_normalise(parsed):
    """Parse readings of an object relative put back into the shape the decision reads (as the app's
    normaliseObjectRelatives): "that"/"which" and a later noun both subjects of one relative verb make the
    relative word the verb's object; "that" read as the determiner of a plural noun that is a relative verb's
    subject is that verb's object (a determiner "that" cannot go with a plural)."""
    for words in parsed:
        for rel in words:
            lower = rel["form"].lower()
            if lower in _that_relative_subject_markers and _THAT_RELATIVE_SUBJECT_RELATION.match(rel["deprel"]):
                verb = next((w for w in words if w["id"] == rel["head"]), None)
                if verb and verb["deprel"].startswith("acl:relcl") and any(w["head"] == verb["id"] and w["id"] != rel["id"] and w["start"] > rel["start"]
                        and _THAT_RELATIVE_SUBJECT_RELATION.match(w["deprel"]) and w["upos"] in NOMINAL_UPOS for w in words):
                    rel["deprel"] = "obj"
            if lower == "that" and rel["deprel"] == "det":
                noun = next((w for w in words if w["id"] == rel["head"]), None)
                verb = noun and next((w for w in words if w["id"] == noun["head"]), None)
                if noun and verb and "Number=Plur" in noun["feats"] and _THAT_RELATIVE_SUBJECT_RELATION.match(noun["deprel"]) and verb["deprel"].startswith("acl:relcl") and noun["start"] > rel["start"]:
                    rel["head"] = verb["id"]; rel["deprel"] = "obj"
    return parsed

def _that_relative_resolve(parsed, candidate):
    """remove/retain for one candidate on its sentence's parse."""
    offset = candidate["sentence_start"]
    for words in parsed:
        relative = next((word for word in words if word["start"] + offset == candidate["relative_start"]
                         and word["form"].lower() in _rel_subject_markers), None)
        if relative is None:
            continue
        predicate = next((word for word in words if word["id"] == relative["head"]), None)
        if predicate is None:
            return {"decision": "retain", "reason": "missing_predicate", "relative_relation": relative["deprel"]}
        subjects = [word for word in words if word["head"] == predicate["id"] and _THAT_RELATIVE_SUBJECT_RELATION.match(word["deprel"]) and word["id"] != relative["id"]]
        evidence = {"relative_relation": relative["deprel"],
                    "predicate": {"word": predicate["form"], "start": predicate["start"] + offset, "relation": predicate["deprel"]},
                    "other_subjects": [{"word": word["form"], "start": word["start"] + offset, "relation": word["deprel"]} for word in subjects]}
        if _THAT_RELATIVE_SUBJECT_RELATION.match(relative["deprel"]):
            return {"decision": "retain", "reason": "conflicting_subject_evidence" if subjects else "relative_word_is_subject", **evidence}
        later_predicate = predicate["start"] + offset == candidate["verb_start"]
        local_subject = any(candidate["tail_start"] <= word["start"] + offset < predicate["start"] + offset for word in subjects)
        if later_predicate and local_subject and (_THAT_RELATIVE_OBJECT_RELATION.match(relative["deprel"]) or relative["deprel"] == "mark"):
            unclear = _that_relative_object_evidence(candidate, words, offset)
            if unclear is not None:
                return {"decision": "retain", "reason": unclear, **evidence}
            return {"decision": "remove", "reason": "object_relative", **evidence}
        return {"decision": "retain", "reason": "no_decisive_alternative_reading", **evidence}
    return {"decision": "retain", "reason": "relative_word_not_aligned"}


def _that_relative_verb_reading_needed(parsed, candidate):
    """Whether the parse reads the second verb as a non-verb that WordNet does not allow as a common noun."""
    word = next((w for words in parsed for w in words if w["start"] + candidate["sentence_start"] == candidate["verb_start"]), None)
    return word is not None and word["upos"] not in ("VERB", "AUX") and not candidate["verb_is_common_noun"]


def _that_relative_decide(candidate):
    """The decision fields for one candidate; any failure keeps the span (as the app)."""
    status, cause = that_relative_grammar_status()
    if status != "ready":
        return {"decision": "retain", "reason": "grammar_unavailable", "detail": cause}
    sentence, offset = candidate["sentence"], candidate["sentence_start"]
    try:
        conllu = that_relative_grammar_conllu(sentence)
    except Exception as error:
        return {"decision": "retain", "reason": "parse_failed", "detail": f"{type(error).__name__}: {error}"}
    unaligned = lambda error: {"decision": "retain", "reason": "parse_or_alignment_unavailable", "detail": f"{type(error).__name__}: {error}"}
    try:
        parsed = _that_relative_normalise(that_relative_parse_conllu(conllu, sentence))
        if not _that_relative_verb_reading_needed(parsed, candidate):
            return {**_that_relative_resolve(parsed, candidate), "verb_reading": "parser"}
        fixed = {start - offset: ("PROPN" if tag.startswith("NNP") else "NOUN", tag, _THAT_RELATIVE_NOUN_FEATS[tag]) for start, tag in candidate["noun_run"]}
        fixed[candidate["verb_start"] - offset] = ("VERB", candidate["verb_tag"], _THAT_RELATIVE_VERB_FEATS[candidate["verb_tag"]])
        pretagged = that_relative_pretagged_conllu(conllu, sentence, fixed)
    except Exception as error:
        return unaligned(error)
    try:
        reparsed_conllu = that_relative_grammar_reparse(pretagged)
    except Exception as error:
        return {"decision": "retain", "reason": "parse_failed", "detail": f"{type(error).__name__}: {error}"}
    try:
        return {**_that_relative_resolve(_that_relative_normalise(that_relative_parse_conllu(reparsed_conllu, sentence)), candidate), "verb_reading": "re-parsed"}
    except Exception as error:
        return unaligned(error)


def _that_relative_joined_subject(tagging_text, candidate):
    """Whether the parse makes a joined relative's `that`/`who` the subject of its clause."""
    if that_relative_grammar_status()[0] != code_labels.THAT_RELATIVE_STATUS_READY:
        return False
    sentence_start, sentence = _sentence_around(tagging_text, candidate["relative_start"])
    try:
        parsed = _that_relative_normalise(that_relative_parse_conllu(that_relative_grammar_conllu(sentence), sentence))
    except Exception:  # a failed parse or alignment adds nothing
        return False
    word = next((w for words in parsed for w in words if w["start"] + sentence_start == candidate["relative_start"] and w["form"] in _rel_subject_markers), None)
    return word is not None and word["deprel"] in ("nsubj", "nsubj:pass")


@_case_scope
def subject_relative_resolution(text):
    """The counted spans and, for each span the parser was asked about, its decision (for tests and
    harnesses; never part of a check's output)."""
    tagging_text = _register_case_source(text.translate(str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")), text)
    found, joined = _subject_relative_base(text)
    kept, decisions = [], []
    locate = _sentence_locator(tagging_text)
    for match in found:
        candidate = _that_relative_object_relative_candidate(text, tagging_text, match, locate)
        if candidate is None:
            kept.append(match)
            continue
        record = {"span": (match.start(), match.end()), "text": match.group(), **candidate, **_that_relative_decide(candidate)}
        decisions.append(record)
        if record["decision"] != code_labels.THAT_RELATIVE_DECISION_REMOVE:
            kept.append(match)
    added = [_RelativeSpan(text, candidate["start"], candidate["end"]) for candidate in joined if _that_relative_joined_subject(tagging_text, candidate)]
    if added:
        kept = sorted(kept + added, key=lambda span: span.end())
    return {"spans": kept, "decisions": decisions}


def subject_relative_matches(text):
    """Reconstructed restrictive that/who detector; subject-relative.ts is its twin."""
    return subject_relative_resolution(text)["spans"]


def relative_spans(text):
    """Detector relative_spans: each subject-position restrictive relative clause, front matter skipped."""
    return front_matter_spans(text, lambda source: [match.span() for match in subject_relative_matches(source)])


def _participial_reading(source):
    """B9's direct finds in `source`, with each one's branch, read once per test run."""
    def read():
        branches = []
        return _participial_clause_spans(source, branches), branches
    return _once(("participial clauses", source), read)


def _participial_branch_spans(text, branch):
    """B9's direct finds of one branch, front matter skipped; each span names its branch."""
    def extents(source):
        direct, branches = _participial_reading(source)
        return [(start, end) for (_, start, end), found in zip(direct, branches) if found == branch]
    return [{**span, "branch": branch} for span in front_matter_spans(text, extents)]


def participial_initial_spans(text):
    """Detector participial_initial_spans: each sentence-initial participial clause head."""
    return _participial_branch_spans(text, "initial")


def participial_medial_spans(text):
    """Detector participial_medial_spans: each participial clause head after a comma or semicolon."""
    return _participial_branch_spans(text, "medial")


def participial_subordinate_spans(text):
    """Detector participial_subordinate_spans: each participial clause head after a subordinator."""
    return _participial_branch_spans(text, "subordinate")


def _participial_count(text):
    """B9's count: its direct finds, and any found only once the text's ASCII case is reversed
    (`_case_invariant_participial_clause_spans`), front matter skipped."""
    source = strip_front_matter(text)
    return len(_once(("participial clauses, case-invariant", source),
                     lambda: _case_invariant_participial_clause_spans(source, _participial_reading(source)[0])))


def decide_participial_clause_rate(evidence, text):
    """Test no-participial-clause-rate: `_rate_gate` on the count of the three detectors' finds and
    of any clause found only in the case-reversed text. The detectors give the direct reading;
    the verdict does not change with letter case (ruling of 30 September 2026)."""
    return _rate_gate("no-participial-clause-rate", _participial_count(text),
                      len(strip_front_matter(text).split()))["fired"]


# Irregular past participles, for the passive head (verb-forms.json). Regular participles are
# recognised by their -ed ending, so only the irregular forms need listing.
IRREGULAR_PARTICIPLES = frozenset(participle for family in _VERB_FORMS for participle in family["participles"])
# Each participle with its family's base and simple past, for the app's passive Rewrite (dump_check_data.py).
VERB_FORM_ROWS = tuple(sorted((participle, family["base"], family["past"]) for family in _VERB_FORMS for participle in family["participles"]))

# Contracted negatives are the same be-form ("weren't checked" is "were not checked"; Q-U29-3, 2026-10-29, option a).
NEGATED_BE_FORMS = frozenset({f"{form}n't" for form in FINITE_BE_PLAIN})
BE_FORMS = frozenset(word_lists.get_list(_word_lists, "unnegated_be_forms")) | NEGATED_BE_FORMS

# Deverbal adjectives that follow a be-form without forming a passive: "the
# model is based on the data", "she is interested in the outcome".
#
# Provenance: implements the standard distinction between verbal passives and
# adjectival (stative) passives (Wasow 1977; Levin & Rappaport 1986,
# Linguistic Inquiry 17; Quirk et al. 1985, the "passive gradient";
# Huddleston & Pullum 2002: 1436-1440, which give the diagnostics). Biber et
# al. (1999) classify forms such as "concerned", "interested", and "worried"
# as participial adjectives and count only verbal passives, keeping this
# check aligned with the Biber-derived rate thresholds used elsewhere in this
# grader. Membership follows the -ed adjective lists in the Collins COBUILD
# English Grammar (paragraphs 2.77-2.93), which carry 20 of these words, plus
# participles fitting Quirk et al.'s "semi-passive" category. Excluding fixed
# adjectival participles by word list is the same mechanism used by PassivePy
# (Sepehri, Mirshafiee & Markowitz 2022, Journal of Consumer Psychology),
# which shares "based", "involved", and "complicated" with this list.
# 2026-08-23: "needed", "wanted", "called" removed (no source supports them
# and they suppress real passives); COBUILD- and PassivePy-attested members
# added.
# 2026-09-17 (Mae): the list is generated, not typed. build_passive_states.py
# keeps the published seed above and lets the hand-annotated UD English Web
# Treebank arbitrate: a seed word the treebank tags as a passive verb at least
# three times and twice as often as a state is dropped ("used", "supposed",
# "filled"); a word it tags as a state that often is added ("gone", "stuck",
# "impressed"). "based" and "known" stay on the catalogue's own promise in
# B10's when_to_keep text. The counts are in passive-states.json.
# 2026-10-28 (owner's decision, U11.D1): "unmanned" is on this list as well as in UN_VERB_PARTICIPLES; the
# treebank shows it as a state (build_passive_states.py ADDED_BY_DECISION). A word on this list is still a passive
# when a by-phrase naming a doer follows it, with nothing but adverbs between ("She was impressed by her
# teaching"; not "She was focused on the exam", nor "She was interested in a book by Tolstoy", where the
# by-phrase belongs to the book): _by_names_doer below.
# Read the states that build_passive_states.py writes to passive-states.json.
PASSIVE_ADJECTIVE_EXCLUSIONS = frozenset(
    json.loads(Path(__file__).with_name("passive-states.json").read_text(encoding="utf-8"))["states"]
)

# Owner's decision of 2026-10-28 (B10, U11.D1): a word on the state list is still a passive when a
# by-phrase naming a doer follows it in its clause. The test is the B10 rewrite's isDoer rule (approved 2026-09-17): the phrase
# after "by" is the doer unless it is a means, an amount, a time or a place. Read here with the skill's
# tagger instead of compromise's: a means is a bare singular noun ("by hand", "by post") or one of the
# fixed phrases below; an amount or a time is a figure after "by" ("by 1900", "by 5 percent"), a time
# noun or a day or month name; a doer is an object pronoun or a quantifier ("by them", "by everyone"),
# a name, a phrase opened by a determiner, possessive or count word ("by the gang", "by two clerks"), or a
# plural ("by volunteers").
# The rewrite's verb-keyed rules (an amount after "raised by", a place after "parked by") are not read:
# no word on the state list has a base among those verbs.
PASSIVE_BY_MEANS_PHRASES = frozenset(word_lists.get_list(_word_lists, "passive_by_means_phrases"))
# The day and month names, lower case, in calendar order.
WEEKDAY_NAMES = tuple(word_lists.get_list(_word_lists, "weekday_names"))
MONTH_NAMES = tuple(word_lists.get_list(_word_lists, "month_names"))
PASSIVE_BY_TIME_NOUNS = frozenset(word_lists.get_list(_word_lists, "passive_by_time_nouns")).union(WEEKDAY_NAMES, MONTH_NAMES)
PASSIVE_BY_DOER_OPENERS = ARTICLES_AND_POSSESSIVES | DEMONSTRATIVES | frozenset(
    word_lists.get_list(_word_lists, "passive_agent_quantifiers")
)
PASSIVE_BY_OBJECT_PRONOUNS = frozenset(word_lists.get_list(_word_lists, "passive_agent_pronouns"))
# A pronoun or quantifier standing for the doer ("by everyone", "by many"): the rewrite's QUANTIFIER_DOERS.
PASSIVE_BY_QUANTIFIER_DOERS = frozenset(word_lists.get_list(_word_lists, "passive_quantifier_agents"))
PASSIVE_BY_IRREGULAR_PLURALS = frozenset(word_lists.get_list(_word_lists, "passive_agent_irregular_plurals"))
# The words a by-phrase may hold: a determiner, possessive, modifier, noun, count word or object pronoun.
PASSIVE_BY_PHRASE_TAGS = frozenset({"DT", "PDT", "PRP", "PRP$", "JJ", "JJR", "JJS", "NN", "NNS", "NNP", "NNPS", "CD", "POS"})
# How far after the participle "by" may stand, across adverbs only ("is entirely determined by"), and how long its phrase may run.
PASSIVE_BY_REACH = 8
# The tags that may stand between the participle and its "by": adverbs. A preposition ends the scan.
PASSIVE_BY_GAP_TAGS = frozenset(PENN_ADVERB_TAGS)
PASSIVE_BY_PHRASE_WORDS = 6
_PASSIVE_BY_FIGURE_RE = re.compile(r"[0-9$£€%]")

# "never" and "ever" are read as adverbs here whatever the tagger says of them (U29 review, 2026-10-29: "was never
# really closed by" was missed, against the owner's rule that any adverb may sit before the participle).
PASSIVE_INTERVENING = frozenset(word_lists.get_list(_word_lists, "passive_intervening_words"))
# A coordinator joining two gap words ("quickly and quietly closed") sits in the gap with them.
PASSIVE_GAP_JOINERS = frozenset(LIKE_ITEM_COORDINATORS)
# Mae, 2026-09-17: between the be-form and the participle any adverb may sit
# ("was never closed", "is now said", "were later approved"); the tagger
# decides what is an adverb, so there is no list of them. A degree word marks
# a state, not a passive ("was very offended", "was so spoiled"). Measured on
# the UD English Web Treebank (1,599 passives): 1,353 caught before, 1,400
# after, false marks 84 before, 85 after (B10 doer review on 2026-09-17).
PASSIVE_DEGREE_WORDS = frozenset(word_lists.get_list(_word_lists, "passive_degree_words"))

# Owner's decision of 2026-10-31 ("exclude it from being detected"): a participle with the partner word that makes it
# describe a state is not a passive ("is made of brick", "is located in a valley", "is equipped to handle"); the
# Cambridge Grammar of the English Language (Huddleston and Pullum 2002) calls these adjectival passives. Read only with
# the pair straight after the participle, no "being" or "been" in the be-form, and no modal or "to" before it (an event
# reading: "can be filled with water", "has been designed for"). Measured on 796 hand-read flagged passives: 51
# excluded, 49 of them states (state passive review on 2026-10-29).
PASSIVE_EVENT_LEADS = frozenset(word_lists.get_list(_word_lists, "passive_event_leads"))
PASSIVE_STATE_COMPLEMENTS = frozenset(word_lists.get_list(_word_lists, "passive_state_complements"))

# A hyphen joins two words into one; a doubled hyphen is a dash between two words ("we were sixteen--confused me").
_PASSIVE_WORD_RE = re.compile(r"[A-Za-z][A-Za-z'’]*(?:-[A-Za-z'’]+)*")


def _tag_at(text, offset):
    """The Treebank tag of the token starting at `offset`, or None."""
    sentence_start, sentence = _sentence_around(text, offset)
    at = offset - sentence_start
    for _, tag, token_offset in _tag_sentence(sentence):
        if token_offset == at:
            return tag
    return None


def _passive_gap_word(text, match):
    """Whether the word may sit between the be-form and the participle: a listed
    joiner, an -ly word, a degree word, or anything the tagger calls an adverb."""
    word = match.group(0).lower()
    if word in PASSIVE_INTERVENING or word.endswith("ly") or word in PASSIVE_DEGREE_WORDS:
        return True
    # An irregular participle the tagger misreads as an adverb ("was outdone") is the participle, not a gap.
    return _tag_at(text, match.start()) == "RB" and not (word in IRREGULAR_PARTICIPLES or _PARTICIPLE_PREFIX_RE.match(word) or word in UN_VERB_PARTICIPLES)


# Mae, 2026-09-17 (U25.D2): B10's construction is a be-form with a past
# participle in any order English gives it. Three orders, one contract:
#   canonical      subject + be + participle       "the cover was designed"
#   inverted       be + subject + participle       "was the cover designed?",
#                  after a question word or an opener that forces the flip
#                  ("not only", "nor", "never", "only then", "rarely")
#   fronted        participle + be + subject       "attached is the file"
# A state after "be" (the list above, or a degree word before the participle)
# is a copula with an adjective in every order, not a passive.
INVERSION_OPENERS = frozenset(word_lists.get_list(_word_lists, "passive_inversion_openers"))
# Openers that carry a phrase before the be-form: "Only after the war was ...", "Not until 1990 was ...",
# "Under no circumstances was ...", "No sooner had ..." (the be-form form of it), "At no time was ...".
INVERSION_OPENING_PAIRS = frozenset(word_lists.get_list(_word_lists, "passive_inversion_phrases"))
FINITE_BE = frozenset(word_lists.get_list(_word_lists, "unnegated_finite_be")) | NEGATED_BE_FORMS
# Place words a fronted participle carries before its be-form ("attached below is", "enclosed herewith are").
FRONTED_PLACE_WORDS = frozenset(word_lists.get_list(_word_lists, "passive_fronted_place_words"))
SUBJECT_MODIFIER_TAGS = frozenset({"JJ", "JJR", "JJS", "VBN", "VBG", "CC", "CD", "RB"})
# In the order the catalogue's line shows them.
QUESTION_WORDS = tuple(word_lists.get_list(_word_lists, "direct_question_words"))
PASSIVE_CLAUSE_JOINERS = frozenset(word_lists.get_list(_word_lists, "passive_clause_joiners"))
# A subordinator the tagger files as a preposition; it opens a clause, never a subject phrase.
SUBORDINATING_WORDS = frozenset(word_lists.get_list(_word_lists, "subordinate_clause_openers"))
NOMINAL_TAGS = frozenset({"DT", "PRP", "PRP$", "NN", "NNS", "NNP", "NNPS", "CD", "EX", "POS", "WP"})
SUBJECT_RUN_TAGS = NOMINAL_TAGS | frozenset({"JJ", "JJR", "JJS", "RB", "RBR", "RBS", "IN", "TO"})
# What can follow a participle-shaped word inside a subject phrase and make it a modifier rather than the verb.
# A name after it is its complement ("is the city called Miramar"), so a proper noun does not continue the subject.
SUBJECT_CONTINUING_TAGS = frozenset({"DT", "PRP$", "JJ", "JJR", "JJS", "NN", "NNS", "CD", "POS"})
# Reading one noun phrase: a head completes it, a preposition or possessive after the head opens a phrase
# attached to it, and a determiner or pronoun after a complete head starts a second phrase.
PHRASE_HEAD_TAGS = frozenset({"NN", "NNS", "NNP", "NNPS", "PRP", "CD", "EX"})
PHRASE_REOPENING_TAGS = frozenset({"IN", "TO", "POS"})
PHRASE_RESTART_TAGS = frozenset({"DT", "PRP", "EX"})
# A pronoun, determiner or wh-word between a question word and the be-form.
QUESTION_PHRASE_STOP_TAGS = frozenset({"PRP", "PRP$", "DT", "EX", "WP", "WDT", "WRB"})
# The word straight after a fronted participle: a preposition or adverb.
FRONTED_SECOND_WORD_TAGS = frozenset({"IN", "TO", "RB"})
# A word that ends a fronted participle's run before its be-form.
FRONTED_STOP_TAGS = frozenset({"WDT", "WP", "WRB", "MD", "CC"})


_PARTICIPLE_PREFIX_RE = re.compile(
    r"^(?:" + "|".join(re.escape(p) for p in word_lists.get_list(_word_lists, "participle_derivational_prefixes")) + r")([a-z]{3,})$"
)
# Mae, 2026-09-17 (U25.D2): "un-" decides nothing by itself. Where a verb spelt with it exists ("uncovered",
# "unlocked", "undone", and "unified", "united", whose "un" is no prefix) the word is a participle; where it
# negates a participial adjective ("unknown", "undecided", "unemployed") there is no verb and the word is a
# state. Read the participles that build_un_verbs.py writes to un-verbs.json from WordNet 3.0 and a supplement.
# A word whose stem is on the state list above ("unarmed",
# "uninterested") stays a state; "unmanned" is on that list itself (2026-10-28), so it is a state unless a
# by-phrase naming a doer follows it.
UN_VERB_PARTICIPLES = frozenset(
    json.loads(Path(__file__).with_name("un-verbs.json").read_text(encoding="utf-8"))["participles"]
)

# Words a prefix and an irregular participle happen to spell: "pre" + "sent", "out" + "come".
PREFIX_LOOKALIKES = frozenset(word_lists.get_list(_word_lists, "participle_prefix_lookalikes"))


def _is_participle(word):
    """A listed irregular participle, one carrying a prefix ("rebuilt", "overtaken"), a regular -ed form, or
    an "un-" word that is the participle of a verb ("uncovered", "undone"; not "unknown")."""
    if word.startswith("un") and not word.startswith("under"):
        return word in UN_VERB_PARTICIPLES and word[2:] not in PASSIVE_ADJECTIVE_EXCLUSIONS
    if word in IRREGULAR_PARTICIPLES or (word.endswith("ed") and len(word) > 3):
        return True
    prefixed = _PARTICIPLE_PREFIX_RE.match(word)
    return prefixed is not None and prefixed.group(1) in IRREGULAR_PARTICIPLES and word not in PREFIX_LOOKALIKES


# Named so the app's build can read it from here.
_PLAIN_GAP = re.compile(r"[\w\s'’-]*")


def _plain_gap(text, start, end):
    """Nothing but letters, spaces, apostrophes and hyphens between two words."""
    return _PLAIN_GAP.fullmatch(text[start:end]) is not None


def _sentence_prefix(text, words, index):
    """The words of the sentence before words[index]."""
    sentence_start, _ = _sentence_around(text, words[index].start())
    return [w for w in words[:index] if w.start() >= sentence_start]


_CLAUSE_BREAK_RE = re.compile(r"[,;:—–(\[\"“‘']|--")
_ASIDE_OPEN_RE = re.compile(r"—|–|--|\(")
_ASIDE_CLOSE_RE = re.compile(r"—|–|--|\)")
_CLOSED_ASIDE_RE = re.compile(r"\([^()]*\)|--[^-]*--|—[^—]*—|–[^–]*–")
# Prepositions and adverbs that open a discourse adjunct a fronted participle may follow without a comma
# ("further to your call attached is", "per our conversation attached are"); a place preposition ("among
# the weapons intercepted were") lets the participle modify the noun instead, so it is not among them.
FRONTED_ADJUNCT_OPENERS = frozenset(word_lists.get_list(_word_lists, "passive_fronted_adjunct_openers"))


def _clause_break(text, start, end):
    """Whether the text between two words breaks the clause: a comma, colon, semicolon, dash or bracket.
    A closed aside inside the gap ("( 1525 - 1594 )") and a lone closing bracket are not breaks."""
    gap = _CLOSED_ASIDE_RE.sub(" ", text[start:end])
    return _CLAUSE_BREAK_RE.search(gap) is not None


def _one_phrase(text, words, start, end):
    """Whether words[start:end] read as at most one noun phrase with its modifiers and attached
    prepositional phrases: no verb, no be-form, no clause break, and no second determiner or pronoun
    after a head noun ("what hospital", "how many times", "further to your call"; not "in which case,
    the only cost")."""
    head_done = False
    for j in range(start, end):
        word = words[j].group(0).lower()
        tag = _tag_at(text, words[j].start()) or ""
        if j > start and _clause_break(text, words[j - 1].end(), words[j].start()):
            return False
        if tag.startswith("VB") or word in BE_FORMS or tag in {"MD", "CC"} or (tag == "IN" and word in SUBORDINATING_WORDS):
            return False
        if head_done and tag in PHRASE_RESTART_TAGS:
            return False
        if tag in PHRASE_HEAD_TAGS:
            head_done = True
        elif tag in PHRASE_REOPENING_TAGS:
            head_done = False
    return True


def _inversion_prefix(text, words, index):
    """Whether what precedes the be-form forces the subject after it: a clause start (a yes/no question
    opening the sentence, or after a comma, a colon or a joiner in a sentence that ends in a question
    mark), a question phrase ("why", "what hospital", "how often", anywhere in the sentence), an opener
    closing the prefix ("not only", "nor", "never", "rarely") or one that carries a phrase from the
    clause start ("only after the war", "not until 1990", "under no circumstances")."""
    prefix = _sentence_prefix(text, words, index)
    if not prefix:
        return True
    sentence_start, sentence = _sentence_around(text, words[index].start())
    if all(w.group(0).lower() in PASSIVE_CLAUSE_JOINERS for w in prefix):
        return True
    if _clause_break(text, prefix[-1].end(), words[index].start()):
        return "?" in sentence[words[index].start() - sentence_start:]
    if prefix[-1].group(0).lower() in INVERSION_OPENERS:
        return True
    # The nearest question word, with at most one noun phrase between it and the be-form and no pronoun or
    # determiner in it ("what hospital was", "how many times was"; not "where you are", "why the road was"),
    # and not itself after another question word or a subordinator ("when what was a problem turned").
    for k in range(len(prefix) - 1, -1, -1):
        if prefix[k].group(0).lower() in QUESTION_WORDS:
            before = prefix[k - 1].group(0).lower() if k > 0 else ""
            if before in QUESTION_WORDS or before in SUBORDINATING_WORDS:
                return False
            phrase = words[index - len(prefix) + k + 1:index]
            if any((_tag_at(text, w.start()) or "") in QUESTION_PHRASE_STOP_TAGS for w in phrase):
                return False
            return _one_phrase(text, words, index - len(prefix) + k + 1, index)
    # A phrase opener at the clause start: back to the sentence start, a clause break or a joiner.
    k = len(prefix) - 1
    while k > 0 and not _clause_break(text, prefix[k - 1].end(), prefix[k].start()) and prefix[k - 1].group(0).lower() not in PASSIVE_CLAUSE_JOINERS:
        k -= 1
    clause = [w.group(0).lower() for w in prefix[k:]]
    if clause[0] in INVERSION_OPENING_PAIRS or " ".join(clause[:2]) in INVERSION_OPENING_PAIRS:
        opener_words = 1 if clause[0] in INVERSION_OPENING_PAIRS else 2
        return _one_phrase(text, words, index - len(prefix) + k + opener_words, index)
    return False


def _inverted_passive(text, words, index):
    """be + subject + participle: the index of the participle, or None."""
    if words[index].group(0).lower() not in FINITE_BE or not _inversion_prefix(text, words, index):
        return None
    nominal = False
    head_done = False
    j = index + 1
    # "Is there cost to this?": existential "there" is no passive's subject (round 34).
    if index + 1 < len(words) and words[index + 1].group(0).lower() == "there":
        return None
    while j < len(words):
        word = words[j].group(0).lower()
        tag = _tag_at(text, words[j].start()) or ""
        if not _plain_gap(text, words[j - 1].end(), words[j].start()):
            return None
        # A second noun phrase starting after a complete one ("was it a good cut", "was she a kitten she
        # looked") is a predicate, so the be-form is a copula: one subject phrase, then the participle.
        if head_done and tag in PHRASE_RESTART_TAGS:
            return None
        # A pronoun is the whole subject ("was it designed"); one after other words opens a clause ("was the road she built").
        if tag == "PRP" and nominal:
            return None
        # After "to" a participle-shaped word is an infinitive ("were all honorable to come together").
        if nominal and _is_participle(word) and not _passive_state(text, words, j) and words[j - 1].group(0).lower() != "to":
            # The tagger reads a sentence-final participle after a noun as a noun ("the road rebuilt"),
            # so a participle-shaped word also counts when nothing can continue the subject after it;
            # an adjective-tagged one before more subject is attributive ("is the attached form").
            # Whatever the tag, a noun, adjective or determiner after it means it modifies the subject ("the
            # required in-service date"); a preposition, adverb or the clause end means it closes the run.
            after = words[j + 1] if j + 1 < len(words) and _plain_gap(text, words[j].end(), words[j + 1].start()) else None
            after_tag = _tag_at(text, after.start()) if after else ""
            run_goes_on = after is not None and ((after_tag or "") in SUBJECT_CONTINUING_TAGS or _is_participle(after.group(0).lower()))
            if not run_goes_on:
                before = words[j - 1].group(0).lower()
                return None if before in PASSIVE_DEGREE_WORDS else j
        if tag not in SUBJECT_RUN_TAGS or tag == "WP" or (tag == "IN" and word in SUBORDINATING_WORDS) or word in BE_FORMS:
            return None
        nominal = nominal or tag in NOMINAL_TAGS
        if tag in PHRASE_HEAD_TAGS:
            head_done = True
        elif tag in PHRASE_REOPENING_TAGS:
            head_done = False
        j += 1
    return None


def _skip_aside(text, words, j):
    """If the gap before words[j] opens an aside in dashes or brackets, the index of the first word after
    its close; otherwise j. "Hidden in this list -- and in the pile of studies -- is one of the chasms"."""
    if j == 0 or not _ASIDE_OPEN_RE.search(text[words[j - 1].end():words[j].start()]):
        return j
    for k in range(j + 1, len(words)):
        if _ASIDE_CLOSE_RE.search(text[words[k - 1].end():words[k].start()]):
            return k
    return None


def _fronted_opens(text, words, index):
    """Whether the participle at words[index] opens its clause: the sentence start, a clause break, a
    joiner, a degree word ("how well trained he is"), or a verbless discourse adjunct from the clause
    start holding at most one noun phrase ("further to your call attached is"; not "the document attached
    is" or "among the weapons intercepted were", where the participle modifies the noun, and not "they
    showed", where a pronoun subject makes it a past tense). A word quoted on both sides is mentioned,
    not used ("though 'decided' is not the right word")."""
    before = text[:words[index].start()]
    after = text[words[index].end():]
    if re.search(r"""["“‘'`]\s*$""", before) and re.match(r"""\s*["”’'`]""", after):
        return None
    prefix = _sentence_prefix(text, words, index)
    if not prefix or _clause_break(text, prefix[-1].end(), words[index].start()):
        return "clause"
    if all(w.group(0).lower() in PASSIVE_CLAUSE_JOINERS for w in prefix):
        return "clause"
    if (_tag_at(text, prefix[-1].start()) or "") == "PRP":
        return None
    k = len(prefix) - 1
    while k >= 0 and (_tag_at(text, prefix[k].start()) or "") == "RB" and prefix[k].group(0).lower() != "how":
        k -= 1
    if k >= 0 and prefix[k].group(0).lower() == "how":
        return "degree"
    k = len(prefix) - 1
    while k > 0 and not _clause_break(text, prefix[k - 1].end(), prefix[k].start()) and prefix[k - 1].group(0).lower() not in PASSIVE_CLAUSE_JOINERS:
        k -= 1
    clause = words[index - len(prefix) + k:index]
    if clause[0].group(0).lower() in FRONTED_ADJUNCT_OPENERS and not any((_tag_at(text, w.start()) or "") in WH_WORD_TAGS for w in clause) \
            and _one_phrase(text, words, index - len(prefix) + k, index):
        return "clause"
    return None


def _subject_after(text, words, j):
    """Whether a subject phrase follows words[j]: modifiers, then a nominal head."""
    for k in range(j + 1, len(words)):
        if not _plain_gap(text, words[k - 1].end(), words[k].start()):
            return False
        tag = _tag_at(text, words[k].start()) or ""
        if tag in NOMINAL_TAGS:
            return True
        if tag not in SUBJECT_MODIFIER_TAGS:
            return False
    return False


FRONTED_PARTICLES = frozenset(word_lists.get_list(_word_lists, "passive_fronted_particles"))


def _fronted_passive(text, words, index):
    """participle (+ adverb, place word or prepositional phrase, asides skipped) + be + subject, or after
    "how" the degree order participle (+ particle) + subject + be: the index of the be-form, or None."""
    word = words[index].group(0).lower()
    # A fronted participle is never a past tense ("after they showed up there was"): the tagger's VBD rules it out.
    if not _is_participle(word) or _passive_state(text, words, index) or _tag_at(text, words[index].start()) == "VBD":
        return None
    opens = _fronted_opens(text, words, index)
    if opens is None:
        return None
    if opens == code_labels.FRONTED_OPENS_DEGREE:
        # "how blown away I was", "how well trained he is": one particle, then the subject, then the be-form.
        j = index + 1
        if j < len(words) and words[j].group(0).lower() in FRONTED_PARTICLES and _plain_gap(text, words[j - 1].end(), words[j].start()):
            j += 1
        subject_start = j
        while j < len(words) and _plain_gap(text, words[j - 1].end(), words[j].start()):
            w = words[j].group(0).lower()
            if w in FINITE_BE:
                return j if j > subject_start and _one_phrase(text, words, subject_start, j) else None
            j += 1
        return None
    j = index + 1
    while j < len(words):
        skipped = _skip_aside(text, words, j)
        if skipped is None:
            return None
        if skipped == j and not _plain_gap(text, words[j - 1].end(), words[j].start()):
            return None
        j = skipped
        if j >= len(words):
            return None
        w = words[j].group(0).lower()
        tag = _tag_at(text, words[j].start()) or ""
        if w in BE_FORMS:
            return j if w in FINITE_BE and _subject_after(text, words, j) else None
        if j == index + 1 and tag not in FRONTED_SECOND_WORD_TAGS and w not in FRONTED_PLACE_WORDS:
            return None
        if tag.startswith("VB") or tag in FRONTED_STOP_TAGS or w in SUBORDINATING_WORDS:
            return None
        j += 1
    return None


def _by_doer_phrase(text, words, by):
    """Whether the phrase after the "by" at words[by] names a doer (see PASSIVE_BY_MEANS_PHRASES)."""
    phrase = []
    k = by + 1
    while k < len(words) and len(phrase) < PASSIVE_BY_PHRASE_WORDS:
        gap = text[words[k - 1].end():words[k].start()]
        # A figure is an amount or a time ("by 1900", "by 5 percent"); punctuation closes the phrase.
        if _PASSIVE_BY_FIGURE_RE.search(gap):
            return False
        if not re.fullmatch(r"[\s'’-]*", gap):
            break
        tag = _tag_at(text, words[k].start()) or ""
        if tag not in PASSIVE_BY_PHRASE_TAGS:
            break
        phrase.append((words[k].group(0).lower(), tag))
        k += 1
    if not phrase:
        return False
    if phrase[0][0] in PASSIVE_BY_QUANTIFIER_DOERS:
        return True
    if phrase[0][1] == "PRP":
        return phrase[0][0] in PASSIVE_BY_OBJECT_PRONOUNS
    for end in range(1, len(phrase) + 1):
        head, head_tag = phrase[end - 1]
        if head_tag not in NOMINALISATION_NOUN_TAGS:
            continue
        prefix = phrase[:end]
        if " ".join(word for word, _ in prefix) in PASSIVE_BY_MEANS_PHRASES:
            return False
        if any(word in PASSIVE_BY_TIME_NOUNS for word, _ in prefix):
            return False
        if any(tag in {"NNP", "NNPS"} for _, tag in prefix) or prefix[0][0] in PASSIVE_BY_DOER_OPENERS \
                or head_tag == "NNS" or head in PASSIVE_BY_IRREGULAR_PLURALS:
            return True
    return False


def _by_names_doer(text, words, index):
    """Whether a by-phrase naming a doer follows the participle at words[index] and attaches to it: only
    adverbs may stand between ("was still embarrassed sometimes by my big hands"), within PASSIVE_BY_REACH
    words. A preposition or any other word ends the scan, because a "by" after a prepositional complement
    belongs to that complement's noun ("based on research by the team", "interested in a book by Tolstoy";
    U11 unit-end review, 2026-10-29)."""
    for k in range(index + 1, min(len(words), index + 1 + PASSIVE_BY_REACH)):
        if not _plain_gap(text, words[k - 1].end(), words[k].start()):
            return False
        if words[k].group(0).lower() == "by":
            return _by_doer_phrase(text, words, k)
        if (_tag_at(text, words[k].start()) or "") not in PASSIVE_BY_GAP_TAGS:
            return False
    return False


_passive_event_be_forms = word_lists.get_set(_word_lists, "passive_state_perfect_forms")


def _state_complement(text, words, index):
    """Whether the participle at words[index] has the partner word that makes it a state ("made of", "located in"),
    straight after it, and the be-form before it reads as no event: not "being" or "been", with no modal or "to"
    before it (owner's decision of 2026-10-31)."""
    if index + 1 >= len(words) or not _plain_gap(text, words[index].end(), words[index + 1].start()):
        return False
    if f"{words[index].group(0).lower()} {words[index + 1].group(0).lower()}" not in PASSIVE_STATE_COMPLEMENTS:
        return False
    be = index - 1
    while be >= 0 and words[be].group(0).lower() not in BE_FORMS and _passive_gap_word(text, words[be]) and index - be <= 4:
        be -= 1
    if be >= 0 and words[be].group(0).lower() in BE_FORMS:
        if words[be].group(0).lower() in _passive_event_be_forms:
            return False
        if be >= 1 and words[be - 1].group(0).lower() in PASSIVE_EVENT_LEADS:
            return False
    return True


def _complement_doer(text, words, index):
    """Whether a by-phrase naming a doer follows the state partner word of the participle at words[index], in the
    same stretch of words with no punctuation, within PASSIVE_BY_REACH words: "The bucket was filled with sand by
    the children." is an action (U29 round-21 review, 2026-10-31)."""
    for k in range(index + 2, min(len(words), index + 2 + PASSIVE_BY_REACH)):
        if not _plain_gap(text, words[k - 1].end(), words[k].start()):
            return False
        if words[k].group(0).lower() == "by":
            # "by" after a work names its author ("filled with books by Tolstoy", "based on research by the team"),
            # and after a placing participle names a place ("located in Leeds by the river"): no doer (2026-11-01).
            if words[k - 1].group(0).lower() in PASSIVE_WORK_NOUNS or words[index].group(0).lower() in PASSIVE_PLACING_PARTICIPLES:
                return False
            return _by_doer_phrase(text, words, k)
    return False


# Nouns for a made work whose "by" phrase names its maker ("a book by Tolstoy"), after the Cambridge Grammar of the
# English Language (Huddleston and Pullum 2002) on "by" phrases in noun phrases; and participles of placing, whose
# "by" phrase is a place.
PASSIVE_WORK_NOUNS = frozenset(word_lists.get_list(_word_lists, "passive_work_nouns"))
PASSIVE_PLACING_PARTICIPLES = frozenset(word_lists.get_list(_word_lists, "passive_placing_participles"))


# A hyphenated compound adjective after "be" describes a state, not a passive (owner's decision 2 of 2026-10-31):
# Huddleston and Pullum 2002, ch. 19, form these adjectives from a noun or adjective plus "-ed" ("open-minded",
# "evidence-based", "short-lived") or with a grading first word ("well-defined", "ill-suited", "half-finished"), and
# they have no verb to be the passive of. A compound that is a verb keeps counting ("being fine-tuned", "to be
# re-scheduled", "was live-streamed"). The first list is the second word of the compound, the second its first word.
PASSIVE_COMPOUND_HEADS = frozenset(word_lists.get_list(_word_lists, "passive_compound_heads"))
PASSIVE_COMPOUND_LEADS = frozenset(word_lists.get_list(_word_lists, "passive_compound_leads"))


def _compound_state(word):
    """Whether a hyphenated participle is a compound adjective: its last word one of PASSIVE_COMPOUND_HEADS, or its
    first word one of PASSIVE_COMPOUND_LEADS."""
    parts = word.lower().split("-")
    return len(parts) > 1 and (parts[-1] in PASSIVE_COMPOUND_HEADS or parts[0] in PASSIVE_COMPOUND_LEADS)


# Participle-shaped words with no verb in English ("multifaceted", "renowned", "talented"): WordNet lists them as
# adjectives and has no verb they could come from, so after "be" they describe a state (owner's decision 2 of
# 2026-10-31). Read the participles that build_no_verb_participles.py writes to passive-no-verb-participles.json.
PASSIVE_NO_VERB_PARTICIPLES = frozenset(
    json.loads(Path(__file__).with_name("passive-no-verb-participles.json").read_text(encoding="utf-8"))["participles"]
)


def _passive_state(text, words, index):
    """Whether the participle at words[index] is a state after "be": on the state list, or with its state partner
    word after it, with no by-phrase naming a doer after it. A participle on the state list keeps its earlier rule,
    under which a "by" after its complement belongs to the complement's noun ("based on research by the team")."""
    word = words[index].group(0).lower()
    if word in PASSIVE_ADJECTIVE_EXCLUSIONS or word in PASSIVE_NO_VERB_PARTICIPLES or _compound_state(word):
        return not _by_names_doer(text, words, index)
    return _state_complement(text, words, index) and not _by_names_doer(text, words, index) and \
        not _complement_doer(text, words, index)


# Patterns _existential_there and the functions after it read, named so the app's build can read them from here.
_EXISTENTIAL_BREAK = re.compile(r"[.,;:!?(\[\"“—–]")


# The forms of "be" after "there" that a modal, a raising verb or "to" may stand before ("There will be cost").
EXISTENTIAL_BE_FORMS = frozenset(word_lists.get_list(_word_lists, "existential_nonfinite_be"))

def _existential_there(text, words, index):
    """Whether the be-form at words[index] follows an existential "there" that opens its clause: "there" before it, with
    at most two adverbs between ("There always is"), and the sentence start, punctuation, a clause-opening word or an
    adverb that is not a place word ("Perhaps there is", not "Over there") before "there"."""
    at = index - 1
    while at > 0 and at >= index - 2 and words[at].group(0).lower() in EXISTENTIAL_GAP_ADVERBS:
        at -= 1
    # "There will be cost", "There seems to be cost", "He wants there to be cost": modals, raising verbs and "to" may
    # stand between "there" and "be" (round 36).
    if words[index].group(0).lower() in EXISTENTIAL_BE_FORMS:
        while at > 0 and at >= index - 5 and words[at].group(0).lower() in EXISTENTIAL_CHAIN:
            at -= 1
    if at < 0 or words[at].group(0).lower() != "there" or not _plain_gap(text, words[at].end(), words[index].start()):
        return False
    if at == 0:
        return re.fullmatch(r"[\s\W]*", text[:words[0].start()]) is not None
    before = text[words[at - 1].end():words[at].start()]
    previous = words[at - 1].group(0).lower()
    if _EXISTENTIAL_BREAK.search(before) or previous in EXISTENTIAL_OPENERS:
        return True
    tag = _tag_at(text, words[at - 1].start()) or ""
    # After a verb or a word that takes a clause ("He said there was cost", "Given there is cost") "there" opens the
    # clause (round 35).
    return previous not in EXISTENTIAL_PLACE_WORDS and (tag.startswith("RB") or tag.startswith("VB") or previous in EXISTENTIAL_CLAUSE_TAKERS)


EXISTENTIAL_GAP_ADVERBS = frozenset(word_lists.get_list(_word_lists, "existential_gap_adverbs"))
EXISTENTIAL_CHAIN = frozenset(word_lists.get_list(_word_lists, "existential_chain_verbs"))
EXISTENTIAL_CLAUSE_TAKERS = frozenset(word_lists.get_list(_word_lists, "existential_clause_takers"))
EXISTENTIAL_PLACE_WORDS = frozenset(word_lists.get_list(_word_lists, "existential_locative_modifiers"))


EXISTENTIAL_OPENERS = frozenset(word_lists.get_list(_word_lists, "existential_clause_openers"))


def extract_passive_verbs(text, extents=None):
    """Return one entry per verb in the passive voice, in any of the construction's three word orders.
    `extents`, when given, receives each entry's (start, end) in `text`, from the be-form or the
    fronted participle to the last word of the construction."""
    words = list(_PASSIVE_WORD_RE.finditer(text))
    found = []
    index = 0
    while index < len(words):
        head = words[index].group(0).lower()
        if head in BE_FORMS:
            # The gap runs over adverbs, and over a coordinator between two of them; it never crosses punctuation,
            # so "is. Checked" is two sentences, not a passive (U29 review, 2026-10-29).
            gap = index + 1
            degree = False
            # One adverb set off by a pair of commas may stand in the gap ("The gate was, quietly, closed"; ruling of
            # 2026-09-17, any adverb may sit; restored 2026-10-29, Q-U29-2 option a). Any other punctuation still ends it.
            comma_close = -1

            def comma_only(a, b):
                return re.fullmatch(r"\s*,\s*", text[words[a].end():words[b].start()]) is not None

            def separated(a, b):
                return _plain_gap(text, words[a].end(), words[b].start()) or a == comma_close

            while gap < len(words):
                if not separated(gap - 1, gap):
                    if (comma_close < 0 and gap + 1 < len(words) and comma_only(gap - 1, gap) and comma_only(gap, gap + 1)
                            and _passive_gap_word(text, words[gap]) and words[gap].group(0).lower() not in PASSIVE_DEGREE_WORDS):
                        comma_close = gap
                        gap += 1
                        continue
                    break
                if _passive_gap_word(text, words[gap]):
                    if words[gap].group(0).lower() in PASSIVE_DEGREE_WORDS:
                        degree = True
                    gap += 1
                    continue
                if (words[gap].group(0).lower() in PASSIVE_GAP_JOINERS and gap > index + 1 and gap + 1 < len(words)
                        and _plain_gap(text, words[gap].end(), words[gap + 1].start()) and _passive_gap_word(text, words[gap + 1])):
                    gap += 1
                    continue
                break
            plain = gap < len(words) and separated(gap - 1, gap)
            candidate = words[gap].group(0).lower() if plain else ""
            # A degree word before the participle reads it as a state ("was really closed"), unless a by-phrase
            # names a doer, as on the state list (owner's decision of 2026-10-29): "was never really closed by the guard".
            state_by_degree = degree and not (_is_participle(candidate) and _by_names_doer(text, words, gap))
            # Existential "there" before the be-form opens a noun phrase, so a participle-shaped word straight after it
            # is a noun ("There is cost to this"; round 33).
            existential = _existential_there(text, words, index) or any(w.group(0).lower() == "there" for w in words[index + 1:gap])
            if not existential and not state_by_degree and _is_participle(candidate) and not _passive_state(text, words, gap):
                found.append(f"{head} {candidate}")
                if extents is not None:
                    extents.append((words[index].start(), words[gap].end()))
                index = gap + 1
                continue
            inverted = _inverted_passive(text, words, index)
            if inverted is not None:
                found.append(text[words[index].start():words[inverted].end()])
                if extents is not None:
                    extents.append((words[index].start(), words[inverted].end()))
                index = inverted + 1
                continue
        else:
            fronted = _fronted_passive(text, words, index)
            if fronted is not None:
                found.append(text[words[index].start():words[fronted].end()])
                if extents is not None:
                    extents.append((words[index].start(), words[fronted].end()))
                index = fronted + 1
                continue
        index += 1
    return found


IT_PRONOUN_RE = re.compile(r"\bit\b", re.IGNORECASE)


def passive_spans(text):
    """Detector passive_spans: each simple, fronted or inverted passive verb, front matter skipped."""
    return front_matter_spans(text, recorded_extents(extract_passive_verbs))


def it_spans(text):
    """Detector it_spans: every `it` pronoun, front matter skipped."""
    source = strip_front_matter(text)
    offset = len(text) - len(source)
    return [
        {"start": offset + match.start(), "end": offset + match.end(), "text": match.group()}
        for match in IT_PRONOUN_RE.finditer(source)
    ]


def decide_it_pronoun_rate(evidence, text):
    """Test no-it-pronoun-rate: at least minimum_words words, minimum_candidates instances and
    maximum_rate_per_1000 or more per 1,000 words (_rate_gate)."""
    count = len(evidence["it_spans"])
    return _rate_gate("no-it-pronoun-rate", count, len(strip_front_matter(text).split()))["fired"]


def mixed_script_spans(text):
    """Detector check_mixed_script_words: each Latin word carrying a confusable Cyrillic or Greek
    letter, front matter skipped."""
    source = strip_front_matter(text)
    offset = len(text) - len(source)
    return [
        {"start": offset + match.start(), "end": offset + match.end(), "text": match.group(0)}
        for match in WORD_UNICODE_RE.finditer(source)
        if LATIN_LETTER_RE.search(match.group(0)) and CONFUSABLE_RE.search(match.group(0))
    ]


def concreteness_scores(text):
    """Detector concreteness_scores: the concreteness rating of each rated content word after
    the front matter."""
    return [
        CONCRETENESS_NORMS[word]
        for word in CONCRETENESS_TOKEN_RE.findall(strip_front_matter(text).lower())
        if word in CONCRETENESS_NORMS and word not in CONCRETENESS_STOPWORDS
    ]


def decide_concreteness_average(evidence, text):
    """Test concreteness-average: at least minimum_words words and one rated word, and the mean
    rating at or below maximum_mean_concreteness."""
    scored = evidence["concreteness_scores"]
    if len(strip_front_matter(text).split()) < threshold_value("concreteness-average", "minimum_words") or not scored:
        return False
    return sum(scored) / len(scored) <= threshold_value("concreteness-average", "maximum_mean_concreteness")


def word_lengths(text):
    """Detector word_lengths: the length in characters of each word after the front matter."""
    return [len(word) for word in WORD_TOKEN_RE.findall(strip_front_matter(text))]


def decide_word_length_average(evidence, text):
    """Test word-length-average: at least minimum_words words, and the mean word length reaches
    maximum_mean_characters."""
    lengths = evidence["word_lengths"]
    if len(strip_front_matter(text).split()) < threshold_value("word-length-average", "minimum_words") or not lengths:
        return False
    return sum(lengths) / len(lengths) >= threshold_value("word-length-average", "maximum_mean_characters")


# A Latinate stem used as a noun ("the purchase", "an encounter", "the
# purchases") or an attributive adjective ("the generated report", "a required
# document", "Determined people") is not a Latinate verb. The sentence's shape
# decides the noun: a determiner, a possessive or a preposition (not "to")
# directly before a bare stem or an -s form. The skill's tagger decides the
# adjective: an -ed form after a determiner (an -ly adverb may stand between),
# or at the sentence start, followed by a word tagged as a noun. The app uses the
# same rule in readsAsLatinateNonverb.
# The articles and possessives and the demonstratives.
_LATINATE_DETERMINERS = ARTICLES_AND_POSSESSIVES | DEMONSTRATIVES
_LATINATE_PREPOSITIONS = frozenset(word_lists.get_list(_word_lists, "latinate_prepositions"))
_LATINATE_CONJUNCTIONS = frozenset(word_lists.get_list(_word_lists, "latinate_conjunctions"))


def _reads_as_latinate_nonverb(text, start, end):
    """Whether the Latinate stem at text[start:end] is a noun or an attributive adjective."""
    sentence_start, sentence = _sentence_around(text, start)
    tokens = _tag_sentence(sentence)
    at = start - sentence_start
    index = next((k for k, (_, _, offset) in enumerate(tokens) if offset == at), -1)
    if index < 0:
        return False
    word = tokens[index][0].lower()

    def word_at(k):
        return tokens[k][0].lower() if 0 <= k < len(tokens) and tokens[k][0][:1].isalpha() else None

    before = word_at(index - 1)
    if word.endswith("ed"):
        # "the carefully generated report": an -ly adverb may stand between.
        if before is not None and before.endswith("ly") and word_at(index - 2) in _LATINATE_DETERMINERS:
            before = word_at(index - 2)
        following = index + 1 < len(tokens) and tokens[index + 1]
        # U29 (2026-10-29): the same attributive reading after a preposition or a
        # conjunction ("because generated articles", "of generated summaries").
        return bool(
            (
                before in _LATINATE_DETERMINERS
                or before in _LATINATE_PREPOSITIONS
                or before in _LATINATE_CONJUNCTIONS
                or index == 0
            )
            and following
            and following[0][:1].isalpha()
            and following[1].startswith("NN")
        )
    # "a suboptimal purchase": an adjective may stand between a determiner and
    # a bare stem, by its tag. Not before an -s form: "The novel demonstrates"
    # and "The manual requires" carry a subject the tagger calls an adjective.
    if (
        before is not None
        and not word.endswith("s")
        and tokens[index - 1][1] == "JJ"
        and word_at(index - 2) in _LATINATE_DETERMINERS
    ):
        before = word_at(index - 2)
    # "this demonstrates", "work that retains": a singular demonstrative before
    # an -s form is a subject, not a determiner, since a noun after it has no -s.
    if before in _singular_demonstratives and word.endswith("s"):
        return False
    return before in _LATINATE_DETERMINERS or before in _LATINATE_PREPOSITIONS


def latinate_spans(text):
    """Detector latinate_spans: each Latinate verb not read as a noun or adjective, front matter skipped."""
    return front_matter_spans(text, lambda source: [
        m.span()
        for m in LATINATE_VERB_RE.finditer(source)
        if not _reads_as_latinate_nonverb(source, m.start(), m.end())
    ])


SUPERFICIAL_ING_TRAILING_RE = re.compile(
    r",(?:(?![\r\n])\s)+(?:" + "|".join(word_lists.get_alternatives(_word_lists, "superficial_ing_trailing_patterns")) + r")\b[^.!?\r\n]*(?=[.!?\r\n]|$)",
    flags=re.IGNORECASE,
)


# Two -ing words that are plain nouns at the head of a clause: "Morning fog
# cleared, we left" opens with a noun phrase, not a participle. Only a later
# -ing word makes the clause participial ("Morning fog clearing, we left").
# Not generalised to building, meeting, warning, banking or evening, each of
# which reads as a participle at a clause head.
NONPARTICIPIAL_ING_HEADS = word_lists.get_set(_word_lists, "superficial_ing_noun_heads")


def _nominal_ing_opening(clause):
    """The app's nonparticipialOpening: the clause head is a noun, not a participle."""
    words = re.findall(r"[A-Za-z]+", clause)
    if not words or words[0].lower() not in NONPARTICIPIAL_ING_HEADS:
        return False
    return not any(
        word.lower().endswith("ing") and word.lower() not in NONPARTICIPIAL_ING_HEADS
        for word in words[1:]
    )


# The words an opening -ing clause may not start with, the clause verbs that make the opening a clause
# of its own when they stand before the comma, and the words after the comma that join rather than
# start the main clause. The pattern is built from them, and the catalogue's lines show them.
_ING_OPENING_SKIPPED_WORDS = word_lists.get_list(_word_lists, "superficial_ing_skipped_heads")
_ING_CLAUSE_VERBS = tuple(word_lists.get_list(_word_lists, "superficial_ing_finite_verbs"))
_ING_AFTER_COMMA_WORDS = word_lists.get_list(_word_lists, "superficial_ing_comma_joiners")
_ing_opening_pronouns = "|".join(word_lists.get_list(_word_lists, "subject_pronouns"))
_ing_opening_determiners = "|".join(
    word_lists.get_list(_word_lists, "demonstratives") + word_lists.get_list(_word_lists, "articles")
)
_ing_epistemic_opener = _alt_group(word_lists.get_list(_word_lists, "superficial_ing_epistemic_openers"))
SUPERFICIAL_ING_OPENING_RE = re.compile(
    r"(?:^|(?<=[.!?])\s+|\n+)"
    r"(?P<clause>"
    r"(?!(?:" + "|".join(_ING_OPENING_SKIPPED_WORDS) + r")\b)"
    rf"(?:(?={_ing_epistemic_opener}\s+(?:that\s+)?(?:" + _ing_opening_pronouns + r")\b)|"
    r"(?![^.!?\n,]*\b(?:" + "|".join(_ING_CLAUSE_VERBS) + r")\b[^.!?\n,]*,))"
    r"[a-z]+ing\b(?:[^.!?\n,\"“”'’]|(?<=[a-z])'(?=[a-z])|(?<=s)'(?=\s))*"
    r"),\s+"
    r"(?!(?:" + "|".join(_ING_AFTER_COMMA_WORDS) + r")\b)"
    r"(?=(?:" + _ing_opening_pronouns + "|" + _ing_opening_determiners + r"|[a-z][a-z-]*)\b)",
    flags=re.IGNORECASE | re.MULTILINE,
)


def ing_initial_spans(text):
    """Detector ing_initial_spans/initial: each opening -ing clause whose head is not a noun,
    front matter skipped."""
    source = strip_front_matter(text)
    offset = len(text) - len(source)
    return [
        {"start": offset + m.start("clause"), "end": offset + m.end("clause"), "text": m.group("clause")}
        for m in SUPERFICIAL_ING_OPENING_RE.finditer(source)
        if not _nominal_ing_opening(m.group("clause"))
    ]


def ing_trailing_spans(text):
    """Detector ing_trailing_spans/trailing: each tacked-on -ing clause, front matter skipped."""
    source = strip_front_matter(text)
    offset = len(text) - len(source)
    return [
        {"start": offset + m.start(), "end": offset + m.end(), "text": m.group(0)}
        for m in SUPERFICIAL_ING_TRAILING_RE.finditer(source)
    ]


GHOST_SPECTRAL_WORDS = word_lists.get_list(_word_lists, "ghost_spectral_words")


# The words a countdown's denials and its reveal open with, and the marks a from-to pair may not
# hold. The templates below are filled from them, and the catalogue's lines show them.
_COUNTDOWN_REVEAL_SUBJECTS = tuple(word_lists.get_list(_word_lists, "negative_parallelism_singular_deictics"))
_COUNTDOWN_REVEAL_DENIALS = tuple(word_lists.get_list(_word_lists, "countdown_reveal_denials"))
_COUNTDOWN_REVEAL_VERBS = tuple(word_lists.get_list(_word_lists, "report_be_forms"))
# Joined as written into a character class, so none may be `]`, `\`, `^` or `-`.
_FALSE_RANGE_STOPS = ",.;:!?"

# Constructed regex templates shared with the app through CODE_MANIFEST (PD-350 / Part 3).
_CONSTRUCTED_PATTERN_TEMPLATES = {
    "ghost_spectral": r"\b(?:{words})\b",
    "rhetorical_question_beat": (
        r"(?:^|[.!]\s+)"
        r"(?P<prompt>[A-Za-z][A-Za-z'’\-]*"
        r"(?:[ \t]+[A-Za-z][A-Za-z'’\-]*){0,{max_prompt_tail}})"
        r"\?[ \t\r\n]+"
        r"(?P<answer>[A-Za-z0-9][^?!\n]{0,{max_answer_chars}}(?:[.!]|$))"
    ),
    "false_range_pair": r"\bfrom\b\s+(?:[^{stops}]{1,{cap}}?)\s+\bto\b",
    "inline_bold_label": r"\*\*[^*\n]{1,{max_label}}?(?::\*\*|\*\*:)",
    "countdown_reveal": (
        r"(?:(?:{subjects}) (?:{denials}) [^.?!]+[.]\s*)"
        r"{{min_negations},}"
        r"(?:{subjects}) (?:{verbs}) [^.?!]+[.]"
    ),
    "countdown_subject": r"^{subject}\s+{negated_verbs}\b",
}

_CONSTRUCTED_PATTERN_FLAGS = {
    "ghost_spectral": "",
    "rhetorical_question_beat": "m",
    "false_range_pair": "i",
    "inline_bold_label": "",
    "countdown_reveal": "i",
    "countdown_subject": "",
}


def _constructed_pattern_flags(name):
    spec = _CONSTRUCTED_PATTERN_FLAGS[name]
    bits = 0
    if "i" in spec:
        bits |= re.IGNORECASE
    if "m" in spec:
        bits |= re.MULTILINE
    if "s" in spec:
        bits |= re.DOTALL
    return bits


def _render_constructed_pattern(name, **values):
    source = _CONSTRUCTED_PATTERN_TEMPLATES[name]
    for key, value in values.items():
        source = source.replace("{" + key + "}", str(value))
    return source


def _ghost_spectral_patterns():
    # Token match so one "echoes" cannot count for both "echo" and "echoes".
    return [_render_constructed_pattern("ghost_spectral", words="|".join(GHOST_SPECTRAL_WORDS))]


def ghost_word_spans(text):
    """Detector check_ghost_spectral: each ghost/spectral word, noun readings dropped (lowered_list_spans)."""
    return lowered_list_spans(text, _ghost_spectral_patterns())


QUIETNESS_WORDS = word_lists.get_list(_word_lists, "quietness_words")


def quietness_word_spans(text):
    """Detector check_quietness: each quietness word, matched in the lowered text."""
    # Token match so inflected pairs cannot double-count and "hum" cannot
    # match inside "human"; list follows the documented words-to-watch.
    pattern = r"\b(?:" + "|".join(QUIETNESS_WORDS) + r")\b"
    return lowered_source_spans(text, [(m.start(), m.end()) for m in re.finditer(pattern, text.lower())])


# Openers that make a real question rather than a rhetorical fragment.
# Extracted for the app build (its extraction manifest); the
# leading underscore keeps this ignore list out of the generated watch lists.
# The helping verbs are in the order the catalogue's line shows them, each followed by its `n't` form.
_INTERROGATIVE_HELPING_VERBS = tuple(word_lists.get_list(_word_lists, "interrogative_helping_verbs"))
_INTERROGATIVE_STARTERS = frozenset(QUESTION_WORDS) | frozenset(_INTERROGATIVE_HELPING_VERBS)
# A question's leading joining word, skipped before its first word is read.
_RHETORICAL_LEADING_SKIPS = word_lists.get_list(_word_lists, "rhetorical_question_leading_joiners")


def _rhetorical_question_reading(text):
    """The fragment-question answer beats, read once per test run."""
    return _once(("rhetorical questions", text), lambda: _rhetorical_question_beats(text))


def rhetorical_spans(text):
    """Detector rhetorical_spans: each fragment question with its immediate short answer, located
    in the text."""
    return [{"start": start, "end": end, "text": text[start:end]} for _, start, end in _rhetorical_question_reading(text)]


# Patterns _rhetorical_question_beats and the functions after it read, named so the app's build can read them from here.
_ANSWER_WORD = re.compile(r"[A-Za-z0-9]+(?:['’\-][A-Za-z0-9]+)*")


def _rhetorical_question_beats(text):
    """Each fragment question with its immediate short answer, as ("prompt? answer", start, end): the beat and
    where it stands in `text`."""
    maximum_prompt_words = threshold_value(
        "no-rhetorical-questions", "maximum_prompt_words"
    )
    maximum_answer_words = threshold_value(
        "no-rhetorical-questions", "maximum_answer_words"
    )
    maximum_answer_characters = threshold_value(
        "no-rhetorical-questions", "maximum_answer_characters"
    )
    pattern = re.compile(
        _render_constructed_pattern(
            "rhetorical_question_beat",
            max_prompt_tail=maximum_prompt_words - 1,
            max_answer_chars=maximum_answer_characters,
        ),
        flags=_constructed_pattern_flags("rhetorical_question_beat"),
    )
    matches = []
    for match in pattern.finditer(text):
        prompt = match.group("prompt")
        prompt_words = prompt.lower().split()
        if prompt_words[0] in _RHETORICAL_LEADING_SKIPS:
            prompt_words = prompt_words[1:]
        if not prompt_words:
            continue
        first_word = prompt_words[0]
        first_base = first_word.split("'", 1)[0]
        if first_word in _INTERROGATIVE_STARTERS or first_base in _INTERROGATIVE_STARTERS:
            continue

        answer = match.group("answer").strip()
        answer_words = _ANSWER_WORD.findall(answer)
        if not 1 <= len(answer_words) <= maximum_answer_words:
            continue
        # The beat and where it stands: from the prompt to the end of the answer.
        matches.append((f"{prompt}? {answer}", match.start("prompt"), match.start("answer") + len(match.group("answer").rstrip())))
    return matches


def _list_density_reading(text):
    """Each list-item line of the trimmed text and the first line of each list block, as source
    spans; a blank line keeps a block open. Read once per test run."""
    def read():
        offset = len(text) - len(text.lstrip())
        items, blocks = [], []
        inside_block = False
        for line in text.strip().split('\n'):
            is_item = bool(LIST_ITEM_PREFIX_RE.match(line))
            if is_item:
                lead = len(line) - len(line.lstrip())
                span = {"start": offset + lead, "end": offset + len(line.rstrip()), "text": line.strip()}
                items.append(span)
                if not inside_block:
                    blocks.append(dict(span))
                inside_block = True
            elif line.strip():
                inside_block = False
            offset += len(line) + 1
        return items, blocks
    return _once(("list density", text), read)


def list_item_spans(text):
    """Detectors list_item_spans/line_share and list_item_spans/blocks: each list-item line."""
    return [dict(span) for span in _list_density_reading(text)[0]]


def list_block_spans(text):
    """Detector list_block_spans/blocks: the first line of each list block."""
    return [dict(span) for span in _list_density_reading(text)[1]]


def decide_list_line_share(evidence, text):
    """Test no-excessive-lists/line_share: list-item lines make up minimum_line_ratio or more of
    the trimmed text's lines."""
    (items,) = evidence.values()
    ratio = len(items) / max(len(text.strip().split('\n')), 1)
    return ratio >= threshold_value("no-excessive-lists", "minimum_line_ratio")


def decide_list_blocks(evidence, text):
    """Test no-excessive-lists/blocks: minimum_items list items across minimum_blocks blocks."""
    return (len(evidence["list_item_spans/blocks"]) >= threshold_value("no-excessive-lists", "minimum_items")
            and len(evidence["list_block_spans/blocks"]) >= threshold_value("no-excessive-lists", "minimum_blocks"))


LIST_ITEM_PREFIX_RE = re.compile(r"^\s*(?:[-*+•◦▪▫‣⁃●○]|\d+[.)])\s+")


def list_item_blocks(text):
    """Group runs of list-item lines into blocks of their item text."""
    blocks = []
    current = []
    for line in text.split("\n"):
        match = LIST_ITEM_PREFIX_RE.match(line)
        if match:
            current.append(line[match.end():].strip())
        elif line.strip():
            if current:
                blocks.append(current)
            current = []
    if current:
        blocks.append(current)
    return blocks


# Patterns list_item_edge_token and the functions after it read, named so the app's build can read them from here.
_EDGE_TOKEN = re.compile(r"[\w'’-]+")


def list_item_edge_token(item, index):
    """Return an item's casefolded first or last word, punctuation removed."""
    words = _EDGE_TOKEN.findall(item)
    return words[index].casefold() if words else ""


def _symmetric_list_reading(text):
    """Each item of every list whose items share a uniform length and an edge word: `(span, item)`."""
    def read():
        minimum_items = threshold_value("no-symmetric-list-items", "minimum_items")
        maximum_deviation = threshold_value(
            "no-symmetric-list-items", "maximum_deviation"
        )
        found = []
        cursor = 0
        for block in list_item_blocks(text):
            if len(block) < minimum_items:
                continue
            counts = sorted(len(item.split()) for item in block)
            median = counts[len(counts) // 2]
            if any(abs(count - median) > maximum_deviation for count in counts):
                continue
            openings = {list_item_edge_token(item, 0) for item in block}
            endings = {list_item_edge_token(item, -1) for item in block}
            shared = (len(openings) == 1 and "" not in openings) or (
                len(endings) == 1 and "" not in endings
            )
            if shared:
                for item in block:
                    span = located_span(text, item, cursor)
                    cursor = span["end"]
                    found.append((span, item))
        return found
    return _once(("symmetric lists", text), read)


def symmetric_list_spans(text):
    """Detector symmetric_list_spans: each item of a list of at least minimum_items items, within
    maximum_deviation words of the median, sharing an opening or ending word."""
    return [span for span, _ in _symmetric_list_reading(text)]


# The decorative symbols counted besides the emoji blocks, joined as written into a character class;
# the catalogue's line shows them.
_DECORATIVE_MARKS = "✓✔✕✖×★☆◆◇→⇒➜➤•●○◦※✨⭐✅❌🔥🚀⚡➡♻"


def _decorative_symbol_clusters(text):
    """Group the check's symbol matches with emoji joiners and modifiers.

    This scans the existing symbol population, plus flags and keycaps; it is
    not a general-purpose text grapheme tokenizer.
    """
    return [text[start:end] for start, end in _decorative_symbol_cluster_extents(text)]


def _decorative_symbol_cluster_extents(text):
    """Where each of _decorative_symbol_clusters' clusters starts and ends."""
    symbol = re.compile(
        r"[\U0001F1E6-\U0001F1FF]{2}|[#*0-9]\ufe0f?\u20e3|"
        "[" + _DECORATIVE_MARKS + "]|"
        r"[\U0001F300-\U0001F9FF\U0001FA00-\U0001FAFF]"
    )
    clusters = []
    consumed = 0
    for match in symbol.finditer(text):
        if match.start() < consumed:
            continue
        end = match.end()
        while end < len(text):
            code = ord(text[end])
            if (unicodedata.category(text[end]).startswith("M")
                    or 0x1F3FB <= code <= 0x1F3FF
                    or 0xE0020 <= code <= 0xE007F):
                end += 1
            elif text[end] == "\u200d":
                end += 1
                if end < len(text) and (0x1F000 <= ord(text[end]) <= 0x1FAFF
                                       or 0x2600 <= ord(text[end]) <= 0x27BF):
                    end += 1
                else:
                    break
            else:
                break
        consumed = end
        clusters.append((match.start(), end))
    return clusters


STYLED_LETTERING_RE = re.compile(r"[\U0001D400-\U0001D7FF]+")
EMOJI_SHORTCODE_RE = re.compile(r"(?<![A-Za-z0-9]):[a-z][a-z0-9_]{2,}:(?![A-Za-z0-9])")


def decorative_spans(text):
    """Detector decorative_spans: each decorative symbol cluster."""
    return [
        {"start": start, "end": end, "text": text[start:end]}
        for start, end in _decorative_symbol_cluster_extents(text)
    ]


def styled_spans(text):
    """Detector styled_spans: each run of mathematical styled letters."""
    return [{"start": m.start(), "end": m.end(), "text": m.group()} for m in STYLED_LETTERING_RE.finditer(text)]


def shortcode_spans(text):
    """Detector shortcode_spans: each lowercase emoji shortcode such as :rocket:."""
    return [{"start": m.start(), "end": m.end(), "text": m.group()} for m in EMOJI_SHORTCODE_RE.finditer(text)]


def decide_unicode_flair(evidence, text):
    """Test no-unicode-flair: the three detectors' finds together reach minimum_candidates."""
    found = sum(len(spans) for spans in evidence.values())
    return found >= threshold_value("no-unicode-flair", "minimum_candidates")


DRAMATIC_TRANSITIONS = word_lists.get_alternatives(_word_lists, "dramatic_transition_patterns")


def dramatic_transition_spans(text):
    """Detector check_dramatic_transitions: each dramatic transition, noun readings dropped, overlaps merged (lowered_list_spans)."""
    return lowered_list_spans(text, DRAMATIC_TRANSITIONS)


def _numbered_post_patterns():
    for row in word_lists.get_rows(_word_lists, "numbered_post_openers"):
        before = row.get("before_number")
        after = row["after_topic"]
        lead = f"{before} " if before else ""
        topic = r" [^:\n]{1,80}" if row.get("topic", True) else ""
        tail = f" {after}" if after else ""
        yield "listicle-headline", rf"^(?:#{{1,6}}\s*)?{lead}\d+ {row['after_number']}{topic}{tail}:?\s*$"


def _build_formulaic_openers():
    articles = "|".join(word_lists.get_list(_word_lists, "viewpoint_articles"))
    level_noun = _alt_group(word_lists.get_list(_word_lists, "framing_level_nouns"))
    level_adj = "|".join(word_lists.get_list(_word_lists, "framing_level_adjectives"))
    demos = "|".join(word_lists.get_list(_word_lists, "demonstratives"))
    abstract_suf = "|".join(word_lists.get_list(_word_lists, "framing_abstract_suffixes"))
    also = _alt_group(word_lists.get_list(_word_lists, "framing_optional_adverbs"))
    indef = "|".join(word_lists.get_list(_word_lists, "indefinite_articles"))
    dim_noun = "|".join(word_lists.get_list(_word_lists, "framing_dimension_nouns"))
    worth = _alt_group(word_lists.get_list(_word_lists, "framing_worth_adjectives"))
    notice_verb = "|".join(word_lists.get_alternatives(_word_lists, "framing_notice_verbs"))
    persp_art = "|".join(word_lists.get_list(_word_lists, "articles"))
    persp_noun = "|".join(word_lists.get_list(_word_lists, "framing_perspective_nouns"))
    ctx_adj = "|".join(word_lists.get_list(_word_lists, "framing_context_adjectives"))
    ctx_noun = "|".join(word_lists.get_list(_word_lists, "framing_context_nouns"))
    imp = word_lists.get_map(_word_lists, "framing_importance_qualifiers")
    imp_adv = "|".join(word_lists.get_list(_word_lists, "framing_importance_adverbs"))
    int_verb = "|".join(word_lists.get_list(_word_lists, "framing_interest_verbs"))
    int_subj = "|".join(word_lists.get_list(_word_lists, "framing_interest_subjects"))
    int_adv = "|".join(word_lists.get_list(_word_lists, "framing_interest_adverbs"))
    transitions = "|".join(word_lists.get_list(_word_lists, "framing_transitions"))
    lets = _alt_group(word_lists.get_list(_word_lists, "conversational_lets_contractions"))
    breakdowns = "|".join(word_lists.get_list(_word_lists, "conversational_breakdowns"))
    world_adj = "|".join(word_lists.get_alternatives(_word_lists, "framing_world_adjectives"))
    world_rows = word_lists.get_rows(_word_lists, "framing_world_phrases")
    framing_by_punct = {}
    for row in word_lists.get_rows(_word_lists, "abstract_framing_phrases"):
        pat = rf"^{row['phrase']}[,:]" if row["punctuation_required"] else rf"^{row['phrase']}\b[,:]?"
        framing_by_punct.setdefault(row["punctuation_required"], []).append(("abstract-framing", pat))
    topics_by_shape = {}
    for row in word_lists.get_rows(_word_lists, "social_topic_frames"):
        pat = (
            rf"^{row['opener']} .{{1,80}} {row['closer']}\?"
            if row["shape"] == "short_question"
            else rf"^{row['opener']} [^?\n]{{1,120}}\?\s+{row['closer']}\b"
        )
        topics_by_shape.setdefault(row["shape"], []).append(("conversational-hook", pat))
    greeting_sections = _rows_by_section(
        word_lists.get_rows(_word_lists, "stock_email_greetings"),
        lambda row: ("stock-greeting", rf"^{row['phrase']}\b"),
    )
    conv_sections = _rows_by_section(
        word_lists.get_rows(_word_lists, "conversational_openers"),
        lambda row: ("conversational-hook", rf"^{row['phrase']}\b"),
    )
    dated_patterns = [
        (
            "conversational-hook",
            rf"^in \d{{4}},? [^.!?\n]{{1,80}} {row['predicate']}[.!?]\s+{row['followup']}[.!?]?\s*$"
            if row["shape"] == "year_escalation"
            else rf"^the [^.!?\n]{{1,40}} of \d{{4}} {row['comparison']} the [^.!?\n]{{1,40}} of \d{{4}}[.!?]?\s*$",
        )
        for row in word_lists.get_rows(_word_lists, "dated_social_openers")
    ]
    return [
        *(("abstract-framing", rf"^{phrase}\b") for phrase in word_lists.get_list(_word_lists, "abstract_framing_openers")),
        ("abstract-framing", rf"^at (?:{articles}) (?:{level_adj}) {level_noun}[,:]"),
        ("abstract-framing", rf"^beyond (?:{demos}|\w+(?:{abstract_suf})),"),
        *framing_by_punct.get(True, []),
        ("abstract-framing", rf"^there is (?:{also} )?(?:{indef}) \w+ (?:{dim_noun})"),
        ("abstract-framing", rf"^it is (?:{also} )?{worth} (?:{notice_verb})"),
        ("abstract-framing", rf"^from (?:{persp_art}) \w+ (?:{persp_noun})[,:]"),
        ("abstract-framing", rf"^on a (?:\w+ )?{level_noun}[,:]"),
        ("abstract-framing", rf"^in (?:{articles}) (?:{ctx_adj}) (?:{ctx_noun})[,:]"),
        ("abstract-framing", rf"^{imp['perhaps']} (?:{imp['most']} )?(?:{imp_adv})[,:]"),
        ("abstract-framing", rf"^what (?:{int_verb}) (?:{int_subj}) (?:{int_adv}) \w+"),
        *(("abstract-framing", rf"^in {row['prefix']} (?:{world_adj}) {row['noun']}\b") for row in world_rows),
        ("abstract-framing", rf"^(?:{transitions})\b[,:]?"),
        *conv_sections.get("lead_hooks", []),
        *greeting_sections.get("mid_greeting", []),
        *framing_by_punct.get(False, []),
        ("conversational-hook", rf"^{lets} (?:{breakdowns})\b"),
        *conv_sections.get("mid_hooks", []),
        *topics_by_shape.get("short_question", []),
        *conv_sections.get("talk_hooks", []),
        *_numbered_post_patterns(),
        *dated_patterns,
        *greeting_sections.get("late_greeting", []),
        *topics_by_shape.get("rhetorical_pitch", []),
    ]


FORMULAIC_OPENERS = _build_formulaic_openers()


def formulaic_opener_spans(text):
    """Detector check_formulaic_openers: each paragraph's first line that opens formulaically,
    outer quotation marks left off."""
    spans = []
    for start, para in blank_line_paragraphs(text):
        first_line = para.split('\n')[0].strip()
        if len(first_line) >= 2 and ((first_line[0] == '"' and first_line[-1] == '"') or
                                     (first_line[0] == '“' and first_line[-1] == '”')):
            inner = first_line[1:-1]
            start += 1 + len(inner) - len(inner.lstrip())
            first_line = inner.strip()
        first_lower = first_line.lower()
        if any(re.search(pat, first_lower) for _, pat in FORMULAIC_OPENERS):
            spans.append({"start": start, "end": start + len(first_line), "text": first_line})
    return spans


def _build_signposted_conclusions():
    markers = word_lists.get_rows(_word_lists, "conclusion_markers")
    in_clauses = "|".join(
        rf"{row['word']}\b(?:\*\*|__)?[,:]?" if row["standalone_heading"] else rf"{row['word']}(?:\*\*|__)?[,:]"
        for row in markers
    )
    headings = _alt_group([row["word"] for row in markers if row["standalone_heading"]])
    actions = "|".join(word_lists.get_list(_word_lists, "concluding_actions"))
    return [
        rf"^(?:>\s*)*(?:(?:[-*+]|\d+[.)])\s+)?(?:\*\*|__)?in (?:{in_clauses})",
        rf"^to (?:{actions})[,:]",
        rf"^(?:#+\s*)?{headings}:?\s*$",
        rf"^{headings}:\s*\S",
        rf"""[.!?][\"”')\]]*\s+(?:in {headings},|{headings}:\s*\S)""",
        *(rf"^(?:#+\s*)?{phrase}\s*$" for phrase in word_lists.get_alternatives(_word_lists, "conclusion_headings")),
    ]


SIGNPOSTED_CONCLUSIONS = _build_signposted_conclusions()


def signposted_conclusion_spans(text):
    """Detector check_signposted_conclusions: each line, stripped, that labels a conclusion."""
    spans = []
    cursor = 0
    for line in text.split('\n'):
        start = cursor + len(line) - len(line.lstrip())
        cursor += len(line) + 1
        stripped = line.strip()
        if any(re.search(pat, stripped.lower()) for pat in SIGNPOSTED_CONCLUSIONS):
            spans.append({"start": start, "end": start + len(stripped), "text": stripped})
    return spans


_QUOTE_MARKER, _CODE_QUOTE_PREFIX, _CODE_FENCE_LINE = text_rules._QUOTE_MARKER, text_rules._CODE_QUOTE_PREFIX, text_rules._CODE_FENCE_LINE  # written in text_rules.py
_CLOSING_FENCE = text_rules._CLOSING_FENCE  # written in text_rules.py
_CODE_LIST_LINE = re.compile(r"^[ \t]*((?:" + text_rules._LIST_BULLET + r"|[0-9]+[.)]))([ \t]*)")
_CODE_LIST_START = re.compile(r"^[ \t]*(?:" + text_rules._LIST_BULLET + r"|[0-9]+[.)])(?:[ \t]|$)")
_CODE_HTML_LINE = re.compile(r"^[ \t]*<[A-Za-z/!?]")


# Patterns _parenthetical_heading_code and the functions after it read, named so the app's build can read them from here.
_SOURCE_LINE = text_rules._SOURCE_LINE  # written in text_rules.py


def _parenthetical_heading_code(source):
    """Fenced and indented code ranges on physical LF/CRLF/CR lines (PD-373).

    Code is recognised after list and quote lines too. Inside a list item, indentation is
    measured from the item's text, and a fence opened there ends where the item ends. A fence
    opened on a quote line ends where the quote ends. Lines of an HTML block, from a line
    opening with a tag to the next blank line, are never read as code.
    """
    ranges = []
    indented = []
    can_start_indented = True
    in_indented = False
    in_html = False
    base = 0  # column where the current list item's text starts; 0 outside a list
    opening = None  # (start, marks, base, quoted)
    for line in _SOURCE_LINE.finditer(source):
        if not line.group(0):
            continue
        content = line.group(0).rstrip(text_rules._LINE_BREAKS)
        blank = re.fullmatch(r"[ \t]*", content) is not None
        columns = 0
        for character in re.match(r"[ \t]*", content).group(0):
            columns += 4 - columns % 4 if character == "\t" else 1
        quote = _CODE_QUOTE_PREFIX.match(content)
        if opening is not None:
            start, marks, fence_base, quoted = opening
            if (quoted and quote is None) or (fence_base and not blank and columns < fence_base):
                # The quote or list item holding the fence has ended, and the fence with it.
                ranges.append((start, line.start()))
                opening = None
                base = 0
            else:
                rest = content[quote.end():] if quoted else content
                near = re.match(r"^ {0,3}\S", rest) is not None if quoted else columns - base < 4
                if near and text_rules.fence_closes(rest, marks):
                    ranges.append((start, line.end()))
                    opening = None
                can_start_indented = False
                continue
        if blank:
            can_start_indented = True
            in_html = False
            continue
        after_blank = can_start_indented
        can_start_indented = False
        if in_html:
            in_indented = False
            continue
        if after_blank and columns < base:
            base = 0
        continuing = in_indented
        in_indented = columns - base >= 4 and (in_indented or after_blank)
        if in_indented:
            # Extend over blanks only once the next code chunk is proved.
            if continuing:
                indented[-1] = (indented[-1][0], line.end())
            else:
                indented.append((line.start(), line.end()))
            continue
        rest = content[quote.end():] if quote else content
        marks = text_rules.fence_opening(rest)
        near = re.match(r"^ {0,3}\S", rest) is not None if quote else columns - base < 4
        if marks and near:
            if columns < base:
                base = 0
            opening = (line.start(), marks, base, quote is not None)
            continue
        item = _CODE_LIST_LINE.match(content) if _CODE_LIST_START.match(content) else None
        if item:
            gap = len(item.group(2))
            base = columns + len(item.group(1)) + (gap if 1 <= gap <= 4 else 1)
        elif _CODE_HTML_LINE.match(content):
            in_html = True
    if opening is not None:
        ranges.append((opening[0], len(source)))
    return ranges, indented


def _parenthetical_heading_reading(text):
    """The parenthetical headings, read once per test run."""
    return _once(("parenthetical headings", text), lambda: _parenthetical_headings(text))


def parenthetical_heading_spans(text):
    """Detector parenthetical_heading_spans: each distinct heading holding a parenthesis, where it stands."""
    return [{"start": at[0], "end": at[1], "text": text[at[0]:at[1]]} for _, at in _parenthetical_heading_reading(text)]


# The mark a `#` heading opens with, and the marks that underline a heading: the first a level 1
# heading, the second a level 2 one. The heading patterns are built from them, each joined as
# written, and the catalogue's lines show them.
_ATX_HEADING_MARK = "#"
_SETEXT_LEVEL_ONE_MARK = "="
_SETEXT_LEVEL_TWO_MARK = "-"

# Patterns _parenthetical_headings and the functions after it read, named so the app's build can read them from here.
_ATX_PARENTHETICAL = re.compile(
    r"^ {0,3}(?:>[ \t]*)*(?:(?:[-+*]|[0-9]+[.)])[ \t]+)?" + _ATX_HEADING_MARK + r"{1,6}[ \t]+[^\n]*(?<!\])\([^\n()]+\)[^\n]*$"
)
_ATX_HEADING_OPEN = re.compile(r"^ {0,3}(?:>[ \t]*)*(?:(?:[-+*]|[0-9]+[.)])[ \t]+)?" + _ATX_HEADING_MARK + r"{1,6}[ \t]")
_HEADING_PARENTHESIS_RUN = re.compile(r"(?<!\])\([^\n()]+\)")


def _parenthetical_headings(text):
    """Each distinct ATX or setext heading holding a parenthesis, outside code: `(heading, [start, end])`, where
    it stands in `text`."""
    source = strip_front_matter(text)
    offset = len(text) - len(source)
    fences, indented = _parenthetical_heading_code(source)

    code_ranges = fences + indented

    def overlaps_code(start, end):
        return any(start < range_end and end > range_start for range_start, range_end in code_ranges)

    matches = []
    # Scan the whole source independently of the code classifier's ambiguity stop.
    for line in _SOURCE_LINE.finditer(source):
        if not line.group(0):
            continue
        content = line.group(0).rstrip(text_rules._LINE_BREAKS)
        # Mae, 2026-09-14: a heading inside a blockquote counts.
        match = _ATX_PARENTHETICAL.match(content)
        if match is not None:
            start, end = line.start() + match.start(), line.start() + match.end()
            if not any(start >= fence_start and end <= fence_end for fence_start, fence_end in fences):
                matches.append((match.group(0), [offset + start, offset + end]))
    lines = source.splitlines()
    line_starts = []
    cursor = 0
    for line in lines:
        line_starts.append(cursor)
        end = cursor + len(line)
        cursor = end + (2 if source.startswith("\r\n", end) else 1)
    for index in range(len(lines) - 1):
        # A `#` heading followed by `---` is that heading and a divider, not a second heading.
        if re.match(SETEXT_HEADING_UNDERLINE, lines[index + 1]) and not _ATX_HEADING_OPEN.match(lines[index]) and _HEADING_PARENTHESIS_RUN.search(lines[index]) and not overlaps_code(line_starts[index], line_starts[index + 1] + len(lines[index + 1])):
            matches.append((lines[index], [offset + line_starts[index], offset + line_starts[index] + len(lines[index])]))
    # Each heading text once, where it first stands in this order.
    first = {}
    for heading, at in matches:
        first.setdefault(heading, at)
    return list(first.items())


def _build_corporate_ai_speak():
    e_endings = "|".join(word_lists.get_list(_word_lists, "corporate_e_verb_endings"))
    outcome_verbs = "|".join(word_lists.get_alternatives(_word_lists, "corporate_outcome_verbs"))
    outcome_noun = _alt_group(word_lists.get_alternatives(_word_lists, "corporate_outcome_nouns"))
    synergy_noun = _alt_group(word_lists.get_alternatives(_word_lists, "corporate_synergy_nouns"))
    end_to_end = _alt_group(word_lists.get_list(_word_lists, "corporate_end_to_end_prefixes"))
    e2e_acts = "|".join(word_lists.get_list(_word_lists, "end_to_end_activities"))
    translat_stem = _alt_group(word_lists.get_list(_word_lists, "corporate_requirement_verbs"))
    req_noun = _alt_group(word_lists.get_list(_word_lists, "corporate_requirement_nouns"))
    deliverables = "|".join(word_lists.get_list(_word_lists, "corporate_deliverable_nouns"))
    stakeholder = _alt_group(word_lists.get_list(_word_lists, "corporate_stakeholder_subjects"))
    stakeholder_nouns = "|".join(word_lists.get_list(_word_lists, "corporate_stakeholder_nouns"))
    exp_nouns = "|".join(word_lists.get_list(_word_lists, "corporate_experience_nouns"))
    align_verbs = "|".join(word_lists.get_list(_word_lists, "corporate_alignment_verbs"))
    align_nouns = "|".join(word_lists.get_list(_word_lists, "corporate_alignment_nouns"))
    lev = word_lists.get_map(_word_lists, "corporate_leverage_words")
    sections = _rows_by_section(
        word_lists.get_rows(_word_lists, "corporate_register_phrases"),
        lambda row: rf"\b{row['phrase']}\b" if row["word_start"] else rf"{row['phrase']}\b",
    )
    return [
        *(rf"{row['verb_stem']}(?:ing|s|ed)? {row['object']}\b" for row in word_lists.get_rows(_word_lists, "corporate_delivery_terms")),
        *sections.get("outcome_nouns", []),
        *(rf"{row['lead']}[,\s]+{row['tail'].replace(' ', '[- ]')}" for row in word_lists.get_rows(_word_lists, "corporate_scale_terms")),
        *sections.get("approach_phrases", []),
        rf"(?:{outcome_verbs}) (?:\w+ )*{outcome_noun}\b",
        *sections.get("cross_functional", []),
        rf"{end_to_end} (?:{e2e_acts})",
        rf"{translat_stem}(?:{e_endings}) (?:\w+ )?{req_noun} into (?:\w+ )?(?:{deliverables})",
        rf"{stakeholder} (?:{stakeholder_nouns})\b",
        *sections.get("insight_phrases", []),
        rf"{lev['verb']} (?:my |our |the )?\w+ (?:{exp_nouns})\b",
        *sections.get("circle_back", []),
        rf"\b{lev['stem']}(?:{e_endings}) (?:a |the )?(?:{lev['cross_team']} )?{synergy_noun}\b",
        *sections.get("move_needle", []),
        rf"\b(?:{align_verbs}) on (?:{align_nouns})\b",
        *sections.get("compound_register", []),
    ]


CORPORATE_AI_SPEAK = _build_corporate_ai_speak()


def corporate_register_spans(text):
    """Detector check_corporate_ai_speak: each corporate-register phrase, noun readings dropped, overlaps merged (lowered_list_spans)."""
    return lowered_list_spans(text, CORPORATE_AI_SPEAK)


# Patterns _this_chain_reading and the functions after it read, named so the app's build can read them from here.
_THIS_VERB = re.compile(r'^this\s+(?!is\b)\w+')


def _this_chain_reading(text):
    """The longest run of consecutive 'This [verb]' sentences within one paragraph, and its
    sentences, read once per test run."""
    def read():
        worst_run = 0
        worst_sentences = []
        worst_ranges = []
        offset = 0
        for piece in text.split('\n\n'):
            para, start = piece.strip(), offset + len(piece) - len(piece.lstrip())
            offset += len(piece) + 2
            if not para:
                continue
            current, ranges = [], []
            for s, at in zip(split_sentences(para), _sentence_ranges(para)):
                if _THIS_VERB.match(s.strip().lower()):
                    current.append(s.strip())
                    ranges.append(None if at is None else [start + at[0], start + at[1]])
                    if len(current) > worst_run:
                        worst_run = len(current)
                        worst_sentences, worst_ranges = list(current), list(ranges)
                else:
                    current, ranges = [], []
        return worst_run, worst_sentences, worst_ranges
    return _once(("this chains", text), read)


def this_chain_runs(text):
    """Detector this_chain_runs: the longest run of consecutive sentences within a paragraph
    opening on 'This' and a word other than 'is'."""
    return [_this_chain_reading(text)[0]]


COUNTDOWN_NEGATED_VERBS = word_lists.get_list(_word_lists, "countdown_negated_verbs")

COUNTDOWN_SUBJECTS = word_lists.get_list(_word_lists, "countdown_subjects")


def countdown_reveal_spans(text):
    """Detector countdown_reveal_spans/reveal: each run of minimum_negations or more "it wasn't
    X." sentences followed by an "it was Y." reveal.

    Read case-insensitively rather than off a lowercased copy so the sequence
    can be quoted back in the author's own casing. Same pattern, same matches."""
    def read():
        minimum_negations = threshold_value("no-countdown-negation", "minimum_negations")
        pattern = _render_constructed_pattern(
            "countdown_reveal", min_negations=minimum_negations, subjects="|".join(_COUNTDOWN_REVEAL_SUBJECTS),
            denials="|".join(_COUNTDOWN_REVEAL_DENIALS), verbs="|".join(_COUNTDOWN_REVEAL_VERBS),
        )
        return [{"start": m.start(), "end": m.end(), "text": m.group(0)}
                for m in re.finditer(pattern, text, _constructed_pattern_flags("countdown_reveal"))]
    return _once(("countdown reveal", text), read)


def _countdown_subject_reading(text):
    """The longest run of consecutive sentences opening on one subject pronoun and a negated
    verb, its sentences and where they stand, read once per test run."""
    def read():
        negated_verbs = "(?:" + "|".join(COUNTDOWN_NEGATED_VERBS) + ")"
        max_run = 0
        longest, longest_places = [], []
        current, places = [], []
        current_subject = None
        for s, at in zip(split_sentences(text), _sentence_ranges(text)):
            s_lower = s.strip().lower()
            matched_subject = None
            for subj in COUNTDOWN_SUBJECTS:
                if re.match(_render_constructed_pattern("countdown_subject", subject=subj, negated_verbs=negated_verbs), s_lower, _constructed_pattern_flags("countdown_subject")):
                    matched_subject = subj
                    break
            if matched_subject and matched_subject == current_subject:
                current.append(s.strip())
                places.append(at)
            elif matched_subject:
                current_subject = matched_subject
                current, places = [s.strip()], [at]
            else:
                current_subject = None
                current, places = [], []
            if len(current) > max_run:
                max_run = len(current)
                longest, longest_places = list(current), list(places)
        return max_run, longest, longest_places
    return _once(("countdown subject", text), read)


def countdown_subject_run(text):
    """Detector countdown_subject_run/same_subject: the longest run of consecutive sentences
    opening on the same subject pronoun and a negated verb."""
    return [_countdown_subject_reading(text)[0]]


def decide_countdown_same_subject(evidence, text):
    """Test no-countdown-negation/same_subject: only when no-countdown-negation/reveal is clear,
    the run reaches minimum_run. Three, because two consecutive same-subject negations are common
    in opinion writing."""
    if countdown_reveal_spans(text):
        return False
    (run,) = evidence["countdown_subject_run/same_subject"]
    return run >= threshold_value("no-countdown-negation", "minimum_run")


NEGATION_DENSITY_MARKERS = [
    rf"\b{phrase}\b" for phrase in word_lists.get_list(_word_lists, "negation_density_markers")
]


# Patterns _negation_reading and the functions after it read, named so the app's build can read them from here.
_WORD_RE = re.compile(r"\b\w+\b")


def _negation_reading(text):
    """The negation markers, a longer construction and its own not one marker, and the Unicode
    words of the lowered text, read once per test run."""
    def read():
        normalized = normalize_for_regex(text)
        # A longer negation construction and its own not are one marker.
        candidates = [(m.start(), m.end())
                      for pat in NEGATION_DENSITY_MARKERS
                      for m in re.finditer(pat, normalized)]
        matches = [value for _, _, value in _collapse_overlapping_matches(normalized, candidates)]
        return matches, len(_WORD_RE.findall(text.lower()))
    return _once(("negation markers", text), read)


def negation_count(text):
    """Detector negation_count: the explanatory negation markers in the text."""
    return [len(_negation_reading(text)[0])]


def negation_density(text):
    """Detector negation_density: negation markers per 1,000 Unicode words."""
    matches, words = _negation_reading(text)
    return [len(matches) / words * 1000 if words else 0.0]


def decide_negation_density(evidence, text):
    """Test no-negation-density: at least minimum_words Unicode words, minimum_candidates markers
    and maximum_rate_per_1000 or more per 1,000 words."""
    if _negation_reading(text)[1] < threshold_value("no-negation-density", "minimum_words"):
        return False
    (count,), (per_1000,) = evidence["negation_count"], evidence["negation_density"]
    return (count >= threshold_value("no-negation-density", "minimum_candidates")
            and per_1000 >= threshold_value("no-negation-density", "maximum_rate_per_1000"))


def paragraph_lengths(text):
    """Detector paragraph_lengths: the Unicode words of each prose paragraph of at least
    minimum_paragraph_words."""
    minimum_paragraph_words = threshold_value(
        "paragraph-length-uniformity", "minimum_paragraph_words"
    )
    lengths = []
    for para in prose_paragraphs(text):
        words = _WORD_RE.findall(para)
        if len(words) >= minimum_paragraph_words:
            lengths.append(len(words))
    return lengths


def decide_paragraph_uniformity(evidence, text):
    """Test paragraph-length-uniformity: at least minimum_paragraphs counted paragraphs, and the
    coefficient of variation of their lengths below maximum_cv."""
    lengths = evidence["paragraph_lengths"]
    if len(lengths) < threshold_value("paragraph-length-uniformity", "minimum_paragraphs"):
        return False
    avg = sum(lengths) / len(lengths)
    cv = stdev(lengths) / avg if avg else 0
    return cv < threshold_value("paragraph-length-uniformity", "maximum_cv")


# Patterns _is_tidy_structural_core and the functions after it read, named so the app's build can read them from here.
_TIDY_WORD = re.compile(r"\b[\w’'-]+\b")


def _is_tidy_structural_core(sentence):
    minimum_sentence = threshold_value(
        "no-tidy-paragraph-endings", "tidy_minimum_sentence_words"
    )
    maximum_abstract = threshold_value(
        "no-tidy-paragraph-endings", "tidy_maximum_abstract_sentence_words"
    )
    maximum_balanced = threshold_value(
        "no-tidy-paragraph-endings", "tidy_maximum_balanced_sentence_words"
    )
    minimum_clause = threshold_value(
        "no-tidy-paragraph-endings", "tidy_minimum_clause_words"
    )
    maximum_clause = threshold_value(
        "no-tidy-paragraph-endings", "tidy_maximum_clause_words"
    )
    minimum_subject = threshold_value(
        "no-tidy-paragraph-endings", "tidy_minimum_subject_words"
    )
    maximum_subject = threshold_value(
        "no-tidy-paragraph-endings", "tidy_maximum_subject_words"
    )
    words = _TIDY_WORD.findall(sentence)
    if (minimum_sentence <= len(words) <= maximum_abstract
            and TIDY_ABSTRACT_CLOSURE.search(sentence)):
        return True

    if ";" not in sentence or not minimum_sentence <= len(words) <= maximum_balanced:
        return False
    halves = sentence.rstrip(".!?").split(";")
    if len(halves) != 2:
        return False
    for half in halves:
        half_words = _TIDY_WORD.findall(half)
        if not minimum_clause <= len(half_words) <= maximum_clause:
            return False
        linking_verb = TIDY_BALANCED_LINKING_VERB.search(half)
        if linking_verb is None:
            return False
        subject_words = _TIDY_WORD.findall(half[:linking_verb.start()])
        if not minimum_subject <= len(subject_words) <= maximum_subject:
            return False
        if any(word.casefold() in TIDY_SUBORDINATORS for word in subject_words):
            return False
    return True


# Patterns tidy_structural_ending_matches and the functions after it read, named so the app's build can read them from here.
_TIDY_QUOTED = re.compile(r'[“"]([^”"]+)[”"]')


def tidy_structural_ending_matches(sentence):
    """Return exact compact closures, including closures inside quotations."""
    matches = []
    if _is_tidy_structural_core(sentence):
        matches.append(sentence.strip())
    for quoted in _TIDY_QUOTED.findall(sentence):
        candidate = quoted.strip()
        if _is_tidy_structural_core(candidate) and candidate not in matches:
            matches.append(candidate)
    return matches


def _tidy_ending_reading(text):
    """Each prose paragraph's tidy ending (its structural closures, else its last sentence when a
    stock ending matches) and the Unicode words of the text, read once per test run."""
    def read():
        endings = []
        places = []
        for para, start, end in prose_paragraph_regions(text):
            sentences = split_sentences(para)
            if not sentences:
                continue
            last_sentence = sentences[-1]
            last_at = _aligned_in(text, sentences, start, end)[-1]
            last = last_sentence.lower()
            structural_matches = tidy_structural_ending_matches(last_sentence)
            matched_stock_pattern = False
            for pat in TIDY_PARAGRAPH_ENDINGS:
                if re.search(pat, last):
                    matched_stock_pattern = True
                    break
            if structural_matches:
                endings.extend(structural_matches)
                # Each closure within the last sentence's own stretch.
                places.extend(_aligned_in(text, [match], *last_at)[0] if last_at else None for match in structural_matches)
            elif matched_stock_pattern:
                endings.append(last_sentence[:90])
                places.append(_range_at(text, last_sentence[:90], last_at[0]) if last_at else None)
        return endings, len(_WORD_RE.findall(text)), places
    return _once(("tidy endings", text), read)


def tidy_count(text):
    """Detector tidy_count: the tidy paragraph endings in the text."""
    return [len(_tidy_ending_reading(text)[0])]


def tidy_density(text):
    """Detector tidy_density: tidy paragraph endings per 1,000 Unicode words."""
    endings, words, _ = _tidy_ending_reading(text)
    return [len(endings) / words * 1000 if words else 0.0]


def decide_tidy_paragraph_endings(evidence, text):
    """Test no-tidy-paragraph-endings: minimum_candidates endings at maximum_rate_per_1000 or
    more per 1,000 words.

    Counted raw, this flagged 2% of human documents and 0% of generated ones only
    because human documents here average 2.2 times the length. As a rate the
    direction corrects: 9% generated against 6% human at 1.0 per 1000."""
    (count,), (rate,) = evidence["tidy_count"], evidence["tidy_density"]
    return (count >= threshold_value("no-tidy-paragraph-endings", "minimum_candidates")
            and rate >= threshold_value("no-tidy-paragraph-endings", "maximum_rate_per_1000"))


def bland_criticism_spans(text):
    """Detector check_bland_critical_template: each bland critical-template phrase, noun readings dropped, overlaps merged (lowered_list_spans)."""
    return lowered_list_spans(text, BLAND_CRITICAL_TEMPLATE)


def rubric_echo_spans(text):
    """Detector check_rubric_echoing: each rubric-echo phrase, noun readings dropped, overlaps merged (lowered_list_spans)."""
    return lowered_list_spans(text, RUBRIC_ECHO_PATTERNS)


# Patterns _letter_words and the functions after it read, named so the app's build can read them from here.
_NON_LETTER = re.compile(r'[^a-zA-Z\s]')


def _letter_words(text):
    """The words of `text` lowered with everything but ASCII letters and whitespace removed, read
    once per test run."""
    return _once(("letter words", text), lambda: _NON_LETTER.sub('', text.lower()).split())


def mattr_ratios(text):
    """Detector mattr_ratios: the type-token ratio of each sliding window of letter words.

    Texts between the minimum and the window size get one window covering
    the whole text. A window or step below one word is degenerate and
    clamps to one, so a mutated declaration cannot crash the check."""
    words = _letter_words(text)
    if not words:
        return []
    window = min(max(threshold_value("vocabulary-diversity", "window_words"), 1), len(words))
    step = max(threshold_value("vocabulary-diversity", "window_step_words"), 1)
    return [len(set(words[i:i + window])) / window
            for i in range(0, len(words) - window + 1, step)]


def decide_vocabulary_diversity(evidence, text):
    """Test vocabulary-diversity: at least minimum_words letter words, and the mean window
    ratio reaches minimum_mattr."""
    ratios = evidence["mattr_ratios"]
    if len(_letter_words(text)) < threshold_value("vocabulary-diversity", "minimum_words") or not ratios:
        return False
    return sum(ratios) / len(ratios) >= threshold_value("vocabulary-diversity", "minimum_mattr")


def _build_hedging_patterns():
    remains = _alt_group(word_lists.get_list(_word_lists, "hedge_copula_verbs"))
    argued = _alt_group(word_lists.get_list(_word_lists, "hedge_argument_verbs"))
    common = _alt_group(word_lists.get_list(_word_lists, "hedge_common_adjectives"))
    freq_adv = "|".join(word_lists.get_list(_word_lists, "hedge_frequency_adverbs"))
    percep_verbs = "|".join(word_lists.get_list(_word_lists, "hedge_perception_verbs"))
    chg_adv = "|".join(word_lists.get_list(_word_lists, "hedge_change_adverbs"))
    eval_verbs = "|".join(word_lists.get_list(_word_lists, "hedge_evaluation_verbs"))
    dep_words = "|".join(word_lists.get_list(_word_lists, "hedge_dependency_words"))
    emph_parts = "|".join(word_lists.get_list(_word_lists, "hedge_emphasis_participles"))
    diff_adj = "|".join(word_lists.get_list(_word_lists, "hedge_difficulty_adjectives"))
    emph_verbs = "|".join(word_lists.get_list(_word_lists, "hedge_emphasis_verbs"))
    unc_comp = "|".join(word_lists.get_list(_word_lists, "hedge_uncertainty_complements"))
    arg_modals = "|".join(word_lists.get_list(_word_lists, "hedge_argument_modals"))
    neg_comp = "|".join(word_lists.get_list(_word_lists, "hedge_negative_complements"))
    est_parts = "|".join(word_lists.get_list(_word_lists, "hedge_estimation_participles"))
    comm_obj = "|".join(word_lists.get_list(_word_lists, "hedge_common_objections"))
    grp_dets = "|".join(word_lists.get_list(_word_lists, "hedge_group_determiners"))
    grp_nouns = "|".join(word_lists.get_list(_word_lists, "hedge_group_nouns"))
    scope_patterns = [
        rf"\b{row['phrase']}[,.]" if row["require_punctuation"] else rf"\b{row['phrase']}\b"
        for row in word_lists.get_rows(_word_lists, "hedge_scope_phrases")
    ]
    contrast_patterns = [
        rf"\b{row['first']}\b.*\b{row['second']}\b"
        for row in word_lists.get_rows(_word_lists, "hedge_contrast_phrases")
    ]
    qualifying_sections = _rows_by_section(
        word_lists.get_rows(_word_lists, "hedge_qualifying_phrases"),
        lambda row: rf"\b{row['phrase']}\b",
    )
    return [
        *(rf"\b{phrase}\b" for phrase in word_lists.get_alternatives(_word_lists, "hedge_opening_phrases")),
        rf"\bis (?:{freq_adv}) (?:{percep_verbs})\b",
        rf"\bis (?:{chg_adv}) (?:{eval_verbs})\b",
        rf"\bis (?:{dep_words}) on\b",
        rf"\bcannot be (?:{emph_parts})\b",
        rf"\bis (?:{diff_adj}) to (?:{emph_verbs})\b",
        rf"\b{remains} (?:{unc_comp})\b",
        rf"\bit (?:{arg_modals}) be {argued}\b",
        *qualifying_sections.get("could_be_said", []),
        rf"\bis not (?:{neg_comp})\b",
        rf"\bis (?:{est_parts})\b",
        *contrast_patterns,
        rf"\ba {common} (?:{comm_obj}) is\b",
        *qualifying_sections.get("modal_adverbs", []),
        rf"\b(?:{grp_dets}) (?:{grp_nouns})\b",
        *qualifying_sections.get("case_qualifiers", []),
        *scope_patterns,
    ]


HEDGING_PATTERNS = _build_hedging_patterns()


SECTION_HEADING = r"^ {0,3}(?:(?:[-+*]|\d+[.)])[ \t]+)?(" + _ATX_HEADING_MARK + r"{1,6})[ \t]+\S"
# The line under a setext heading.
SETEXT_HEADING_UNDERLINE = r"^ {0,3}(?:" + _SETEXT_LEVEL_ONE_MARK + "+|" + _SETEXT_LEVEL_TWO_MARK + r"+)[ \t]*$"
SECTION_NON_PARAGRAPH = r"^ {0,3}(?:>|(?:[-+*]|\d+[.)])(?:[ \t]|$)|(?:-{3,}|\*{3,}|_{3,})[ \t]*$)"


def markdown_line_structure(source):
    """Lines of `source`, the line numbers inside code, and the lines that underline a heading."""
    lines = source.split("\n")
    fences, indented = _parenthetical_heading_code(source)
    code_ranges = fences + indented
    code_lines = set()
    cursor = 0
    for line_number, line in enumerate(lines):
        start, end = cursor, cursor + len(line)
        if any(start < range_end and end > range_start for range_start, range_end in code_ranges):
            code_lines.add(line_number)
        cursor = end + 1
    # A `===` or `---` line under paragraph text underlines a heading; it is not a divider.
    underlines = {
        line_number for line_number in range(1, len(lines))
        if re.match(SETEXT_HEADING_UNDERLINE, lines[line_number])
        and lines[line_number - 1].strip()
        and not re.match(SECTION_HEADING, lines[line_number - 1])
        and not re.match(SECTION_NON_PARAGRAPH, lines[line_number - 1])
        and line_number not in code_lines and line_number - 1 not in code_lines
    }
    return lines, code_lines, underlines


# Markdown tables (PD-354, PD-355). A row is a line bordered by pipes, or a line with a pipe in a
# block that has a delimiter line. A quoted table counts; a table inside code does not. The app uses the
# same rule in tableRowNumbers.
_TABLE_QUOTE_PREFIX_RE = re.compile(r"^[ \t]*(?:>[ \t]*)+")
_TABLE_BORDERED_ROW_RE = re.compile(r"^[ \t]*\|.*\|[ \t\r]*$")
_TABLE_DELIMITER_RE = re.compile(
    r"^[ \t]*\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t\r]*$")
_TABLE_CELL_BORDER_RE = text_rules._TABLE_CELL_BORDER_RE  # written in text_rules.py
# "* * *" opens like a list item and is a break line, so it is not one (PD-354 names list items).
# A thematic break: three or more of one of "-", "*" or "_", spaces allowed between them.
_SPACED_BREAK_RE = re.compile(r"^\s*([-*_])[ \t]*(?:\1[ \t]*){2,}\s*$")


def _unquoted_line(line):
    """`line` without its blockquote markers."""
    return _TABLE_QUOTE_PREFIX_RE.sub("", line)


def _table_cell_count(body):
    """How many cells a table line has, its border pipes left out."""
    inner = body.strip()
    if inner.startswith("|"):
        inner = inner[1:]
    if inner.endswith("|") and not inner.endswith("\\|"):
        inner = inner[:-1]
    return len(_TABLE_CELL_BORDER_RE.split(inner))


def table_row_numbers(lines, code_lines):
    """The numbers of the lines that are rows of a markdown table, delimiter lines included."""
    rows = set()
    bodies = [_unquoted_line(line) for line in lines]
    for number, body in enumerate(bodies):
        if "|" not in body or number in code_lines:
            continue
        if _TABLE_BORDERED_ROW_RE.match(body):
            rows.add(number)
        if (number > 0 and number - 1 not in code_lines and "|" in bodies[number - 1]
                and _TABLE_DELIMITER_RE.match(body)
                and _table_cell_count(body) == _table_cell_count(bodies[number - 1])):
            rows.update((number - 1, number))
            following = number + 1
            while (following < len(bodies) and following not in code_lines
                   and "|" in bodies[following]):
                rows.add(following)
                following += 1
    return rows


@lru_cache(maxsize=8)
def lone_table_dash_offsets(text):
    """PD-355: where an em dash is the only thing in a table cell. Cached: the detector and
    the bridge both read it for one text."""
    if "|" not in text or "\u2014" not in text:
        return frozenset()
    lines, code_lines, _ = markdown_line_structure(text)
    rows = table_row_numbers(lines, code_lines)
    offsets = set()
    cursor = 0
    for number, line in enumerate(lines):
        if number in rows and "\u2014" in line:
            body_start = len(line) - len(_unquoted_line(line))
            borders = [body_start - 1]
            borders += [m.start() for m in _TABLE_CELL_BORDER_RE.finditer(line, body_start)]
            borders.append(len(line))
            for left, right in zip(borders, borders[1:]):
                cell = line[left + 1:right]
                if cell.strip() == "\u2014":
                    offsets.add(cursor + left + 1 + cell.index("\u2014"))
        cursor += len(line) + 1
    return frozenset(offsets)


# Patterns _section_scaffolding_reading and the functions after it read, named so the app's build can read them from here.
_THEMATIC_BREAK = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")
_HEADING_MARKER = re.compile(r'^#+\s*')
_PUNCTUATION_ONLY = re.compile(r'^[#*_\-=~`>|]+$')
# The deepest level a document's first heading may sit at (##), and how many levels one heading may go below the
# heading before it.
SECTION_SCAFFOLDING_FIRST_HEADING_MAXIMUM_LEVEL = 2
SECTION_SCAFFOLDING_MAXIMUM_LEVEL_STEP = 1


def _section_scaffolding_reading(text):
    """The front-matter-stripped lines, the lines inside code, how often each short label
    repeats, and the heading-structure finds: each divider directly before a heading, a first
    heading deeper than level two, and each heading more than one level below the one before.
    Read once per test run."""
    def read():
        source = strip_front_matter(text)
        lines, code_lines, underlines = markdown_line_structure(source)
        # Where each line starts in `text`.
        starts, at = [], len(text) - len(source)
        for line in lines:
            starts.append(at)
            at += len(line) + 1
        heading_pattern = re.compile(SECTION_HEADING)
        headings = []
        dividers = []
        divider_places = []
        for line_number, line in enumerate(lines):
            if line_number in code_lines:
                continue
            heading = heading_pattern.match(line)
            if heading:
                level = len(heading.group(1))
            elif line_number + 1 in underlines:
                level = 1 if lines[line_number + 1].strip().startswith(_SETEXT_LEVEL_ONE_MARK) else 2
            else:
                continue
            headings.append((line_number, level, line.strip()))

            previous_line = line_number - 1
            while previous_line >= 0 and not lines[previous_line].strip():
                previous_line -= 1
            if (previous_line >= 0 and previous_line not in underlines
                    and _THEMATIC_BREAK.fullmatch(lines[previous_line])):
                dividers.append(
                    "\n".join(lines[previous_line:line_number + 1])
                )
                divider_places.append([starts[previous_line], starts[line_number] + len(line)])

        def heading_place(line_number):
            line = lines[line_number]
            start = starts[line_number] + len(line) - len(line.lstrip())
            return [start, start + len(line.strip())]

        deep_starts = [headings[0][2]] if headings and headings[0][1] > SECTION_SCAFFOLDING_FIRST_HEADING_MAXIMUM_LEVEL else []
        deep_start_places = [heading_place(headings[0][0])] if deep_starts else []
        skipped = [current for previous, current in zip(headings, headings[1:]) if current[1] > previous[1] + SECTION_SCAFFOLDING_MAXIMUM_LEVEL_STEP]
        skipped_levels = [current[2] for current in skipped]
        skipped_level_places = [heading_place(current[0]) for current in skipped]

        counts = {}
        table_rows = table_row_numbers(lines, code_lines) if "|" in source else ()
        for line_number, line in enumerate(lines):
            # Mae, 2026-09-14: a line repeated inside code is not a section label.
            if line_number in code_lines:
                continue
            # PD-354: a list item or a table cell is not a section label.
            body = _unquoted_line(line)
            if line_number in table_rows or (
                    LIST_ITEM_PREFIX_RE.match(body) and not _SPACED_BREAK_RE.match(body)):
                continue
            stripped = line.strip()
            # Strip leading markdown heading markers
            stripped = _HEADING_MARKER.sub('', stripped)
            normalised = stripped.lower().strip()
            # Skip empty lines and lines that are only punctuation/markdown markers
            if not normalised or _PUNCTUATION_ONLY.match(normalised):
                continue
            # Only count short lines: these are labels, not prose
            if len(normalised) < threshold_value(
                    "no-section-scaffolding", "maximum_label_characters"):
                counts[normalised] = counts.get(normalised, 0) + 1
        return {"lines": lines, "code_lines": code_lines, "counts": counts, "dividers": dividers,
                "deep_starts": deep_starts, "skipped_levels": skipped_levels, "starts": starts,
                "places": {"dividers": divider_places, "deep_starts": deep_start_places,
                           "skipped_levels": skipped_level_places}}
    return _once(("no-section-scaffolding", text), read)


def section_label_max(text):
    """Detector section_label_max/repeated: how often the most repeated short label line
    appears, lines inside code skipped."""
    return [max(_section_scaffolding_reading(text)["counts"].values(), default=0)]


def section_divider_count(text):
    """Detector section_divider_count/divider: the dividers directly before a heading."""
    return [len(_section_scaffolding_reading(text)["dividers"])]


def section_deep_count(text):
    """Detector section_deep_count/deep_start: 1 when the first heading is deeper than level two."""
    return [len(_section_scaffolding_reading(text)["deep_starts"])]


def section_jump_count(text):
    """Detector section_jump_count/skipped_level: the headings more than one level below the
    heading before them."""
    return [len(_section_scaffolding_reading(text)["skipped_levels"])]


MODAL_QUALIFIERS = set(word_lists.get_list(_word_lists, "modal_qualifiers"))


# "a can of paint", "with all his might": a modal spelt like a noun is the noun
# after an article or a possessive. A demonstrative is left out: "This can
# possibly be fixed" and "the tool that can" carry the modal. The sentence's
# shape decides first; the skill's tagger breaks the tie for an adjective
# before it. The app uses the same rule in readsAsModalNoun.
_MODAL_NOUN_WORDS = frozenset(word_lists.get_list(_word_lists, "modal_noun_forms"))


def _reads_as_modal_noun(text, start, end):
    """Whether the modal at text[start:end] is the noun spelt the same way."""
    if text[start:end].lower() not in _MODAL_NOUN_WORDS:
        return False
    sentence_start, sentence = _sentence_around(text, start)
    tokens = _tag_sentence(sentence)
    index = next((k for k, (_, _, offset) in enumerate(tokens) if offset == start - sentence_start), -1)
    if index <= 0 or not tokens[index - 1][0][:1].isalpha():
        return False
    before, before_tag, _ = tokens[index - 1]
    if before.lower() in ARTICLES_AND_POSSESSIVES:
        return True
    return before_tag == "JJ" and tokens[index][1] == "NN"


# Patterns _modal_stack_reading and the functions after it read, named so the app's build can read them from here.
_MODAL_WORD = re.compile(r"[A-Za-z']+")


def _modal_stack_reading(text):
    """Each sentence stacking minimum_per_sentence modal/frequency qualifiers: `(span, sentence)`."""
    def read():
        minimum_per_sentence = threshold_value("no-modal-stacks", "minimum_per_sentence")
        found = []
        cursor = 0
        for sentence in split_sentences(text):
            span = located_span(text, sentence, cursor)
            cursor = span["end"]
            # "may" counts only in lowercase so the month stays out.
            hits = [
                m.group()
                for m in _MODAL_WORD.finditer(sentence)
                if (m.group().lower() in MODAL_QUALIFIERS or m.group() == "may")
                and not _reads_as_modal_noun(sentence, m.start(), m.end())
            ]
            if len(hits) >= minimum_per_sentence:
                found.append((span, sentence))
        return found
    return _once(("modal stacks", text), read)


def modal_sentence_spans(text):
    """Detector modal_sentence_spans: each sentence stacking minimum_per_sentence bare
    modal/frequency qualifiers."""
    return [span for span, _ in _modal_stack_reading(text)]


# Patterns _heading_one_liner_reading and the functions after it read, named so the app's build can read them from here.
_ATX_HEADING_BLOCK = re.compile(r'^#{1,6}\s+\S')


def _stripped_blocks(text):
    """Each block of `text` between blank-line breaks ('\\n\\n'), stripped, with where it starts: `(block, start)`,
    the empty ones left out. Positions are read as the split goes, never searched for."""
    blocks, at = [], 0
    for piece in text.split('\n\n'):
        block = piece.strip()
        if block:
            blocks.append((block, at + len(piece) - len(piece.lstrip())))
        at += len(piece) + 2
    return blocks


def _heading_one_liner_reading(text):
    """Each one-sentence paragraph directly under a one-line heading: `(span, heading_span)`, the paragraph's place
    and the heading's words' place (after its # marker), both by position in `text`."""
    def read():
        blocks = _stripped_blocks(text)
        found = []
        for i, (block, block_at) in enumerate(blocks[:-1]):
            if '\n' in block or not _ATX_HEADING_BLOCK.match(block):
                continue
            following, following_at = blocks[i + 1]
            first_line = following.split('\n', 1)[0].lstrip()
            if _BLOCK_NON_PROSE.match(first_line):
                continue
            if '\n' in following:
                continue
            if len(split_sentences(following)) == 1:
                heading = _HEADING_MARKER.sub('', block)
                heading_at = block_at + len(block) - len(heading)
                found.append(({"start": following_at, "end": following_at + len(following), "text": following},
                              {"start": heading_at, "end": block_at + len(block), "text": heading}))
        return found
    return _once(("heading one-liners", text), read)


def heading_one_liner_spans(text):
    """Detector heading_one_liner_spans: each one-sentence, one-line paragraph that follows a
    one-line heading."""
    return [span for span, _ in _heading_one_liner_reading(text)]


# The longest stretch of a sentence Shallow headings quotes; a longer one is cut there and ends with an ellipsis.
HEADING_ONE_LINER_QUOTE_CHARACTERS = 120
# The quotes that make one finding, for a test that quotes more than one per finding: Shallow headings quotes a
# heading and its sentence. A shortened list keeps them together.
QUOTES_PER_FINDING = {"no-heading-one-liners": 2}


# British and American spelling families that genuinely alternate.  Words whose
# American form is also an ordinary British word with its own sense (tyre/tire,
# kerb/curb, cheque/check, draught/draft, licence/license, practise/practice,
# storey/story, programme/program, judgement/judgment, learnt/learned) are left
# out: counting them would manufacture a mixture that is not there.
_ISE_STEMS = tuple(word_lists.get_list(_word_lists, "spelling_ise_stems"))
_OUR_STEMS = tuple(word_lists.get_list(_word_lists, "spelling_our_stems"))
_RE_STEMS = tuple(word_lists.get_list(_word_lists, "spelling_re_stems"))
_OGUE_STEMS = tuple(word_lists.get_list(_word_lists, "spelling_ogue_stems"))
# PD-403 (2026-11-29): the forms of the ten families that once flagged any ending, each held by its
# ending after the part: the lowercase entries of /usr/share/dict/words and the words written in
# lowercase in the evaluation corpora, their regular inflections found in the reviews' inputs,
# and the real forms a reading of those inputs found. The British and American forms share the ending,
# except a pair (British, American), where the ending takes a second change (haemoglobinaemia, PD-406).
def _open_family_endings():
    by_stem = {}
    for row in word_lists.get_rows(_word_lists, "spelling_open_family_endings"):
        ending = row["ending"] or ""
        if "american_ending" in row:
            ending = (ending, row["american_ending"])
        by_stem.setdefault(row["stem"], []).append(ending)
    return {stem: tuple(endings) for stem, endings in by_stem.items()}


_OPEN_FAMILY_ENDINGS = _open_family_endings()
# British ending after "manoeuvr", American ending after "maneuver".
_MANOEUVRE_ENDINGS = tuple(
    (row["british"], row["american"] or "")
    for row in word_lists.get_rows(_word_lists, "spelling_manoeuvre_endings")
)
_DOUBLE_L_STEMS = tuple(word_lists.get_list(_word_lists, "spelling_double_l_stems"))

def _whole_word(british, american, endings, exceptions=(), converts=None):
    """A family whose differing part starts the word (haemo, hemo)."""
    return {"british": british, "american": american, "forms": (((), endings),), "exceptions": exceptions,
            "converts": converts}


_SECOND_CHANGE = re.compile(
    r"^(.*[iy])s(" + "|".join(word_lists.get_list(_word_lists, "spelling_ise_second_change_endings")) + r")$"
)


def _open(british, american):
    """A family that once flagged any ending, now its listed forms (PD-403). PD-406: where an ending has
    both its -is-/-ys- and -iz-/-yz- spellings listed, the pair gives a British -ise/-yse word both
    changes (anaesthetise → anesthetize, haemolyse → hemolyze). The pairs' order keeps what the
    first pair for a side decides: an American -ize word keeps -ize in British (Oxford spelling); an
    American -yze word takes -yse, which British always writes; British -yses keeps -yses, since it is
    also the plural noun (haemolyses → hemolyses), while American -yzes, only the verb, takes -yses."""
    listed = _OPEN_FAMILY_ENDINGS[british]
    endings, paired = [], set()
    for ending in listed:
        match = isinstance(ending, str) and _SECOND_CHANGE.match(ending)
        z = f"{match[1]}z{match[2]}" if match else None
        if z not in listed:
            continue
        s_pair, z_pair, mixed = (ending, ending), (z, z), (ending, z)
        if ending.endswith("yses"): endings += [s_pair, mixed, z_pair]
        elif match[1].endswith("y"): endings += [mixed, z_pair, s_pair]
        else: endings += [z_pair, mixed, s_pair]
        paired |= {ending, z}
    return _whole_word(british, american, tuple(endings) + tuple(e for e in listed if e not in paired))


def _one_off(british, american, misspelt=()):
    """A family of one word, which takes a plural and a few suffixes (grey, gray). The button converts every
    form it flags except those whose ending makes a misspelling in both conventions (pyjamass, scepticical)."""
    endings = ("", *word_lists.get_list(_word_lists, "spelling_one_off_endings"))
    return _whole_word(british, american, endings,
                       converts=tuple(ending for ending in endings if ending not in misspelt) if misspelt else None)


# One row per spelling family, in the order of BRITISH_SPELLINGS and
# AMERICAN_SPELLINGS. "british" and "american" are the part each convention
# spells differently; each of "forms" is the stems that come before it (none
# when it starts the word) and the endings that may follow it (None: any
# letters), which decide what is flagged. "exceptions" are words, in either
# spelling, that have no counterpart in any use: flagged, with no button.
# "converts" are the endings after the British part of
# the British words the button respells, and the American words they
# respell to (None: every flagged word). An ending may be a pair, British
# then American, where the two spellings' endings differ (manoeuvre,
# maneuver; centre, center): a form converts to the first pair whose side
# in its own convention is its ending, so a second spelling listed later
# (manoeuvreable) converts to the other convention's usual
# form. The app respells a word from these rows.
def _regular_spelling_families():
    # Only colourist and humourist take the alternating form before -ist.
    # PD-407 keeps British centring first for American centering.
    forms_by_family = {
        "family_ise": ((_ISE_STEMS, tuple(word_lists.get_list(_word_lists, "spelling_ise_endings"))),),
        "family_yse": ((tuple(word_lists.get_list(_word_lists, "spelling_yse_stems")),
                        tuple(word_lists.get_list(_word_lists, "spelling_yse_endings"))),),
        "family_our": ((_OUR_STEMS, ("", *word_lists.get_list(_word_lists, "spelling_our_endings"))),
                       (tuple(word_lists.get_list(_word_lists, "spelling_colourist_stems")),
                        tuple(word_lists.get_list(_word_lists, "spelling_colourist_endings")))),
        "family_re": ((tuple(word_lists.get_list(_word_lists, "spelling_centring_stems")),
                       tuple((row["british"], row["american"]) for row in word_lists.get_rows(_word_lists, "spelling_centring_endings"))),
                      (_RE_STEMS, tuple(
                          (row["british"], row["american"] or "")
                          for row in word_lists.get_rows(_word_lists, "spelling_re_endings")
                      ))),
        "family_ogue": ((_OGUE_STEMS, ("", "s")),),
        "family_double_l": ((_DOUBLE_L_STEMS, tuple(word_lists.get_list(_word_lists, "spelling_double_l_endings"))),),
    }
    for row in word_lists.get_rows(_word_lists, "spelling_alternating_parts"):
        yield {
            "british": row["british"],
            "american": row["american"] or "",
            "forms": forms_by_family[row["family"]],
            "exceptions": (row["exception"],) if row["exception"] else (),
            "converts": None,
        }


def _open_spelling_families():
    # The anem and fet stems also occur in unrelated words such as anemone and fetch.
    endings_by_source = {
        "spelling_anaemia_endings": tuple(word_lists.get_list(_word_lists, "spelling_anaemia_endings")),
        "spelling_foetus_endings": tuple(word_lists.get_list(_word_lists, "spelling_foetus_endings")),
    }
    for row in word_lists.get_rows(_word_lists, "spelling_open_family_stems"):
        british, american = row["british"], row["american"]
        source = row["endings_source"]
        if source is None:
            yield _open(british, american)
        else:
            yield _whole_word(british, american, endings_by_source[source])


SPELLING_FAMILIES = (
    *_regular_spelling_families(),
    *_open_spelling_families(),
    # PD-402 and PD-376 keep the usual British form first when two forms convert to one.
    *(
        _whole_word(
            row["british"],
            row["american"],
            tuple(("r" + british, "er" + american) for british, american in _MANOEUVRE_ENDINGS)
            + tuple((row["british"], row["american"]) for row in word_lists.get_rows(_word_lists, "spelling_manoeuvre_ing_endings")),
        )
        for row in word_lists.get_rows(_word_lists, "spelling_manoeuvre_stems")
    ),
    *(_one_off(row["british"], row["american"], (row["misspelt"],) if row["misspelt"] else ())
      for row in word_lists.get_rows(_word_lists, "spelling_single_word_pairs")),
)


def _spelling_patterns(american):
    """Build one convention's regex list from SPELLING_FAMILIES; `american` picks the spelling side."""
    def one(stems, part, endings):
        # A pair is (British, American); keep one convention's side, each ending once.
        endings = tuple(dict.fromkeys(e if isinstance(e, str) else e[1 if american else 0] for e in endings))
        if not stems:
            # A word that may stand bare takes its endings as an optional group.
            rest = [ending for ending in endings if ending]
            return part + f"(?:{'|'.join(rest)})" + ("?" if len(rest) < len(endings) else "")
        return f"(?:{'|'.join(stems)})" + part + f"(?:{'|'.join(endings)})"
    patterns = []
    for family in SPELLING_FAMILIES:
        part = family["american" if american else "british"]
        forms = [one(stems, part, endings) for stems, endings in family["forms"]]
        patterns.append(rf"\b{forms[0]}\b" if len(forms) == 1 else rf"\b(?:{'|'.join(forms)})\b")
    return patterns


BRITISH_SPELLINGS = _spelling_patterns(american=False)
AMERICAN_SPELLINGS = _spelling_patterns(american=True)

# A multiword capitalised name or title ("Australian Labor Party", "The Color
# Purple"). Mae, 2026-09-14: a spelling inside one is neither flagged nor
# counted. A lone sentence-initial capital ("Labor disputes ended.") still
# counts. structural.ts `protectedSpellingNameOrTitle` is the twin.
_SPELLING_NAME_WORD = r"[A-Z](?:[^\W\d_]|['’-])*"
_spelling_name_joiners = "|".join(word_lists.get_list(_word_lists, "spelling_name_joiners"))
SPELLING_NAME_RUN = re.compile(
    rf"\b{_SPELLING_NAME_WORD}(?:\s+(?:{_spelling_name_joiners}))?"
    rf"\s+{_SPELLING_NAME_WORD}(?:\s+{_SPELLING_NAME_WORD})*\b"
)


def _spelling_matches(text, prose, patterns):
    """Spelling matches in `prose`, leaving out any inside a name in `text`: `(start, end, slice)`
    with the positions in the text and the slice from the lowered prose. The matches are found
    in the lowered prose and carried back to the text before the names are compared, since
    lower() can lengthen a character ("İ" becomes two)."""
    lowered = prose.lower()
    names = [match.span() for match in SPELLING_NAME_RUN.finditer(text)]
    candidates = [
        (match.start(), match.end())
        for pattern in patterns
        for match in re.finditer(pattern, lowered)
    ]
    merged = _collapse_overlapping_matches(lowered, candidates)
    return [
        (span["start"], span["end"], match)
        for span, (_, _, match) in zip(lowered_source_spans(prose, merged), merged)
        if not any(name_start <= span["start"] and span["end"] <= name_end
                   for name_start, name_end in names)
    ]


def _spelling_reading(text, patterns):
    """One convention's spellings in the text's prose, read once per test run."""
    return _once(("spellings", tuple(patterns), text), lambda: _spelling_matches(
        text, mask_non_prose_preserving_quotes(text), patterns))


def british_spans(text):
    """Detector british_spans: each British spelling in the prose, outside names."""
    return [{"start": start, "end": end, "text": text[start:end]}
            for start, end, _ in _spelling_reading(text, BRITISH_SPELLINGS)]


def american_spans(text):
    """Detector american_spans: each American spelling in the prose, outside names."""
    return [{"start": start, "end": end, "text": text[start:end]}
            for start, end, _ in _spelling_reading(text, AMERICAN_SPELLINGS)]


def decide_mixed_spelling(evidence, text):
    """Test no-mixed-spelling-conventions: both conventions are found."""
    return bool(evidence["british_spans"]) and bool(evidence["american_spans"])


# Single source for the pair-span cap: the compiled constant (dumped for the
# TypeScript engine) and the CHECK_THRESHOLDS entry both read this variable,
# so the regex and the published threshold cannot drift apart.
_FALSE_RANGE_MAXIMUM_PAIR_CHARACTERS = 70


def _false_range_pair_re(cap):
    if cap < 1:
        return None
    return re.compile(
        _render_constructed_pattern("false_range_pair", cap=cap, stops=_FALSE_RANGE_STOPS),
        _constructed_pattern_flags("false_range_pair"),
    )


FALSE_RANGE_PAIR = _false_range_pair_re(_FALSE_RANGE_MAXIMUM_PAIR_CHARACTERS)


def _false_range_reading(text):
    """Each sentence stacking minimum_pairs_per_sentence from-to pairs: `(span, sentence)`."""
    def read():
        minimum_pairs = threshold_value("no-false-ranges", "minimum_pairs_per_sentence")
        cap = threshold_value(
            "no-false-ranges", "maximum_pair_characters",
        )
        pair_re = (
            FALSE_RANGE_PAIR
            if cap == _FALSE_RANGE_MAXIMUM_PAIR_CHARACTERS
            else _false_range_pair_re(cap)
        )
        found = []
        cursor = 0
        if pair_re is None:
            return []
        for sentence in split_sentences(text):
            span = located_span(text, sentence, cursor)
            cursor = span["end"]
            if len(pair_re.findall(sentence)) >= minimum_pairs:
                found.append((span, sentence))
        return found
    return _once(("false ranges", text), read)


def range_sentence_spans(text):
    """Detector range_sentence_spans: each sentence stacking minimum_pairs_per_sentence from-to
    pairs of at most maximum_pair_characters."""
    return [span for span, _ in _false_range_reading(text)]


TITLE_CASE_MINOR_WORDS = set(word_lists.get_list(_word_lists, "title_case_minor_words"))


# Mae, 2026-09-14: a heading inside a blockquote counts.
TITLE_CASE_HEADING = r"^ {0,3}(?:>[ \t]*)*(?:(?:[-+*]|\d+[.)])[ \t]+)?" + _ATX_HEADING_MARK + r"{1,6}[ \t]+(\S.*)$"


def heading_titles(text):
    """Each heading's title outside code: `#` headings, also in list items, and underlined headings."""
    return [title for title, _ in heading_title_places(text)]


def heading_title_places(text):
    """Each heading's title outside code (heading_titles) with where it stands in `text`: `(title, [start, end])`."""
    lines, code_lines, underlines = markdown_line_structure(text)
    titles = []
    line_start = 0
    for line_number, line in enumerate(lines):
        start, line_start = line_start, line_start + len(line) + 1
        if line_number in code_lines or line_number in underlines:
            continue
        heading = re.match(TITLE_CASE_HEADING, line)
        if heading:
            raw = heading.group(1)
            at = start + heading.start(1) + len(raw) - len(raw.lstrip())
        elif line_number + 1 in underlines:
            raw = line
            at = start + len(raw) - len(raw.lstrip())
        else:
            continue
        title = raw.strip()
        titles.append((title, [at, at + len(title)]))
    return titles


# Patterns title_word and the functions after it read, named so the app's build can read them from here.
_TITLE_WORD_EDGES = re.compile(r"^[^\w'’-]+|[^\w'’-]+$")


def title_word(word):
    """A heading word without its outer punctuation, so `T.o` never reads as `To`."""
    return _TITLE_WORD_EDGES.sub("", word)




def title_heading_spans(text):
    """Detector title_heading_spans: each title-case heading's title, where the heading stands."""
    return [{"start": at[0], "end": at[1], "text": text[at[0]:at[1]]} for _, at in _title_case_reading(text)]


# Patterns _title_case_reading and the functions after it read, named so the app's build can read them from here.
_HEADING_SENTENCE_END = re.compile(r"[.!?][\"”')\]]*$")


_HEADING_ABBREV_RE = re.compile(
    r"^(?:[^\W\d_]\.){2,}$|^[^\W\d_]\.$|^(?:"
    + "|".join(word_lists.get_list(_word_lists, "heading_abbreviations"))
    + r")\.$",
    re.IGNORECASE,
)


def _title_case_reading(text):
    """Each heading title written in title case, read once per test run."""
    def read():
        minimum_heading_words = threshold_value(
            "no-title-case-headings", "minimum_heading_words"
        )
        matches = []
        for title, at in heading_title_places(text):
            words = title.split()
            if len(words) < minimum_heading_words:
                continue
            capitalised_minor = False
            lowercase_word = False
            ordinary_capitals = 0
            # A word inside a multi-word known name ("United States") is that name; a
            # citation chip's count ("Times+2") is not part of the name.
            name_phrase_words = set()
            for length in range(2, 6):
                for first in range(len(words) - length + 1):
                    phrase = " ".join(re.sub(r"\+\d+$", "", title_word(w)).casefold() for w in words[first:first + length])
                    if phrase in KNOWN_SOURCE_NAMES:
                        name_phrase_words.update(range(first, first + length))
            for index, word in enumerate(words[1:], start=1):
                if words[index - 1].endswith(":"):
                    continue
                # Mae, 2026-09-14: a word opening a new sentence inside the heading
                # is not title-case evidence; an abbreviation does not end a sentence.
                previous = words[index - 1]
                if _HEADING_SENTENCE_END.search(previous) and not _HEADING_ABBREV_RE.match(
                        re.sub(r"[\"”')\]]+$", "", previous)):
                    continue
                bare = title_word(word)
                if not bare[:1].isalpha():
                    continue
                if not bare[:1].isupper():
                    # Mae, 2026-09-14 (PRODUCT.md C3): lowercase minor words are
                    # still title case ("How to Build a Better Team"); only a
                    # lowercase ordinary word makes the heading sentence case.
                    if bare.casefold() not in TITLE_CASE_MINOR_WORDS:
                        lowercase_word = True
                    continue
                # A multi-letter word in full capitals is an acronym and owns its
                # capitals, minor word or not ("AS levels"); so does "I".
                if bare == "I" or (len(bare) > 1 and bare == bare.upper()):
                    continue
                if bare.casefold() in TITLE_CASE_MINOR_WORDS:
                    capitalised_minor = capitalised_minor or index < len(words) - 1
                elif bare.casefold() not in KNOWN_SOURCE_NAMES and index not in name_phrase_words:
                    ordinary_capitals += 1
            if capitalised_minor or (not lowercase_word and ordinary_capitals >= 2):
                matches.append((title, at))
        return matches
    return _once(("title case headings", text), read)


def blank_line_paragraphs(text):
    """Each paragraph between blank lines (`text.split("\\n\\n")`), stripped, with where it starts."""
    cursor = 0
    for part in text.split("\n\n"):
        start = cursor + len(part) - len(part.lstrip())
        cursor += len(part) + 2
        if part.strip():
            yield start, part.strip()


def _hedge_reading(text):
    """Each paragraph's hedges, matched in the lowered paragraph: `(paragraph start, paragraph,
    [(start, end, slice)])`. A match inside another is the same construction; a partial overlap
    is a second one."""
    def read():
        reading = []
        for start, para in blank_line_paragraphs(text):
            para_lower = para.lower()
            candidates = [match for pat in HEDGING_PATTERNS
                          for match in re.finditer(pat, para_lower)]
            candidates.sort(key=lambda match: (match.start(), -match.end()))
            furthest_end = -1
            accepted = []
            for match in candidates:
                # Nested lexical matches are one construction; partial overlaps
                # are distinct and must survive the density gate.
                if match.end() <= furthest_end:
                    continue
                furthest_end = match.end()
                accepted.append((match.start(), match.end(), match.group(0)))
            reading.append((start, para, accepted))
        return reading
    return _once(("hedges", text), read)


def hedge_spans(text):
    """Detector check_hedging_density: each impersonal hedge, read paragraph by paragraph."""
    return [
        {"start": start + span["start"], "end": start + span["end"], "text": span["text"]}
        for start, para, accepted in _hedge_reading(text)
        for span in lowered_source_spans(para, accepted)
    ]


def _build_notability_claims():
    indep_adj = _alt_group(word_lists.get_list(_word_lists, "notability_independent_adjectives"))
    indep_cov = "|".join(word_lists.get_alternatives(_word_lists, "notability_independent_coverage"))
    outlets = word_lists.get_map(_word_lists, "notability_outlet_nouns")
    cov_scope = "|".join(word_lists.get_list(_word_lists, "notability_coverage_scope"))
    scale_adj = _alt_group(word_lists.get_list(_word_lists, "notability_scale_adjectives"))
    att = word_lists.get_map(_word_lists, "notability_attention_frames")
    att_adj = "|".join(word_lists.get_list(_word_lists, "notability_attention_adjectives"))
    cited = _alt_group(word_lists.get_list(_word_lists, "notability_citation_verbs"))
    cov_verbs = "|".join(word_lists.get_list(_word_lists, "notability_coverage_verbs"))
    cov_preps = "|".join(word_lists.get_list(_word_lists, "notability_coverage_prepositions"))
    cov_quant = "|".join(word_lists.get_list(_word_lists, "notability_coverage_quantifiers"))
    aud_quant = "|".join(word_lists.get_list(_word_lists, "notability_audience_quantifiers"))
    aud_nouns = "|".join(word_lists.get_alternatives(_word_lists, "notability_audience_nouns"))
    media_nouns = "|".join(word_lists.get_alternatives(_word_lists, "notability_media_nouns"))
    media_adj = "|".join(word_lists.get_list(_word_lists, "notability_media_adjectives"))
    pres_verbs = "|".join(word_lists.get_alternatives(_word_lists, "notability_presence_verbs"))
    cite_joiners = "|".join(word_lists.get_list(_word_lists, "citation_list_joiners"))
    trade_cats = "|".join(word_lists.get_alternatives(_word_lists, "notability_trade_categories"))
    trade_nouns = "|".join(word_lists.get_alternatives(_word_lists, "notability_trade_nouns"))
    fixed_sections = _rows_by_section(word_lists.get_rows(_word_lists, "notability_fixed_phrases"), lambda row: row)
    presence_rows = fixed_sections.get("presence_row", [])
    return [
        ("press-coverage", rf"\b{indep_adj} (?:{indep_cov})\b"),
        ("press-coverage", rf"\b(?:{cov_scope}) (?:{outlets['news']} )?(?:{outlets['media']} )?{outlets['outlet']}\b"),
        *((row["case"], rf"\b{row['phrase']}\b") for row in fixed_sections.get("before_presence", [])),
        *(
            (row["case"], rf"\b(?:{pres_verbs}) (?:an? )?{row['phrase']}\b")
            for row in presence_rows if row["takes_presence_verb"]
        ),
        *((row["case"], rf"\b{row['phrase']}\b") for row in presence_rows),
        ("audience-size", rf"\b(?:{aud_quant}) [\d,]+\+? (?:{aud_nouns})\b"),
        ("press-coverage", rf"\b(?:{cov_verbs}) (?:{cov_preps}) (?:{cov_quant}) (?:{scale_adj} )?(?:{media_nouns})\b"),
        ("press-coverage", rf"\b(?:{cov_verbs}) (?:{cov_preps}) {scale_adj} (?:{media_nouns})\b"),
        ("press-coverage", rf"\b{att['verb']} (?:{att_adj}) (?:{att['modifier']} )?{att['noun']}\b"),
        ("press-coverage", rf"\b{cited} in [^,.;:\n]{{1,40}},\s*[^,.;:\n]{{1,40}},\s*(?:[^,.;:\n]{{1,40}},\s*)?(?:{cite_joiners}) [^.;:\n]{{1,60}}"),
        ("press-coverage", rf"\b(?:{trade_cats}) (?:{trade_nouns})\b"),
        *((row["case"], rf"\b{row['phrase']}\b") for row in fixed_sections.get("before_media_adj", [])),
        ("press-coverage", rf"\b(?:{media_adj}) (?:{outlets['news']} )?{outlets['media']} {outlets['outlet']}\b"),
    ]


NOTABILITY_CLAIMS = _build_notability_claims()


# The adverbs that negate a notability claim in the three words before it ("hardly known").
NOTABILITY_NEGATORS = frozenset(word_lists.get_list(_word_lists, "notability_negators"))

_notability_emphasis = word_lists.get_list(_word_lists, "notability_emphatic_negators")


def _notability_negated(text_lower, start):
    """A negation within the three words before a claim denies it (pattern A2).

    "The firm is not featured in major outlets", "was never featured",
    "hasn't been featured" and "was hardly featured" state the opposite of a
    boast. "not only featured ... but also" and "not just featured ... but"
    still assert the coverage.
    """
    words = text_lower[:start].split()[-3:]
    return any(
        (word == "not" and following not in _notability_emphasis)
        or word in NOTABILITY_NEGATORS
        or word.endswith("n't")
        for word, following in zip(words, words[1:] + [""])
    )


def _notability_refused(text_lower, match):
    """A claim the words before it deny is no claim."""
    return _notability_negated(text_lower, match.start())


def notability_spans(text):
    """Detector check_notability_claims: each notability claim, noun readings and denied claims
    dropped, overlaps merged (lowered_list_spans)."""
    return lowered_list_spans(text, NOTABILITY_CLAIMS, _notability_refused)


_attribution_determiners = "|".join(word_lists.get_list(_word_lists, "attribution_determiners"))
_attribution_auxiliaries = "|".join(word_lists.get_list(_word_lists, "finite_have_forms"))
_vague_frames = word_lists.get_map(_word_lists, "vague_attribution_phrases")
_small_attributions = [
    rf"\b{row['phrase']}(?: that)?\b" if row["optional_that"] else rf"\b{row['phrase']}\b"
    for row in word_lists.get_rows(_word_lists, "small_attribution_phrases")
]

VAGUE_ATTRIBUTIONS = [
    rf"\b{_vague_frames['industry_report']}(?: (?:{'|'.join(word_lists.get_list(_word_lists, 'industry_reporting_verbs'))}))?\b",
    rf"\b{_vague_frames['observer']} (?:have )?(?:{'|'.join(word_lists.get_list(_word_lists, 'observer_reporting_verbs'))})\b",
    (
        rf"\b(?:an? )?{_vague_frames['expert']} (?:at (?:{_attribution_determiners}) [a-z][a-z-]*(?: [a-z][a-z-]*)? )?"
        rf"(?:(?:{_attribution_auxiliaries}) )?(?:{'|'.join(word_lists.get_alternatives(_word_lists, 'expert_reporting_verbs'))})\b"
    ),
    rf"\b(?:{'|'.join(word_lists.get_list(_word_lists, 'anonymous_attribution_quantifiers'))}) (?:{'|'.join(word_lists.get_alternatives(_word_lists, 'anonymous_attribution_nouns'))}) (?:{'|'.join(word_lists.get_list(_word_lists, 'anonymous_reporting_verbs'))})\b",
    rf"\b{_vague_frames['several']} (?:{'|'.join(word_lists.get_alternatives(_word_lists, 'multiple_attribution_nouns'))})(?: (?:have )?(?:{'|'.join(word_lists.get_list(_word_lists, 'multiple_reporting_verbs'))}))?\b",
    (
        rf"\bit (?:{'|'.join(word_lists.get_list(_word_lists, 'report_be_forms'))}) "
        + "(?:" + "|".join(f"{w} " for w in word_lists.get_list(_word_lists, "hedge_frequency_adverbs")) + ")?"
        rf"(?:{'|'.join(word_lists.get_list(_word_lists, 'impersonal_reporting_verbs'))})\b"
    ),
    (
        rf"\b(?:{'|'.join(word_lists.get_list(_word_lists, 'research_attribution_nouns'))}) (?:(?:{_attribution_auxiliaries}) )?"
        rf"(?:(?:{'|'.join(word_lists.get_list(_word_lists, 'research_attribution_adverbs'))}) )?(?:{'|'.join(word_lists.get_list(_word_lists, 'research_reporting_verbs'))})(?: that)?\b"
    ),
    *_small_attributions,
]


# Patterns _named_attribution_prefix and the functions after it read, named so the app's build can read them from here.
_NAMED_PREFIX_END = re.compile(r"([A-Za-z][A-Za-z'’ -]*)\s+$")


def _named_attribution_prefix(text, start):
    # A recognised name attached directly to the attribution noun identifies
    # its source. Generic modifiers such as Leading and Industry are not names.
    before = _NAMED_PREFIX_END.search(text[:start])
    if not before:
        return False
    words = before.group(1).strip().split()
    return any(re.sub(r"'s$", "", " ".join(words[-length:])).lower() in KNOWN_SOURCE_NAMES
               for length in range(1, min(len(words), 5) + 1))


# Patterns _named_at_phrase and the functions after it read, named so the app's build can read them from here.
_NAMED_AT_PHRASE = re.compile(
    r"\bat (?:" + _attribution_determiners + r") (\S+(?: \S+)?) ",
    re.I,
)


def _named_at_phrase(match_text):
    # "Experts at the BBC said": a known name after "at the" is a source, while
    # "experts at the agency said" stays vague. Names, not capitals, decide it,
    # so the verdict does not change with letter case.
    at = _NAMED_AT_PHRASE.search(match_text)
    if not at:
        return False
    words = [re.sub(r"['’]s$", "", word).lower() for word in at.group(1).split()]
    return " ".join(words) in KNOWN_SOURCE_NAMES or any(word in KNOWN_SOURCE_NAMES for word in words)


def vague_attribution_spans(text):
    """Detector check_vague_attributions: each vague attribution not tied to a named source,
    overlaps merged."""
    candidates = [(match.start(), match.end())
                  for pattern in VAGUE_ATTRIBUTIONS
                  for match in re.finditer(pattern, text, re.IGNORECASE)
                  if not _named_attribution_prefix(text, match.start())
                  and not _named_at_phrase(match.group(0))]
    return source_spans(text, _collapse_overlapping_matches(text, candidates))


# Bold content may run across single line breaks but never across a blank line.
_BOLD_BODY = r"(?:(?!{close})[^\n]|\n(?![ \t]*(?:\n|$)))+?"
BOLD_SPAN_PATTERNS = (
    # `***x***` is `**x**` inside an italic pair, so bold cannot open on a third star.
    re.compile(r"\*\*(?![\s*])" + _BOLD_BODY.format(close=r"\*\*") + r"(?<!\s)\*\*"),
    re.compile(r"(?<!\w)__(?!\s)" + _BOLD_BODY.format(close="__") + r"(?<!\s)__(?!\w)"),
    re.compile(r"<b>" + _BOLD_BODY.format(close="</b>") + r"</b>", re.IGNORECASE),
    re.compile(r"<strong>" + _BOLD_BODY.format(close="</strong>") + r"</strong>", re.IGNORECASE),
)
# The marks that open a list item, and the mark after an item's number: a bold span on such a line, or
# on a heading, is not counted. The pattern below is built from them, each joined as written, and the
# catalogue's line shows them. `-` stands first, where a character class reads it as itself.
_BOLD_EXEMPT_LIST_MARKS = "-*+•"
_BOLD_EXEMPT_NUMBER_MARK = "."
_LIST_OR_HEADING_LINE = re.compile(
    r"\s*(?:[" + _BOLD_EXEMPT_LIST_MARKS + r"]|\d+" + re.escape(_BOLD_EXEMPT_NUMBER_MARK) + "|" + _ATX_HEADING_MARK + r"{1,6})\s+"
)


def _bold_extents(text):
    """Bold spans the writer emphasised: Markdown and HTML bold outside code, as `(start, end, text)`."""
    prose = list(mask_non_prose_preserving_quotes(text))
    fences, indented = _parenthetical_heading_code(text)
    for start, end in fences + indented:
        for index in range(start, end):
            if prose[index] not in "\r\n":
                prose[index] = " "
    prose = "".join(prose)
    found = sorted(
        (m.start(), -m.end()) for pattern in BOLD_SPAN_PATTERNS for m in pattern.finditer(prose)
    )
    spans = []
    for start, negative_end in found:
        end = -negative_end
        if spans and start < spans[-1][1]:
            continue
        line_start = text.rfind("\n", 0, start) + 1
        line_end = text.find("\n", start)
        if _LIST_OR_HEADING_LINE.match(text[line_start:line_end if line_end >= 0 else len(text)]):
            continue
        spans.append((start, end))
    return [(start, end, text[start:end]) for start, end in spans]


def bold_spans(text):
    """Detector bold_spans: each bold span the writer emphasised in prose, outside code, list
    items and headings."""
    return source_spans(text, _bold_extents(text))


def _bold_rate(total, text):
    """Bold spans per 1,000 Unicode words of the whole text."""
    words = len(_WORD_RE.findall(text))
    return total / words * 1000 if words else 0.0


def decide_boldface_overuse(evidence, text):
    """Test no-boldface-overuse: at least minimum_candidates bold spans, at maximum_rate_per_1000
    or more per 1,000 words."""
    total = len(evidence["bold_spans"])
    return (total >= threshold_value("no-boldface-overuse", "minimum_candidates")
            and _bold_rate(total, text) >= threshold_value("no-boldface-overuse", "maximum_rate_per_1000"))


def inline_label_spans(text):
    """Detector inline_label_spans: each bold label on a line holding minimum_labels_per_line of
    them, or the first on a list item's line."""
    list_prefix = re.compile(
        r"^\s*(?:[-*+•◦▪▫‣⁃●○]|\d+[.)])\s+"
    )
    maximum_label = threshold_value(
        "no-inline-header-lists", "maximum_label_characters"
    )
    # A cap below one character admits no label at all; building {1,0} is an
    # invalid quantifier, so use a never-matching pattern instead.
    if maximum_label < 1:
        return []
    bold_label = re.compile(
        _render_constructed_pattern("inline_bold_label", max_label=maximum_label),
        _constructed_pattern_flags("inline_bold_label"),
    )
    minimum_labels_per_line = threshold_value(
        "no-inline-header-lists", "minimum_labels_per_line"
    )
    spans = []
    cursor = 0
    for line in text.splitlines(keepends=True):
        content = line.splitlines()[0]
        labels = [
            {"start": cursor + match.start(), "end": cursor + match.end(), "text": match.group()}
            for match in bold_label.finditer(content)
        ]
        if len(labels) >= minimum_labels_per_line:
            spans.extend(labels)
        elif labels and list_prefix.match(content):
            spans.append(labels[0])
        cursor += len(line)
    return spans


COMPOUND_MODIFIERS = [
    rf"\b{term}\b" for term in word_lists.get_list(_word_lists, "compound_modifiers")
]
COMPOUND_MODIFIER_RE = re.compile("|".join(COMPOUND_MODIFIERS))


def _compound_modifier_reading(text):
    """Each sentence (cut at every boundary) holding minimum_per_sentence compound modifiers:
    `(span, its modifiers)`."""
    def read():
        found = []
        cursor = 0
        minimum_per_sentence = threshold_value(
            "no-compound-modifier-density", "minimum_per_sentence"
        )
        for sent in _split_at_boundaries(text):
            if not sent.strip():
                continue
            span = located_span(text, sent, cursor)
            cursor = span["end"]
            sent_lower = sent.lower()
            if "-" not in sent_lower:
                continue
            per_sentence = COMPOUND_MODIFIER_RE.findall(sent_lower)
            if len(per_sentence) >= minimum_per_sentence:
                found.append((span, per_sentence))
        return found
    return _once(("compound modifiers", text), read)


def compound_sentence_spans(text):
    """Detector compound_sentence_spans: each sentence holding minimum_per_sentence compound modifiers."""
    return [span for span, _ in _compound_modifier_reading(text)]


def _build_knowledge_cutoff_disclaimers():
    adv_rows = word_lists.get_rows(_word_lists, "disclaimer_documentation_adverbs")
    before_state = "|".join(f"{r['adverb']} " for r in adv_rows if r["before_state"])
    before_doc = "|".join(f"{r['adverb']} " for r in adv_rows if r["before_documented"])
    before_avail = "|".join(r["adverb"] for r in adv_rows if r["before_available"])
    scarcity_rows = word_lists.get_rows(_word_lists, "disclaimer_scarcity_terms")
    scarcity_all = "|".join(r["word"] for r in scarcity_rows)
    scarcity_non_clause = "|".join(r["word"] for r in scarcity_rows if not r["clause_only"])
    kw = word_lists.get_map(_word_lists, "disclaimer_knowledge_words")
    specificity = "|".join(word_lists.get_list(_word_lists, "disclaimer_specificity"))
    details = "|".join(word_lists.get_list(_word_lists, "disclaimer_detail_nouns"))
    topic_preps = "|".join(word_lists.get_list(_word_lists, "disclaimer_topic_prepositions"))
    cutoff_nouns = "|".join(word_lists.get_list(_word_lists, "training_cutoff_nouns"))
    cutoff_subj = "|".join(word_lists.get_list(_word_lists, "training_cutoff_subjects"))
    cutoff_subj_space = "|".join(f"{w} " for w in word_lists.get_list(_word_lists, "training_cutoff_subjects"))
    cutoff_preds = "|".join(word_lists.get_list(_word_lists, "training_cutoff_predicates"))
    be_space = "|".join(f"{w} " for w in word_lists.get_list(_word_lists, "disclaimer_be_forms"))
    be_forms = "|".join(word_lists.get_list(_word_lists, "disclaimer_be_forms"))
    avail_mods = "|".join(word_lists.get_list(_word_lists, "available_information_modifiers"))
    doc_states = "|".join(word_lists.get_list(_word_lists, "disclaimer_documentation_states"))
    acc_neg = "|".join(word_lists.get_list(_word_lists, "disclaimer_access_negation"))
    acc_obj = "|".join(word_lists.get_list(_word_lists, "disclaimer_access_objects"))
    inab_verbs = "|".join(word_lists.get_list(_word_lists, "disclaimer_inability_verbs"))
    clause_gap = r"[^.!?\n]{0,80}"
    return [
        ("training-cutoff", rf"\bup to my (?:{kw['last']} )?(?:{cutoff_subj_space})?(?:{cutoff_nouns})\b"),
        ("training-cutoff", rf"\bas of my (?:{kw['last']} )?(?:{cutoff_subj_space})?(?:{cutoff_nouns})\b"),
        ("sourcing-hedge", rf"\b{kw['based']} on (?:{avail_mods}) {kw['information']}\b"),
        (
            "sourcing-hedge",
            rf"\bwhile (?:{specificity}) (?:{details}) (?:{be_space})?(?:{scarcity_all}"
            rf"|not (?:{before_state})?(?:{doc_states}))\b",
        ),
        (
            "sourcing-hedge",
            rf"\b(?:{specificity}) (?:{details}) (?:{topic_preps}) {clause_gap} "
            rf"(?:{be_forms}) (?:{scarcity_non_clause}|not (?:{before_avail} )?{kw['available']})\b",
        ),
        ("sourcing-hedge", rf"\bnot (?:{before_doc})?{kw['documented']} in (?:{before_avail} )?{kw['available']} {kw['sources']}\b"),
        ("sourcing-hedge", rf"\bin {before_avail} {kw['available']} {kw['sources']}\b"),
        ("training-cutoff", rf"\bi (?:{acc_neg}) have (?:{acc_obj})\b"),
        ("training-cutoff", rf"\bi am {kw['unable']} to (?:{inab_verbs})\b"),
        ("training-cutoff", rf"\bmy (?:{cutoff_subj}) (?:{cutoff_preds})\b"),
    ]


KNOWLEDGE_CUTOFF_DISCLAIMERS = _build_knowledge_cutoff_disclaimers()


def knowledge_cutoff_spans(text):
    """Detector check_knowledge_cutoff_disclaimers: each knowledge-cutoff disclaimer, noun readings dropped, overlaps merged (lowered_list_spans)."""
    return lowered_list_spans(text, KNOWLEDGE_CUTOFF_DISCLAIMERS)


# --- Registry ---

# The over-framed naming finder's digit and whitespace lists (text_rules.py), carried from here to the app.
DIGIT_RUNS, SPACE_RUNS = text_rules.DIGIT_RUNS, text_rules.SPACE_RUNS
# Its Markdown rules (text_rules.py), carried from here to the app.
_LINE_BREAKS, _ATX_HEADING, _LIST_MARKER = text_rules._LINE_BREAKS, text_rules._ATX_HEADING, text_rules._LIST_MARKER
_TASK_ITEM = text_rules._TASK_ITEM
_NAME_BULLET, _ISDIGIT_EXTRA = text_rules._NAME_BULLET, text_rules._ISDIGIT_EXTRA
_ASCII_PUNCTUATION, _CODE_SPAN, _NAME_BULLET_MARK = text_rules._ASCII_PUNCTUATION, text_rules._CODE_SPAN, text_rules._NAME_BULLET_MARK
_MARKDOWN_PUNCTUATION_RUNS, _MARKDOWN_SPACE = text_rules._MARKDOWN_PUNCTUATION_RUNS, text_rules._MARKDOWN_SPACE
_AUTOLINK, _LINK_GAP, _CMARK_ISSPACE = text_rules._AUTOLINK, text_rules._LINK_GAP, text_rules._CMARK_ISSPACE
_LINK_NESTING, _LINK_LABEL_BYTES = text_rules._LINK_NESTING, text_rules._LINK_LABEL_BYTES
_FLANKING_NOT_PUNCTUATION = text_rules._FLANKING_NOT_PUNCTUATION
_STATIC_SPLIT_RUNS = text_rules._STATIC_SPLIT_RUNS
_LINE_END = text_rules._LINE_END
_HTML_BLOCKS = text_rules._HTML_BLOCKS
_SEGMENT_PATTERNS = text_rules._SEGMENT_PATTERNS
_LABEL_PATTERNS = text_rules._LABEL_PATTERNS
_PROSE_LINE_BREAKS, _PROSE_LINE = text_rules._PROSE_LINE_BREAKS, text_rules._PROSE_LINE
_MD_SPACE, _MD_TAG_SPACE = text_rules._MD_SPACE, text_rules._MD_TAG_SPACE
_MD_ATX_OPEN, _MD_THEMATIC_BREAK, _MD_SETEXT_UNDERLINE = text_rules._MD_ATX_OPEN, text_rules._MD_THEMATIC_BREAK, text_rules._MD_SETEXT_UNDERLINE
_TABLE_DELIMITER_ROW, _INLINE_HTML, _ENTITY = text_rules._TABLE_DELIMITER_ROW, text_rules._INLINE_HTML, text_rules._ENTITY
_HTML_ENTITIES, _AUTOLINK_TRAILING = text_rules._HTML_ENTITIES, text_rules._AUTOLINK_TRAILING
_WORDING_PATTERNS, _WORDING_WORDS = text_rules._WORDING_PATTERNS, text_rules._WORDING_WORDS
_WORDING_FEATURES, _WORDING_LIMITS = text_rules._WORDING_FEATURES, text_rules._WORDING_LIMITS
_TYPOGRAPHIC_BULLETS = text_rules._TYPOGRAPHIC_BULLETS
_SELECTOR_PATTERNS, _SELECTOR_WORDS = text_rules._SELECTOR_PATTERNS, text_rules._SELECTOR_WORDS
_NAMING_WORDS = text_rules._NAMING_WORDS


def _over_framed_naming_units(text):
    """Every eligible naming unit of `text`, scored by the shipped hybrid checker (P0-A, then the
    static-vector judge), read once per test run."""
    def read():
        import sys as _sys
        _here = str(Path(__file__).resolve().parent / "over_framed_naming")
        if _here not in _sys.path:
            _sys.path.insert(0, _here)
        from hybrid import checker
        return checker().document(text)["units"]
    return _once(("over-framed naming", text), read)


def over_framed_naming_calibrated_spans(text):
    """Detector over_framed_naming_calibrated_spans: each naming unit of more than one word that the calibrated P0-A
    model flags."""
    return [{"start": u["start"], "end": u["end"], "text": text[u["start"]:u["end"]]}
            for u in _over_framed_naming_units(text) if u["flag"] and u["p0a_flag"]]


def over_framed_naming_static_only_spans(text):
    """Detector over_framed_naming_static_only_spans: each naming unit of more than one word that P0-A passes and the
    static-vector judge flags."""
    return [{"start": u["start"], "end": u["end"], "text": text[u["start"]:u["end"]]}
            for u in _over_framed_naming_units(text) if u["flag"] and not u["p0a_flag"]]


# --- Tests and detectors (catalogue plan U6) ---------------------------------
# A detector finds one kind of evidence in the text; a test reads what its
# detectors found and decides (D18). The ids are the catalogue's
# (patterns.json, from the U2 inventory). The catalogue describes each test and
# detector and names the code below; the numbers stay in CHECK_THRESHOLDS and
# are read where the code decides, never copied into these records.
#
# The Audit formatter takes verdicts from the tests. It reads cached source
# passages when a report quotes more than a detector returns.


class Detector(NamedTuple):
    """A detector: `function(text)` returns its evidence, a list of source spans
    ({start, end, text}) or a number of points."""

    __test__ = False  # not a test case for pytest
    id: str
    function: object


class Test(NamedTuple):
    """A test: `decide(evidence, text)` reads its detectors' evidence, keyed by
    detector id in `detectors` order, and returns its raw decision (fired or
    not). `threshold_keys` are the CHECK_THRESHOLDS entries of `check_id` that
    the test and its detectors read."""

    __test__ = False  # not a test case for pytest
    id: str
    check_id: str
    detectors: tuple
    decide: object
    threshold_keys: tuple = ()


_SHARED_READINGS = None


@contextmanager
def _shared_readings():
    """Within this block, _once computes each (function, text) reading once."""
    global _SHARED_READINGS
    outer = _SHARED_READINGS
    if outer is None:
        _SHARED_READINGS = {}
    try:
        yield
    finally:
        _SHARED_READINGS = outer


def _once(key, compute):
    """compute(), once per test run for each key, when detectors share a reading."""
    if _SHARED_READINGS is None:
        return compute()
    if key not in _SHARED_READINGS:
        _SHARED_READINGS[key] = compute()
    return _SHARED_READINGS[key]


def fires_on_any_find(evidence, text):
    """A test that fires when its detectors find anything at all."""
    return any(evidence.values())


# Signal stacking (S1): one aggregate test (D21). Each component detector gives
# its weight when its component's own tests fire, each on the input that test
# reads (check_input: the lexical checks' masked text, the others' text as
# given, and with quotations off their quotations blanked); Decision 5 of 17
# September: "S1 reads the tests' own outcomes, masked like everything else".
# Single-clause contrast has no test of its own, so it, like the vocabulary,
# reads the text the lexical checks read (signal_stacking_text). Negative
# parallelism instead gives one point more than its occurrences, up to
# negative_parallelism_maximum_points.
# Rows: detector name, the component's check id (None: no test of its own),
# and the report label of a component with no check (one with a check is named by
# its catalogue name, signal_stacking_label). Each weight is CHECK_THRESHOLDS' weight_<name>.
SIGNAL_STACKING_COMPONENTS = (
    ("single_clause_contrast", None, "single-clause contrast stand-ins"),
    ("manufactured_insight", "no-manufactured-insight", None),
    # negative_parallelism's points always come from the occurrence count, so no weight key declares it.
    ("negative_parallelism", "no-negative-parallelisms", None),
    ("formulaic_openers", "no-formulaic-openers", None),
    ("soft_scaffolding", "no-soft-scaffolding", None),
    ("section_scaffolding", "no-section-scaffolding", None),
    ("tidy_endings", "no-tidy-paragraph-endings", None),
    ("paragraph_uniformity", "paragraph-length-uniformity", None),
    ("excessive_lists", "no-excessive-lists", None),
    ("collaborative_artifacts", "no-collaborative-artifacts", None),
    ("generic_conclusions", "no-generic-conclusions", None),
    ("bland_critical_template", "no-bland-critical-template", None),
    ("false_concession", "no-false-concession-hedges", None),
)


def signal_stacking_label(key):
    """How the report names a Signal stacking component: its check's catalogue name (registries.check_name),
    or the label of the one component with no check of its own."""
    _key, check_id, label = next(row for row in SIGNAL_STACKING_COMPONENTS if row[0] == key)
    return label if check_id is None else registries.check_name(check_id)


def check_test_names(check_id):
    """The `name` of each test of a check, in the catalogue's order, joined for a line of evidence."""
    return ", ".join(test["name"] for test in registries.tests_of_check(check_id))
SIGNAL_STACKING_VOCABULARY = ("vocabulary_generic", "vocabulary_gptzero", "vocabulary_kobak")
# The three vocabulary detectors count together for at most this many points.
SIGNAL_STACKING_VOCABULARY_CAP = 4
# The points each vocabulary detector gives: the densest generic AI-word paragraph at its two-point and one-point
# minimums, enough GPTZero phrases, and the Kobak profile at its two-point and one-point tiers.
SIGNAL_STACKING_GENERIC_TWO_POINT_TIER_POINTS = 2
SIGNAL_STACKING_GENERIC_ONE_POINT_TIER_POINTS = 1
SIGNAL_STACKING_GPTZERO_POINTS = 1
SIGNAL_STACKING_KOBAK_TWO_POINT_TIER_POINTS = 2
SIGNAL_STACKING_KOBAK_ONE_POINT_TIER_POINTS = 1
# Negative parallelism's points: its occurrences, counted as at least this many, plus this many more.
SIGNAL_STACKING_NEGATIVE_PARALLELISM_MINIMUM_OCCURRENCES = 1
SIGNAL_STACKING_NEGATIVE_PARALLELISM_POINTS_OVER_OCCURRENCES = 1


# PD-415 (29 November 2026): every check but Curly quotation marks (APOSTROPHE_EXEMPT_CHECKS) reads each ‘ and ’
# as ', whatever it is, so a draft gets the same findings however its single marks are typed (PD-398). Findings
# and buttons still quote the writer's own characters (matches_as_written, _writers_evidence).
APOSTROPHE_EXEMPT_CHECKS = frozenset({"no-curly-quotes"})


def straight_apostrophes(text):
    """The read copy of `text`: each ‘ and ’ written as ', one character for one, so every offset holds."""
    for mark in WRITERS_MARKS:
        text = text.replace(mark, "'")
    return text


def offset_lower(text):
    """`text` lowercased one character for one, so an index in it is an index in `text` (a character whose
    lowercase is longer, such as İ, is left as it is)."""
    return "".join(char if len(char.lower()) != 1 else char.lower() for char in text)


def _read_text(text, lexical, fold=True):
    """The one place a check's text is made: apostrophes read alike (PD-398) unless the check
    reads the real mark, then for a lexical check code blocks, inline code, web addresses and
    front matter blanked, then with quotations off (CHECK_QUOTATIONS) double-quoted spans blanked."""
    if fold:
        text = straight_apostrophes(text)
    if lexical:
        text = mask_non_prose_preserving_quotes(text)
    return text if CHECK_QUOTATIONS else mask_quotations(text)


def check_input(check_id, text):
    """The text check `check_id` and its tests read, as the report runner hands it: a
    lexical check reads `text` with code blocks, inline code, web addresses and front matter
    blanked, any other check reads it as given, and with quotations off (CHECK_QUOTATIONS) the
    double-quoted spans are blanked after that; every check but Curly quotation marks reads each
    ‘ and ’ as ' (PD-415). Signal stacking reads the text as given: each of its
    detectors reads its own input."""
    if check_id in AGGREGATE_CHECKS:
        return text
    return _read_text(text, lexical=check_id in LEXICAL_CHECKS,
                      fold=check_id not in APOSTROPHE_EXEMPT_CHECKS)


def signal_stacking_text(text):
    """The text a lexical check reads, and with it Signal stacking's vocabulary and single-clause
    contrast: `text` with apostrophes read alike (PD-398), code blocks, inline code, web addresses
    and front matter blanked, then with quotations off its double-quoted spans too (Decision 5,
    17 September)."""
    return _read_text(text, lexical=True)


def signal_stacking_vocabulary_generic_points(text):
    """Detector s1_points/vocabulary_generic: 2, 1 or 0 for the densest generic AI-word paragraph."""
    masked = signal_stacking_text(text)
    readings = _once(("vocabulary readings", masked), lambda: _vocabulary_readings(masked))
    return _vocabulary_generic_points(readings["worst_generic"])


def signal_stacking_vocabulary_gptzero_points(text):
    """Detector s1_points/vocabulary_gptzero: 1 for enough distinct GPTZero phrases."""
    masked = signal_stacking_text(text)
    readings = _once(("vocabulary readings", masked), lambda: _vocabulary_readings(masked))
    return _vocabulary_gptzero_points(readings["gptzero_matches"])


def signal_stacking_vocabulary_kobak_points(text):
    """Detector s1_points/vocabulary_kobak: 2, 1 or 0 for the Kobak excess-word profile."""
    masked = signal_stacking_text(text)
    readings = _once(("vocabulary readings", masked), lambda: _vocabulary_readings(masked))
    return _vocabulary_kobak_points(masked, readings["kobak"])


def _signal_stacking_component_outcome(name, text):
    """A component's outcome, read once per test run: whether it fails, and how many finds its
    tests' detectors made. The component fails when any of its check's tests fires on the input
    that check reads (check_input). Single-clause contrast, which has no check, reads its own
    (_signal_stacking_single_clause_contrast_outcome)."""
    check_id = next(row for row in SIGNAL_STACKING_COMPONENTS if row[0] == name)[1]

    def read():
        results = run_check_tests(check_id, check_input(check_id, text))
        return {
            "failed": any(result["fired"] for result in results),
            "occurrences": sum(
                len(found) for result in results for found in result["evidence"].values()
                if isinstance(found, list)
            ),
        }

    return _once(("signal stacking component", name, text), read)


def _signal_stacking_single_clause_contrast_outcome(text):
    """Single-clause contrast's outcome, read once per test run: it has no test of its own, so it
    fails when check_single_clause_contrast fails on the text the lexical checks read
    (signal_stacking_text)."""

    def read():
        result = check_single_clause_contrast(signal_stacking_text(text))
        return {"failed": not result["passed"], "occurrences": len(result["matches"])}

    return _once(("signal stacking component", "single_clause_contrast", text), read)


def _signal_stacking_outcome(name, text):
    """Any component's outcome, single-clause contrast's included."""
    if name == "single_clause_contrast":
        return _signal_stacking_single_clause_contrast_outcome(text)
    return _signal_stacking_component_outcome(name, text)


def _signal_stacking_points(name, outcome):
    """A component detector's points from its outcome: 0 when its component passes, else its weight."""
    if not outcome["failed"]:
        return 0
    if name == "negative_parallelism":
        # One occurrence is already a relatively strong signal. Each
        # additional occurrence increases the evidence until this
        # component alone reaches the aggregate threshold.
        return min(
            threshold_value("overall-signal-stacking", "negative_parallelism_maximum_points"),
            max(SIGNAL_STACKING_NEGATIVE_PARALLELISM_MINIMUM_OCCURRENCES, outcome["occurrences"])
            + SIGNAL_STACKING_NEGATIVE_PARALLELISM_POINTS_OVER_OCCURRENCES,
        )
    return threshold_value("overall-signal-stacking", f"weight_{name}")


def _signal_stacking_component_points(name, text):
    """The points of a component detector with a check of its own."""
    return _signal_stacking_points(name, _signal_stacking_component_outcome(name, text))


def signal_stacking_single_clause_contrast_points(text):
    """Detector s1_points/single_clause_contrast: its weight when check_single_clause_contrast
    fails on the text the lexical checks read."""
    return _signal_stacking_points("single_clause_contrast", _signal_stacking_single_clause_contrast_outcome(text))


def signal_stacking_manufactured_insight_points(text):
    """Detector s1_points/manufactured_insight: its weight when test no-manufactured-insight fires."""
    return _signal_stacking_component_points("manufactured_insight", text)


def signal_stacking_negative_parallelism_points(text):
    """Detector s1_points/negative_parallelism: one point more than the occurrences test
    no-negative-parallelisms finds, up to its maximum, when that test fires."""
    return _signal_stacking_component_points("negative_parallelism", text)


def signal_stacking_formulaic_openers_points(text):
    """Detector s1_points/formulaic_openers: its weight when test no-formulaic-openers fires."""
    return _signal_stacking_component_points("formulaic_openers", text)


def signal_stacking_soft_scaffolding_points(text):
    """Detector s1_points/soft_scaffolding: its weight when test no-soft-scaffolding fires."""
    return _signal_stacking_component_points("soft_scaffolding", text)


def signal_stacking_section_scaffolding_points(text):
    """Detector s1_points/section_scaffolding: its weight when any no-section-scaffolding test fires."""
    return _signal_stacking_component_points("section_scaffolding", text)


def signal_stacking_tidy_endings_points(text):
    """Detector s1_points/tidy_endings: its weight when test no-tidy-paragraph-endings fires."""
    return _signal_stacking_component_points("tidy_endings", text)


def signal_stacking_paragraph_uniformity_points(text):
    """Detector s1_points/paragraph_uniformity: its weight when test paragraph-length-uniformity fires."""
    return _signal_stacking_component_points("paragraph_uniformity", text)


def signal_stacking_excessive_lists_points(text):
    """Detector s1_points/excessive_lists: its weight when either no-excessive-lists test fires."""
    return _signal_stacking_component_points("excessive_lists", text)


def signal_stacking_collaborative_artifacts_points(text):
    """Detector s1_points/collaborative_artifacts: its weight when test no-collaborative-artifacts fires."""
    return _signal_stacking_component_points("collaborative_artifacts", text)


def signal_stacking_generic_conclusions_points(text):
    """Detector s1_points/generic_conclusions: its weight when test no-generic-conclusions fires."""
    return _signal_stacking_component_points("generic_conclusions", text)


def signal_stacking_bland_critical_template_points(text):
    """Detector s1_points/bland_critical_template: its weight when test no-bland-critical-template fires."""
    return _signal_stacking_component_points("bland_critical_template", text)


def signal_stacking_false_concession_points(text):
    """Detector s1_points/false_concession: its weight when test no-false-concession-hedges fires."""
    return _signal_stacking_component_points("false_concession", text)


def signal_stacking_score(points):
    """S1's score from its detectors' points: the vocabulary group capped, the rest added."""
    vocabulary = sum(points["s1_points/" + name] for name in SIGNAL_STACKING_VOCABULARY)
    others = sum(value for key, value in points.items()
                 if key[len("s1_points/"):] not in SIGNAL_STACKING_VOCABULARY)
    return min(vocabulary, SIGNAL_STACKING_VOCABULARY_CAP) + others


def decide_signal_stacking(evidence, text):
    """Test overall-signal-stacking: the score reaches minimum_points."""
    return signal_stacking_score(evidence) >= threshold_value("overall-signal-stacking", "minimum_points")


_SIGNAL_STACKING_DETECTORS = tuple(
    Detector("s1_points/" + name, globals()[f"signal_stacking_{name}_points"])
    for name in SIGNAL_STACKING_VOCABULARY + tuple(row[0] for row in SIGNAL_STACKING_COMPONENTS)
)

# The keys `_rate_gate` reads.
_FEATURE_RATE_KEYS = ("minimum_words", "minimum_candidates", "maximum_rate_per_1000")

DETECTOR_RECORDS = (
    Detector("check_performed_candour", performed_candour_spans),
    Detector("ing_initial_spans/initial", ing_initial_spans),
    Detector("ing_trailing_spans/trailing", ing_trailing_spans),
    Detector("it_spans", it_spans),
    Detector("decorative_spans", decorative_spans),
    Detector("styled_spans", styled_spans),
    Detector("shortcode_spans", shortcode_spans),
    *_SIGNAL_STACKING_DETECTORS,
    # U7: list checks.
    Detector("check_collaborative_artifacts", collaborative_artifact_spans),
    Detector("check_filler_phrases", filler_phrase_spans),
    Detector("check_placeholder_residue", placeholder_spans),
    Detector("check_dramatic_transitions", dramatic_transition_spans),
    Detector("check_corporate_ai_speak", corporate_register_spans),
    Detector("check_bland_critical_template", bland_criticism_spans),
    Detector("check_rubric_echoing", rubric_echo_spans),
    Detector("check_knowledge_cutoff_disclaimers", knowledge_cutoff_spans),
    Detector("check_orphaned_demonstratives", orphaned_demonstrative_spans),
    Detector("check_manufactured_insight", manufactured_insight_spans),
    Detector("check_negative_parallelisms", negative_parallelism_spans),
    Detector("check_ghost_spectral", ghost_word_spans),
    Detector("check_quietness", quietness_word_spans),
    Detector("check_false_concession", false_concession_spans),
    Detector("check_notability_claims", notability_spans),
    Detector("check_vague_attributions", vague_attribution_spans),
    Detector("check_nonliteral_land_surface", nonliteral_land_spans),
    Detector("check_mixed_script_words", mixed_script_spans),
    Detector("check_hedging_density", hedge_spans),
    Detector("check_formulaic_openers", formulaic_opener_spans),
    Detector("check_signposted_conclusions", signposted_conclusion_spans),
    Detector("PROMOTIONAL", promotional_word_spans),
    Detector("PROMOTIONAL_PATTERNS", promotional_pattern_spans),
    Detector("SIGNIFICANCE_INFLATION", significance_word_spans),
    Detector("SIGNIFICANCE_EMPHASIS_FRAMES", significance_pattern_spans),
    Detector("check_em_dashes", em_dash_spans),
    Detector("check_curly_quotes", curly_quote_spans),
    # U7: document counts.
    Detector("range_sentence_spans", range_sentence_spans),
    Detector("modal_sentence_spans", modal_sentence_spans),
    Detector("social_spans", social_spans),
    Detector("generic_conclusion_spans", generic_conclusion_spans),
    Detector("soft_phrase_spans", soft_phrase_spans),
    Detector("soft_report_openers", soft_report_openers),
    Detector("british_spans", british_spans),
    Detector("american_spans", american_spans),
    Detector("compound_sentence_spans", compound_sentence_spans),
    Detector("inline_label_spans", inline_label_spans),
    Detector("heading_one_liner_spans", heading_one_liner_spans),
    Detector("symmetric_list_spans", symmetric_list_spans),
    Detector("title_heading_spans", title_heading_spans),
    Detector("parenthetical_heading_spans", parenthetical_heading_spans),
    Detector("rhetorical_spans", rhetorical_spans),
    # U7: rates.
    Detector("nominalisation_spans", nominalisation_spans),
    Detector("participial_initial_spans", participial_initial_spans),
    Detector("participial_medial_spans", participial_medial_spans),
    Detector("participial_subordinate_spans", participial_subordinate_spans),
    Detector("relative_spans", relative_spans),
    Detector("passive_spans", passive_spans),
    Detector("latinate_spans", latinate_spans),
    Detector("triad_spans", triad_spans),
    Detector("bold_spans", bold_spans),
    # U8: per-unit measures.
    Detector("word_lengths", word_lengths),
    Detector("concreteness_scores", concreteness_scores),
    Detector("mattr_ratios", mattr_ratios),
    Detector("sentence_lengths", sentence_lengths),
    Detector("paragraph_lengths", paragraph_lengths),
    Detector("sentence_anaphora_runs", sentence_anaphora_runs),
    Detector("paragraph_anaphora_runs", paragraph_anaphora_runs),
    Detector("this_chain_runs", this_chain_runs),
    # U8: checks split into tests that fire for separate reasons.
    Detector("ai_paragraph_max/paragraph", ai_paragraph_max),
    Detector("ai_family_count/families", ai_family_count),
    Detector("copula_pattern_spans/patterns", copula_pattern_spans),
    Detector("copula_lead_spans/lead", copula_lead_spans),
    Detector("countdown_reveal_spans/reveal", countdown_reveal_spans),
    Detector("countdown_subject_run/same_subject", countdown_subject_run),
    Detector("list_item_spans/line_share", list_item_spans),
    Detector("list_item_spans/blocks", list_item_spans),
    Detector("list_block_spans/blocks", list_block_spans),
    Detector("section_label_max/repeated", section_label_max),
    Detector("section_divider_count/divider", section_divider_count),
    Detector("section_deep_count/deep_start", section_deep_count),
    Detector("section_jump_count/skipped_level", section_jump_count),
    # U8: negation density and tidy endings, a count and a rate each.
    Detector("negation_count", negation_count),
    Detector("negation_density", negation_density),
    Detector("tidy_count", tidy_count),
    Detector("tidy_density", tidy_density),
    # U8: staccato, five tests that fire for separate reasons.
    Detector("staccato_run", staccato_run),
    Detector("staccato_opener", staccato_opener),
    Detector("staccato_formula_count", staccato_formula_count),
    Detector("staccato_short_rate", staccato_short_rate),
    Detector("staccato_prose_lengths", staccato_prose_lengths),
    # U8: over-framed naming, two model detectors pooled.
    Detector("over_framed_naming_calibrated_spans", over_framed_naming_calibrated_spans),
    Detector("over_framed_naming_static_only_spans", over_framed_naming_static_only_spans),
)

# Each catalogue test's detector ids, in the order the catalogue lists them.
_CATALOGUE_DETECTORS = {
    test["id"]: tuple(detector["id"] for detector in test["detectors"])
    for _, _, test in registries._catalogue_helpers().tests_of(registries.load_catalogue_tree())
}


def _test(test_id, decide, threshold_keys=()):
    """The record of catalogue test `test_id`, decided by `decide` on the CHECK_THRESHOLDS keys it reads: its
    check is its id's prefix and its detectors are the catalogue's, in order."""
    return Test(test_id, test_id.partition("/")[0], _CATALOGUE_DETECTORS[test_id], decide, tuple(threshold_keys))


# The report order follows the first test of each check. Split tests stay together.
TEST_RECORDS = (
    _test("no-em-dashes", fires_on_any_find),
    _test("no-ai-vocabulary-clustering/paragraph", fires_when_measure_reaches("no-ai-vocabulary-clustering", "minimum_cluster_terms"),
          ("minimum_cluster_terms",)),
    _test("no-ai-vocabulary-clustering/families", fires_when_measure_reaches("no-ai-vocabulary-clustering", "minimum_term_families"),
          ("minimum_term_families",)),
    _test("no-nonliteral-land-surface", fires_on_any_find),
    _test("overall-signal-stacking", decide_signal_stacking,
          ("minimum_points", "generic_cluster_two_point_minimum", "generic_cluster_one_point_minimum",
           "gptzero_minimum_phrases", "kobak_two_point_minimum_density", "kobak_one_point_minimum_density",
           "kobak_one_point_distinct_ratio_words", "kobak_one_point_distinct_cap",
           "kobak_one_point_distinct_minimum", "kobak_two_point_distinct_ratio_words",
           "kobak_two_point_distinct_cap", "kobak_two_point_distinct_minimum",
           *(f"weight_{row[0]}" for row in SIGNAL_STACKING_COMPONENTS if row[0] != "negative_parallelism"),
           "negative_parallelism_maximum_points")),
    _test("no-manufactured-insight", fires_on_any_find),
    _test("no-performed-candour", fires_on_any_find),
    _test("no-formulaic-social-posts", fires_on_any_find),
    _test("no-staccato-sequences/run", fires_when_measure_reaches("no-staccato-sequences", "minimum_run"),
          ("minimum_run", "run_short_sentence_words")),
    _test("no-staccato-sequences/opener", fires_when_measure_reaches("no-staccato-sequences", "minimum_repeated_opener_run"),
          ("minimum_repeated_opener_run", "run_short_sentence_words")),
    _test("no-staccato-sequences/formula", fires_when_measure_reaches("no-staccato-sequences", None, 1)),
    _test("no-staccato-sequences/rate", decide_staccato_rate,
          ("rate_minimum_words", "maximum_short_rate_per_1000", "rate_short_sentence_words")),
    _test("no-staccato-sequences/mean", decide_staccato_mean,
          ("minimum_mean_sentences", "maximum_mean_sentence_words", "mean_band_sample_words")),
    _test("no-anaphora", fires_when_measure_reaches("no-anaphora", "minimum_run"), ("minimum_run",)),
    _test("no-paragraph-anaphora", fires_when_measure_reaches("no-paragraph-anaphora", "minimum_run"), ("minimum_run",)),
    _test("no-heading-one-liners", fires_at_minimum_candidates("no-heading-one-liners"), ("minimum_candidates",)),
    _test("no-title-case-headings", fires_on_any_find,
          ("minimum_heading_words",)),
    _test("no-mixed-spelling-conventions", decide_mixed_spelling),
    _test("no-false-ranges", fires_on_any_find,
          ("minimum_pairs_per_sentence", "maximum_pair_characters")),
    _test("no-modal-stacks", fires_on_any_find,
          ("minimum_per_sentence",)),
    _test("no-collaborative-artifacts", fires_on_any_find),
    _test("no-curly-quotes", fires_on_any_find),
    _test("sentence-length-variance", decide_sentence_variance,
          ("minimum_words", "minimum_sentences", "minimum_stdev")),
    _test("no-promotional-language", fires_on_any_find),
    _test("no-significance-inflation", fires_on_any_find),
    _test("no-negative-parallelisms", fires_on_any_find),
    _test("no-copula-avoidance/patterns", fires_on_any_find),
    _test("no-copula-avoidance/lead", fires_on_any_find),
    _test("no-filler-phrases", fires_on_any_find),
    _test("no-generic-conclusions", fires_on_any_find),
    _test("no-false-concession-hedges", fires_on_any_find),
    _test("no-placeholder-residue", fires_on_any_find),
    _test("no-soft-scaffolding", fires_at_minimum_candidates("no-soft-scaffolding"), ("minimum_candidates",)),
    _test("no-orphaned-demonstratives", fires_at_minimum_candidates("no-orphaned-demonstratives"),
          ("minimum_candidates",)),
    _test("no-forced-triads", decide_forced_triads, _FEATURE_RATE_KEYS),
    _test("no-nominalisation-rate", decide_feature_rate("no-nominalisation-rate"), _FEATURE_RATE_KEYS),
    _test("no-that-relative-rate", decide_feature_rate("no-that-relative-rate"), _FEATURE_RATE_KEYS),
    _test("no-participial-clause-rate", decide_participial_clause_rate, _FEATURE_RATE_KEYS),
    _test("no-passive-voice-rate", decide_feature_rate("no-passive-voice-rate"), _FEATURE_RATE_KEYS),
    _test("no-it-pronoun-rate", decide_it_pronoun_rate,
          ("minimum_words", "minimum_candidates", "maximum_rate_per_1000")),
    _test("no-latinate-verb-rate", decide_feature_rate("no-latinate-verb-rate"), _FEATURE_RATE_KEYS),
    _test("word-length-average", decide_word_length_average,
          ("minimum_words", "maximum_mean_characters")),
    _test("no-mixed-script-words", fires_on_any_find),
    _test("concreteness-average", decide_concreteness_average,
          ("minimum_words", "maximum_mean_concreteness")),
    _test("no-superficial-ing/initial", fires_on_any_find),
    _test("no-superficial-ing/trailing", fires_on_any_find),
    _test("no-ghost-spectral-density", fires_at_minimum_candidates("no-ghost-spectral-density"),
          ("minimum_candidates",)),
    _test("no-quietness-obsession", fires_at_minimum_candidates("no-quietness-obsession"),
          ("minimum_candidates",)),
    _test("no-rhetorical-questions", fires_at_minimum_candidates("no-rhetorical-questions"),
          ("minimum_candidates", "maximum_prompt_words", "maximum_answer_words", "maximum_answer_characters")),
    _test("no-excessive-lists/line_share", decide_list_line_share, ("minimum_line_ratio",)),
    _test("no-excessive-lists/blocks", decide_list_blocks, ("minimum_items", "minimum_blocks")),
    _test("no-symmetric-list-items", fires_on_any_find,
          ("minimum_items", "maximum_deviation")),
    _test("no-unicode-flair", decide_unicode_flair, ("minimum_candidates",)),
    _test("no-dramatic-transitions", fires_on_any_find),
    _test("no-formulaic-openers", fires_on_any_find),
    _test("no-signposted-conclusions", fires_on_any_find),
    _test("no-parenthetical-headings", fires_on_any_find),
    _test("no-corporate-ai-speak", fires_on_any_find),
    _test("no-this-chains", fires_when_measure_reaches("no-this-chains", "minimum_run"), ("minimum_run",)),
    _test("no-excessive-hedging", fires_at_minimum_candidates("no-excessive-hedging"),
          ("minimum_candidates", "minimum_quoted_candidates")),
    _test("no-countdown-negation/reveal", fires_on_any_find, ("minimum_negations",)),
    _test("no-countdown-negation/same_subject", decide_countdown_same_subject, ("minimum_run",)),
    _test("no-negation-density", decide_negation_density, ("minimum_words", "minimum_candidates", "maximum_rate_per_1000")),
    _test("paragraph-length-uniformity", decide_paragraph_uniformity, ("minimum_paragraphs", "maximum_cv", "minimum_paragraph_words")),
    _test("no-tidy-paragraph-endings", decide_tidy_paragraph_endings,
          ("minimum_candidates", "maximum_rate_per_1000", "tidy_minimum_sentence_words",
           "tidy_maximum_abstract_sentence_words", "tidy_maximum_balanced_sentence_words",
           "tidy_minimum_clause_words", "tidy_maximum_clause_words", "tidy_minimum_subject_words",
           "tidy_maximum_subject_words")),
    _test("no-bland-critical-template", fires_at_minimum_candidates("no-bland-critical-template"),
          ("minimum_candidates",)),
    _test("no-rubric-echoing", fires_at_minimum_candidates("no-rubric-echoing"),
          ("minimum_candidates",)),
    _test("vocabulary-diversity", decide_vocabulary_diversity,
          ("minimum_words", "minimum_mattr", "window_words", "window_step_words", "upper_tier_mattr")),
    _test("no-section-scaffolding/repeated", fires_when_measure_reaches("no-section-scaffolding", "minimum_repeats"),
          ("minimum_repeats", "maximum_label_characters")),
    _test("no-section-scaffolding/divider", fires_when_measure_reaches("no-section-scaffolding", None, 1)),
    _test("no-section-scaffolding/deep_start", fires_when_measure_reaches("no-section-scaffolding", None, 1)),
    _test("no-section-scaffolding/skipped_level", fires_when_measure_reaches("no-section-scaffolding", None, 1)),
    _test("no-notability-claims", fires_on_any_find),
    _test("no-vague-attributions", fires_on_any_find),
    _test("no-boldface-overuse", decide_boldface_overuse,
          ("minimum_candidates", "maximum_rate_per_1000")),
    _test("no-inline-header-lists", fires_at_minimum_candidates("no-inline-header-lists"),
          ("minimum_candidates", "maximum_label_characters", "minimum_labels_per_line")),
    _test("no-compound-modifier-density", fires_on_any_find, ("minimum_per_sentence",)),
    _test("no-knowledge-cutoff-disclaimers", fires_on_any_find),
    _test("no-over-framed-naming", fires_on_any_find),
)


class TestExportError(ValueError):
    """The test and detector records cannot be exported as they stand."""

    __test__ = False  # not a test case for pytest


def _record_problems(tests, detectors):
    """What makes these records unusable: repeated ids, a test without
    detectors, a detector no test or several tests read."""
    problems = []
    test_ids = [test.id for test in tests]
    detector_ids = [detector.id for detector in detectors]
    for kind, ids in (("test", test_ids), ("detector", detector_ids)):
        for repeated in sorted({value for value in ids if ids.count(value) > 1}):
            problems.append(f"{kind} id {repeated!r} is used more than once")
    known = set(detector_ids)
    readers = {}
    for test in tests:
        if not test.detectors:
            problems.append(f"test {test.id!r} has no detectors")
        for detector_id in test.detectors:
            if detector_id not in known:
                problems.append(f"test {test.id!r} names unknown detector {detector_id!r}")
            readers.setdefault(detector_id, []).append(test.id)
    for detector_id in detector_ids:
        if len(readers.get(detector_id, [])) != 1:
            problems.append(f"detector {detector_id!r} is read by {len(readers.get(detector_id, []))} tests, not one")
    return problems


def condition_grouping(test_id):
    """How the condition lines of a catalogue test, or of a check whose tests split, combine, read from the
    decision that applies them: a split check fails when any of its tests fires, an AI agent's question
    flags on any finding, Signal stacking adds its detectors' points, a test that fires on any of its detectors'
    finds takes their lines as alternatives, and a decision of its own needs every gate it applies. A test whose
    one detector fires on any find decides inside that detector: its lines carry no grouping."""
    if len(TESTS_BY_CHECK.get(test_id, ())) > 1 or test_id not in TESTS:
        return "any"
    test = TESTS[test_id]
    if test.decide is decide_signal_stacking:
        return "sum"
    if test.decide is fires_on_any_find:
        return "any" if len(test.detectors) > 1 else None
    return "all"


_RECORD_PROBLEMS = _record_problems(TEST_RECORDS, DETECTOR_RECORDS)
if _RECORD_PROBLEMS:
    raise TestExportError("; ".join(_RECORD_PROBLEMS))

TESTS = {test.id: test for test in TEST_RECORDS}
DETECTORS = {detector.id: detector for detector in DETECTOR_RECORDS}
TESTS_BY_CHECK = {}
for _test in TEST_RECORDS:
    TESTS_BY_CHECK.setdefault(_test.check_id, []).append(_test)
del _test


# The run_test records made while a wrapped check runs (run_programmatic_report), or None outside one: the evidence the
# check's verdict was decided on, in the same run.
_run_records = None


def run_test(test_id, text):
    """One test on `text`: what each detector found, keyed by detector id, and the raw decision."""
    test = TESTS[test_id]
    with _shared_readings():
        evidence = {detector_id: DETECTORS[detector_id].function(text) for detector_id in test.detectors}
        record = {"test": test.id, "evidence": evidence, "fired": bool(test.decide(evidence, text))}
    if _run_records is not None:
        _run_records.append(record)
    return record


# Where a bridge's matches sit in the text its check read, handed over during a wrapped run (_carry_locations),
# or None.
_run_locations = None
# The draft as the wrapper was given it, while it runs a check on its read copy (quotations perhaps blanked), or
# None: what a check quotes is cut from it (PD-154), whatever the copy it reads.
_run_draft = None


def _carry_locations(locations):
    """Give the wrapper running this check where each of its matches sits in the read text, one entry a match
    ([start, end], or None for a match with no place). Outside a wrapped run there is nothing to give it to."""
    global _run_locations
    if _run_records is not None:
        _run_locations = locations


def _carried_places(matches, read_text, carried):
    """The carried places a match can take: one where the read text is the match as the draft search reads it
    (its words ignoring case, else _draft_search_pattern over the whole place, else the same words with any run of
    blanks for any run); else None, and the match keeps its own words with no place."""
    if not isinstance(matches, list) or len(carried) != len(matches):
        return None
    out = []
    for value, at in zip(matches, carried):
        piece = read_text[at[0]:at[1]] if at is not None else None
        # a sentence the check joined across lines may hold a different count of blanks than the draft there
        fits = piece is not None and isinstance(value, str) and value.strip() != "" and (
            offset_lower(piece) == offset_lower(value)
            or re.fullmatch(_draft_search_pattern(value), piece, re.IGNORECASE) is not None
            or offset_lower(WHITESPACE_RUN_RE.sub(" ", piece)) == offset_lower(WHITESPACE_RUN_RE.sub(" ", value)))
        out.append(at if fits else None)
    return out


def _stripped_range(text, span):
    """`span`'s range without the whitespace at its ends: the place of the text a bridge quotes stripped."""
    start, end = span["start"], span["end"]
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return [start, end]


def _range_at(text, value, start):
    """Where `value`, a cut of the text that begins at `start` (its whitespace runs perhaps collapsed), ends: the
    range read forward from `start`, any whitespace run in `value` matching any. None when the text there is not
    `value`."""
    if start is None or not value.strip():
        return None
    body = r"\s+".join(re.escape(part) for part in value.split())
    lead = r"\s+" if value[:1].isspace() else ""
    tail = r"\s+" if value[-1:].isspace() else ""
    found = re.compile(lead + body + tail).match(text, start)
    return [found.start(), found.end()] if found else None


def _sentence_ranges(text):
    """Where each sentence of split_sentences(text) sits in `text`: the splitter only joins line breaks and trims,
    so the whole sequence, each sentence found from where the one before it ended with any whitespace run
    matching any, is placed where it was split from. None for a sentence that cannot be placed so."""
    out = []
    cursor = 0
    for sentence in split_sentences(text):
        found = re.compile(r"\s+".join(re.escape(part) for part in sentence.split())).search(text, cursor)
        if found is None or text[cursor:found.start()].strip(" \t\n\r\f\v"):
            out.append(None)
            continue
        out.append([found.start(), found.end()])
        cursor = found.end()
    return out


def _selected_intervals(check_id, records):
    """The intervals the detectors of `check_id`'s own tests selected in `records`, in order, each once. A test of
    another check read on the way (a Signal stacking component) adds none."""
    own = {test.id for test in TESTS_BY_CHECK.get(check_id, [])}
    found = {(span["start"], span["end"])
             for record in records if record["test"] in own
             for spans in record["evidence"].values() if isinstance(spans, list)
             for span in spans if isinstance(span, dict) and "start" in span and "end" in span}
    return sorted(found)


def _matches_at(matches, read_text, intervals):
    """Where each match sits, when `intervals` (what the check's own detectors selected, in order) are its
    matches one for one: each match the selected text, ignoring case. Else None, and the matches are found by
    their places are the ones the check hands over, or none."""
    if not intervals or len(intervals) != len(matches) or not all(isinstance(value, str) and value for value in matches):
        return None
    if not all(offset_lower(value) == offset_lower(read_text[start:end]) for value, (start, end) in zip(matches, intervals)):
        return None
    return list(intervals)


def _tests_named(check_id, branches):
    """The ids of `check_id`'s tests named by `branches`, the part of each id after its '/', in the catalogue's
    order."""
    return [test.id for test in TESTS_BY_CHECK[check_id] if test.id.partition("/")[2] in branches]


def _test_findings(check_id, result, records):
    """Which of `check_id`'s tests found the check's result: one entry a test, in the catalogue's order, with
    whether it fired and the indices of the check's matches it found. The audit reports by test (PD-386).

    A check with one test: that test fired when the check failed, and found every match. A check whose tests
    split: each test fired as its run in `records` says, and the report gives the test of each match it lists
    (`match_tests`); a match is the finding of each named test that fired. A test whose findings are not among
    the check's matches carries its own quotes (`test_quotes`, as `quotes`). A check with no list of matches
    quotes its evidence, which is the finding of every test that fired (`matches` is None)."""
    tests = [test.id for test in TESTS_BY_CHECK[check_id]]
    matches = result.get("matches") if isinstance(result.get("matches"), list) else None
    if len(tests) == 1:
        return [{"id": tests[0], "fired": not result["passed"],
                 "matches": None if matches is None else list(range(len(matches)))}]
    fired = {test: any(r["fired"] for r in records if r["test"] == test) for test in tests}
    if any(fired.values()) == bool(result["passed"]):
        raise ValueError(f"{check_id}: the check's result disagrees with its tests' decisions {fired}")
    if matches is not None and len(result.get("match_tests") or []) != len(matches):
        raise ValueError(f"{check_id}: the check does not name the test of each match")
    owners = [[test for test in named if fired[test]] for named in result.get("match_tests") or []]
    own_quotes = result.get("test_quotes") or {}
    return [{"id": test, "fired": fired[test],
             "matches": None if matches is None else [index for index, owned in enumerate(owners) if test in owned],
             **({"quotes": list(own_quotes[test])} if test in own_quotes else {})}
            for test in tests]


def run_check_tests(check_id, text):
    """Every test of a converted check on `text`, in order; detectors share readings."""
    with _shared_readings():
        return [run_test(test.id, text) for test in TESTS_BY_CHECK[check_id]]


def detector_function_name(detector_id):
    """The function behind a catalogue detector: the one DETECTORS binds it to, else (an AI agent's question or
    its candidate harvester) the one its id names, before any '/<branch>'."""
    bound = DETECTORS.get(detector_id)
    return bound.function.__name__ if bound is not None else detector_id.partition("/")[0]


TESTS_EXPORT_VERSION = "human-eyes-tests-export/1"
_HUMAN_EYES_ROOT = Path(__file__).resolve().parent.parent


def _code_ref(function):
    """Where a record's code is: its name, file and line."""
    path = Path(inspect.getsourcefile(function)).resolve()
    return {
        "name": function.__name__,
        "file": path.relative_to(_HUMAN_EYES_ROOT.parent).as_posix(),
        "line": inspect.getsourcelines(function)[1],
    }


def _catalogue_keys(test):
    """The CHECK_THRESHOLDS keys a catalogue test names: each `{key}` slot in its detection
    wording, which states no value (the code's table is the one source), and each keyed detector
    parameter, with the value it states."""
    slots = set(re.findall(r"\{([a-z0-9_]+)\}", json.dumps([test.get(f) for f in code_labels.BLOCK_FIELDS])))
    keyed = [(key, None) for key in sorted(slots)]
    keyed += [(p["key"], p.get("value")) for d in test["detectors"] for p in d["parameters"] if p.get("key")]
    return keyed


# A figure the detection wording names that the test's code does not read from
# CHECK_THRESHOLDS, keyed by check id and key, with where the code really holds
# it. The export refuses any other unread key; CHECK_THRESHOLDS reads its figure from the same place.
def _over_framed_naming_figure(file, *path):
    """The figure at `path` in an Over-framed naming model file, the member its loader reads
    (over_framed_naming/hybrid.py and pipeline.py)."""
    value = json.loads((Path(__file__).resolve().parent / "over_framed_naming" / file).read_text())
    for member in path:
        value = value[member]
    return value


DECLARED_FIGURES = {
    # The calibrated P0-A model's own cut, which the shipped flag applies.
    ("no-over-framed-naming", "threshold_probability"):
        lambda: _over_framed_naming_figure("p0a_calibrated_model.json", "threshold", "probability"),
    # The learned name selector's cut on lines without Markdown structure.
    ("no-over-framed-naming", "selector_threshold"):
        lambda: _over_framed_naming_figure("name_selector_model.json", "threshold"),
    # The static-vector judge's cut.
    ("no-over-framed-naming", "static_cut"):
        lambda: _over_framed_naming_figure("static384_judge.json", "cut"),
}


# A figure the detection wording names that grade.py holds nowhere, because it is a count of
# the app's own lists or its model's score: the app's build fills the slot from its data
# and stops if it cannot.
APP_FIGURES = {
    ("no-nominalisation-rate", key)
    for key in ("candidate_forms", "skill_forms", "extra_forms", "always_forms",
                "never_forms", "ambiguous_forms", "model_score")
}


def export_tests(tests=None, detectors=None, catalogue=None):
    """The versioned export of the converted tests and detectors (R35).

    Lists every converted test, under its pattern, with its detectors in order,
    the code each names and the CHECK_THRESHOLDS values it reads. The
    catalogue gate reads it. It
    fails on a repeated id, a test with no detectors, a test the catalogue does
    not place under a pattern, a check only partly converted, or a record that
    disagrees with the catalogue: different detectors or order, a detector
    function of another name, or a threshold key or value the code does not
    read.
    """
    tests = TEST_RECORDS if tests is None else tuple(tests)
    detectors = DETECTOR_RECORDS if detectors is None else tuple(detectors)
    problems = _record_problems(tests, detectors)
    if problems:
        raise TestExportError("; ".join(problems))
    catalogue = registries.load_catalogue_tree() if catalogue is None else catalogue
    placed = {
        test["id"]: (category, pattern, test)
        for category, pattern, test in registries._catalogue_helpers().tests_of(catalogue)
    }
    by_detector = {detector.id: detector for detector in detectors}
    converted = {test.check_id for test in tests}
    exported_tests, exported_detectors = [], []
    records = {test.id: test for test in tests}
    for test_id in [key for key in placed if key in records] + [key for key in records if key not in placed]:
        test = records[test_id]
        if test.id not in placed:
            problems.append(f"test {test.id!r} sits under no pattern in the catalogue")
            continue
        category, pattern, authored = placed[test.id]
        if registries._catalogue_helpers().check_of(authored) != test.check_id:
            problems.append(f"test {test.id!r} belongs to check {test.id.partition('/')[0]!r} in the catalogue, not {test.check_id!r}")
        authored_detectors = [d["id"] for d in authored["detectors"]]
        if authored_detectors != list(test.detectors):
            problems.append(f"test {test.id!r} has detectors {list(test.detectors)}; the catalogue lists {authored_detectors}")
        values = PARAMETER_VALUES.get(test.check_id, {})
        keyed = _catalogue_keys(authored)
        # The wording names every key the code reads, and no other key, unless
        # the key is a declared figure: one the code holds elsewhere, whose copy
        # in the table must match it.
        named = {key for key, _ in keyed}
        if set(test.threshold_keys) - named:
            problems.append(f"test {test.id!r} reads {sorted(test.threshold_keys)}; the catalogue names {sorted(named)}")
        for key in sorted(named - set(test.threshold_keys)):
            if (test.check_id, key) in APP_FIGURES:
                continue
            if (test.check_id, key) not in DECLARED_FIGURES:
                problems.append(f"test {test.id!r}: the catalogue names {key!r}, which the code does not read")
        for key, stated in keyed:
            if (test.check_id, key) in APP_FIGURES:
                continue
            if key not in values:
                problems.append(f"test {test.id!r}: CHECK_THRESHOLDS[{test.check_id!r}] has no {key!r}")
            elif stated is not None and values[key] != stated:
                problems.append(f"test {test.id!r}: the catalogue states {key}={stated!r}; CHECK_THRESHOLDS holds {values[key]!r}")
        exported_tests.append({
            "id": test.id,
            "check_id": test.check_id,
            "category": category["id"],
            "pattern": pattern["id"],
            "detectors": list(test.detectors),
            "decide": _code_ref(test.decide),
            "thresholds": {key: values[key] for key in test.threshold_keys if key in values},
        })
        exported_detectors += [
            {"id": detector_id, "test": test.id, "function": _code_ref(by_detector[detector_id].function)}
            for detector_id in test.detectors if detector_id in by_detector
        ]
    for test_id, (_, _, authored) in placed.items():
        check = registries._catalogue_helpers().check_of(authored)
        if check in converted and test_id not in records:
            problems.append(f"check {check!r} is converted but its test {test_id!r} has no record")
    if problems:
        raise TestExportError("; ".join(problems))
    return {
        "version": TESTS_EXPORT_VERSION,
        "checks": {
            "converted": sorted(converted),
            "not_converted": sorted(set(TESTS_BY_CHECK) - converted),
        },
        "tests": exported_tests,
        "detectors": exported_detectors,
    }


def _distinct_sentence_quotes(text, includes):
    """Quote each distinct matching sentence once, at its first matching place."""
    seen = set()
    matches = []
    places = []
    for sentence, place in zip(split_sentences(text), _sentence_ranges(text)):
        sentence = sentence.strip()
        if sentence and sentence not in seen and includes(sentence):
            seen.add(sentence)
            matches.append(sentence)
            places.append(place)
    _carry_locations(places)
    return matches


def _dash_context_quotes(text, spans):
    dash_starts = {span["start"] for span in spans}
    matches = []
    places = []
    seen = set()
    for match in _EM_DASH_CONTEXT.finditer(text):
        if match.start() + match.group().index("\u2014") not in dash_starts:
            continue
        phrase = match.group().strip()
        key = phrase.lower()
        if key not in seen:
            seen.add(key)
            matches.append(phrase)
            places.append(_stripped_range(text, {"start": match.start(), "end": match.end()}))
    _carry_locations(places)
    return matches


def _curly_sentence_quotes(text, spans):
    if not spans:
        return []
    return _distinct_sentence_quotes(text, lambda sentence: any(mark in sentence for mark in CURLY_QUOTES))


def _lowered_span_quotes(text, spans):
    _carry_locations([[span["start"], span["end"]] for span in spans])
    return [span["text"].lower() for span in spans]


def _rhetorical_beat_quotes(text, spans):
    beats = _rhetorical_question_reading(text)
    _carry_locations([[start, end] for _, start, end in beats])
    return [beat for beat, _, _ in beats]


def _clipped_sentence_quotes(reading, limit, strip, text, spans):
    found = reading(text)
    matches = [(sentence.strip() if strip else sentence)[:limit] for _, sentence in found]
    _carry_locations([
        _range_at(text, match, span["start"] if span["text"] else None)
        for match, (span, _) in zip(matches, found)
    ])
    return matches


_SPAN_TEST_QUOTE_READERS = {
    "no-em-dashes": _dash_context_quotes,
    "no-curly-quotes": _curly_sentence_quotes,
    "no-manufactured-insight": _lowered_span_quotes,
    "no-rhetorical-questions": _rhetorical_beat_quotes,
    "no-modal-stacks": partial(_clipped_sentence_quotes, _modal_stack_reading, 100, True),
    "no-false-ranges": partial(_clipped_sentence_quotes, _false_range_reading, 160, False),
}


# These messages are the diagnostics read by developer reports, not test decisions.
_SPAN_TEST_DIAGNOSTICS = registries.load_vocabulary()["span_test_diagnostics"]
_LOWERED_SPAN_TEST_PATTERNS = {
    "no-collaborative-artifacts": (COLLABORATIVE_ARTIFACTS, None),
    "no-filler-phrases": (FILLER_PHRASES, None),
    "no-placeholder-residue": (PLACEHOLDER_PATTERNS, None),
    "no-dramatic-transitions": (DRAMATIC_TRANSITIONS, None),
    "no-corporate-ai-speak": (CORPORATE_AI_SPEAK, None),
    "no-false-concession-hedges": (FALSE_CONCESSION_PATTERNS, None),
    "no-orphaned-demonstratives": (_orphaned_demonstrative_patterns, _relative_that_refused),
    "no-bland-critical-template": (BLAND_CRITICAL_TEMPLATE, None),
    "no-rubric-echoing": (RUBRIC_ECHO_PATTERNS, None),
    "no-notability-claims": (NOTABILITY_CLAIMS, _notability_refused),
    "no-knowledge-cutoff-disclaimers": (KNOWLEDGE_CUTOFF_DISCLAIMERS, None),
}
_HEADING_SPAN_READERS = {
    "no-title-case-headings": _title_case_reading,
    "no-parenthetical-headings": _parenthetical_heading_reading,
}


def _hedge_matches(text):
    return [match for _, _, accepted in _hedge_reading(text) for match in accepted]


# Readers recover what the detectors matched when lowercasing changes the length
# of the text. Promotional words were read on the clinically masked text.
_LOWERED_SPAN_GROUPS = {
    "generic_conclusion_spans": (_generic_conclusion_reading, None),
    "soft_phrase_spans": (partial(_lowered_list_reading, patterns=SOFT_SCAFFOLD_PHRASES), None),
    "check_hedging_density": (_hedge_matches, None),
    "PROMOTIONAL": (lambda text: _promotional_reading(text)[0], _mask_clinical_hearing_loss),
    "SIGNIFICANCE_INFLATION": (lambda text: _significance_reading(text)[0], None),
}
_SPELLING_SPAN_GROUPS = {"british_spans": BRITISH_SPELLINGS, "american_spans": AMERICAN_SPELLINGS}
_SPAN_DIAGNOSTIC_FLOORS = {"no-excessive-hedging": "minimum_quoted_candidates"}


def _span_group_matches(test_id, detector_id, text, spans):
    quote_reader = _SPAN_TEST_QUOTE_READERS.get(test_id)
    if quote_reader is not None:
        return quote_reader(text, spans)
    pattern_settings = _LOWERED_SPAN_TEST_PATTERNS.get(test_id)
    if pattern_settings is not None:
        patterns, refuse = pattern_settings
        if callable(patterns):
            patterns = patterns()
        return lowered_slices(text, spans, lambda: _lowered_list_reading(text, patterns, refuse))
    heading_reader = _HEADING_SPAN_READERS.get(test_id)
    if heading_reader is not None:
        headings = heading_reader(text)
        _carry_locations([at for _, at in headings])
        return [heading for heading, _ in headings]
    if test_id == "no-symmetric-list-items":
        return [item for _, item in _symmetric_list_reading(text)]
    if test_id == "no-vague-attributions":
        return [span["text"].lower() for span in spans]
    lowered_group = _LOWERED_SPAN_GROUPS.get(detector_id)
    if lowered_group is not None:
        reader, prepare = lowered_group
        read_text = prepare(text) if prepare is not None else text
        return lowered_slices(read_text, spans, lambda: reader(text))
    if detector_id == "soft_report_openers":
        return [opener for _, opener in _report_opener_reading(text)]
    spelling_patterns = _SPELLING_SPAN_GROUPS.get(detector_id)
    if spelling_patterns is not None:
        return [match for _, _, match in _spelling_reading(text, spelling_patterns)]
    limit = _SPAN_TEST_DIAGNOSTICS[test_id].get("quote_characters")
    return [span["text"][:limit] for span in spans]


def _span_test_diagnostic(test_id, fired, matches, groups, count):
    messages = _SPAN_TEST_DIAGNOSTICS[test_id]
    quote_floor = _SPAN_DIAGNOSTIC_FLOORS.get(test_id)
    if "below_minimum" in messages:
        show_matches = fired if quote_floor is None else count >= threshold_value(test_id, quote_floor)
        template = messages["found" if show_matches else "below_minimum"]
    else:
        template = messages["found" if matches else "clear"]
    spellings = {group: sorted(set(groups[group])) for group in _SPELLING_SPAN_GROUPS} if (
        test_id == "no-mixed-spelling-conventions" and fired
    ) else {}
    return template.format(
        count=count, matches=matches, first_three=matches[:3], first_five=matches[:5],
        first_six=matches[:6], first_eight=matches[:8], **spellings, **CHECK_THRESHOLDS.get(test_id, {}),
    )


def project_span_test(test_id, text):
    """Form the draft formatter's result from the test's ordered span groups."""
    with _shared_readings():
        result = run_test(test_id, text)
        evidence = result["evidence"]
        fired = result["fired"]
        if test_id == "no-mixed-spelling-conventions" and not fired:
            evidence = {}
        groups = {
            detector_id: _span_group_matches(test_id, detector_id, text, spans)
            for detector_id, spans in evidence.items()
        }
    matches = [match for group in groups.values() for match in group]
    count = sum(map(len, evidence.values())) if test_id in _SPAN_TEST_QUOTE_READERS else len(matches)
    display = _SPAN_TEST_DIAGNOSTICS[test_id]
    if display.get("source_locations"):
        _carry_locations([[span["start"], span["end"]] for spans in evidence.values() for span in spans])
    elif "quote_characters" in display:
        _carry_locations([
            [span["start"], span["start"] + len(match)]
            for detector_id, spans in evidence.items()
            for span, match in zip(spans, groups[detector_id])
        ])
    return {
        "text": test_id,
        "passed": not fired,
        "matches": matches,
        "evidence": _span_test_diagnostic(test_id, fired, matches, groups, count),
    }


_MEASURE_TEST_DIAGNOSTICS = registries.load_vocabulary()["measure_test_diagnostics"]


def _measure_test_populations(test_id, text, values):
    if test_id == "paragraph-length-uniformity":
        return {"minimum_paragraphs": len(values)}
    if test_id == "sentence-length-variance":
        return {"minimum_sentences": len(values), "minimum_words": len(text.split())}
    if test_id == "vocabulary-diversity":
        return {"minimum_words": len(_letter_words(text))}
    token_floor = "minimum_rated_words" if test_id == "concreteness-average" else "minimum_word_tokens"
    return {"minimum_words": len(strip_front_matter(text).split()), token_floor: len(values)}


def project_measure_test(test_id, text):
    """Report a registered numerical test's measurement and its own decision."""
    with _shared_readings():
        test = run_test(test_id, text)
        (values,) = test["evidence"].values()
        populations = _measure_test_populations(test_id, text, values)
    messages = _MEASURE_TEST_DIAGNOSTICS[test_id]
    thresholds = CHECK_THRESHOLDS[test_id]
    fields = {"count": len(values), "words": populations.get("minimum_words"), **thresholds}
    result = {"text": test_id, "passed": not test["fired"]}
    for requirement, observed in populations.items():
        needed = 1 if requirement in {"minimum_word_tokens", "minimum_rated_words"} else thresholds[requirement]
        if observed < needed:
            return {
                **result,
                "evidence": messages["skipped"].format(**fields),
                **_activation_shortfall(requirement, needed, observed),
            }

    if test_id == "sentence-length-variance":
        measurement = stdev(values)
        result["metric_number"] = measurement
    elif test_id == "paragraph-length-uniformity":
        average = sum(values) / len(values)
        measurement = stdev(values) / average if average else 0
        result["metric_number"] = measurement
    else:
        measurement = sum(values) / len(values)
    if test_id == "vocabulary-diversity":
        fields.update(
            window=min(max(thresholds["window_words"], 1), fields["words"]),
            plural="s" if len(values) != 1 else "",
            tier=messages["upper_tier"] if measurement >= thresholds["upper_tier_mattr"] else "",
        )
    fields["measurement"] = measurement
    result["metric"] = messages["metric"].format(**fields) if test["fired"] else None
    evidence = messages.get("flagged", messages["clear"]) if test["fired"] else messages["clear"]
    result["evidence"] = evidence.format(**fields)
    return result


_CONTEXT_MEASURE_DIAGNOSTICS = registries.load_vocabulary()["context_measure_diagnostics"]


def _opener_run_quotes(test_id, text, fired):
    paragraph = test_id == "no-paragraph-anaphora"
    if paragraph:
        openers, run, starts = _paragraph_anaphora_reading(text)
    else:
        sentences, run = _anaphora_reading(text)
        minimum_run = threshold_value(test_id, "minimum_run")
        if len(sentences) < minimum_run:
            return [], {}, _activation_shortfall("minimum_sentences", minimum_run, len(sentences))

    length, opener, end = run
    matches = []
    if fired:
        winning_run = slice(end - length + 1, end + 1)
        if paragraph:
            matches = [line[:80] for _, line in openers[winning_run]]
            places = [[start, start + len(quote)] for start, quote in zip(starts[winning_run], matches)]
        else:
            kept = [
                (sentence.strip(), place)
                for sentence, place in zip(sentences[winning_run], _sentence_ranges(text)[winning_run])
                if sentence.strip()
            ]
            matches = [sentence for sentence, _ in kept]
            places = [place for _, place in kept]
        _carry_locations(places)
    return matches, {"count": length, "opener": opener}, {}


def _negation_quotes(text, result):
    _, words = _negation_reading(text)
    minimum_words = threshold_value("no-negation-density", "minimum_words")
    if words < minimum_words:
        return None, {"words": words, "minimum_words": minimum_words}, _activation_shortfall(
            "minimum_words", minimum_words, words,
        )

    markers, = result["evidence"]["negation_count"]
    rate, = result["evidence"]["negation_density"]
    matches = []
    if result["fired"]:
        patterns = [re.compile(pattern, flags=re.IGNORECASE) for pattern in NEGATION_DENSITY_MARKERS]
        matches = _distinct_sentence_quotes(text, lambda sentence: any(p.search(sentence) for p in patterns))
    return matches, {"count": markers, "rate": rate}, {}


def project_context_measure(test_id, text):
    """Report a test whose measurement and quoted context are different."""
    with _shared_readings():
        result = run_test(test_id, text)
        fired = result["fired"]
        if test_id == "no-negation-density":
            matches, fields, activation = _negation_quotes(text, result)
        elif test_id == "no-this-chains":
            length, matches, places = _this_chain_reading(text)
            _carry_locations(places)
            fields = {"count": length}
            activation = {}
        else:
            matches, fields, activation = _opener_run_quotes(test_id, text, fired)

    state = "inactive" if activation else "found" if fired else "clear"
    return {
        "text": test_id,
        "passed": not fired,
        **({"matches": matches} if matches is not None else {}),
        "evidence": _CONTEXT_MEASURE_DIAGNOSTICS[test_id][state].format(**fields),
        **activation,
    }


def _listed_rate_details(test_id, text, result):
    if test_id == "no-forced-triads":
        spans = result["evidence"]["triad_spans"]
        matches = [span["text"] for span in spans]
        _carry_locations([_stripped_range(text, span) for span in spans])
        count = len(matches)
        # The floors and the rate the test decided on, from the same `_rate_gate`.
        gate = _rate_gate("no-forced-triads", count, len(text.split()))
        rate = gate["rate"]
        if not gate["long_enough"]:
            evidence = (
                f"Triads: {count}; below minimum length "
                f"({gate['words']}/{gate['minimum_words']} words)"
            )
        elif not gate["enough_candidates"]:
            evidence = (
                f"Triads: {count}; below minimum count "
                f"({count}/{gate['minimum_candidates']})"
            )
        elif result["fired"]:
            evidence = f"Found {count} triad(s) at {rate:.1f} per 1000 words: {matches}"
        else:
            evidence = f"Triads: {count} at {rate:.1f} per 1000 words"
        return {
            "candidate_count": count,
            "matches": matches,
            "evidence": evidence,
            **_rate_activation(gate, count),
        }
    if test_id == "no-tidy-paragraph-endings":
        endings, _, places = _tidy_ending_reading(text)
        _carry_locations(places)
        maximum_rate = threshold_value("no-tidy-paragraph-endings", "maximum_rate_per_1000")
        (rate,) = result["evidence"]["tidy_density"]
        flagged = result["fired"]
        return {
            "matches": endings,
            "metric_number": rate,
            "evidence": (
                f"Found {len(endings)} tidy paragraph ending(s), {rate:.1f} per 1000 words "
                f"(target: <{maximum_rate:g}): {endings[:5]}"
                if flagged
                else f"Tidy paragraph endings: {len(endings)} ({rate:.1f} per 1000 words)"
            ),
        }
    matches = [span["text"] for span in result["evidence"]["bold_spans"]]
    total = len(matches)
    # A raw count is length-biased: a 4,000-word document reaches four bold spans
    # more readily than a 1,000-word one whatever wrote it, which is how this check
    # came to flag 8% of human documents against 2% of generated ones. Measured as a
    # rate the direction corrects. 2.0 per 1000 is four spans at the corpus median
    # length, so the cut-off is unchanged for a typical document.
    maximum_rate = threshold_value("no-boldface-overuse", "maximum_rate_per_1000")
    rate = _bold_rate(total, text)
    flagged = result["fired"]
    return {
        "matches": matches,
        "metric_number": rate,
        "evidence": (
            f"Found {total} bold span(s) in prose, {rate:.1f} per 1000 words "
            f"(target: <{maximum_rate:g}): {matches[:5]}"
            if flagged
            else f"Bold spans in prose: {total} ({rate:.1f} per 1000 words)"
        ),
    }


def _distinct_word_details(test_id, text, result):
    if test_id == "no-ghost-spectral-density":
        (spans,) = result["evidence"].values()
        hits = lowered_slices(text, spans, lambda: _lowered_list_reading(text, _ghost_spectral_patterns()))
        found = sorted(set(hits))
        # Each word listed once, at a place its detector selected it: the first after the word listed before it, else
        # its first.
        places, cursor = [], 0
        for word in found:
            mine = [[span["start"], span["end"]] for hit, span in zip(hits, spans) if hit == word]
            place = next((at for at in mine if at[0] >= cursor), mine[0])
            places.append(place)
            cursor = place[1]
        _carry_locations(places)
        count = len(hits)
        return {
            # The report quotes the distinct words; repeating "hidden" three times
            # tells a reader nothing the count does not. The count still governs, so
            # it is carried separately rather than inferred from the quoted list.
            "matches": found,
            "candidate_count": count,
            "evidence": (
                f"Found {count} ghost/spectral words: {found}"
                if result["fired"]
                else f"Ghost/spectral words: {count}"
            ),
        }
    words = QUIETNESS_WORDS
    count = len(result["evidence"]["check_quietness"])
    word_count = len(text.lower().split())
    density = count / max(word_count, 1) * 1000
    flagged = result["fired"]
    matches = []
    if flagged:
        word_re = re.compile(r"\b(?:" + "|".join(words) + r")\b", re.IGNORECASE)
        seen = set()
        ranges = []
        for m in word_re.finditer(text):
            verbatim = m.group(0)
            key = verbatim.lower()
            if key not in seen:
                seen.add(key)
                matches.append(verbatim)
                ranges.append([m.start(), m.end()])
        _carry_locations(ranges)
    return {
        "matches": matches,
        # The number the threshold binds to: occurrences, repeats counted.
        # `matches` stays deduplicated for display, so without this the
        # enrichment would expose the distinct-word count instead.
        "candidate_count": count,
        "evidence": (
            f"Found {count} quietness words ({density:.1f} per 1000 words)"
            if flagged
            else f"Quietness words: {count}"
        ),
    }


def _heading_details(test_id, text, result):
    if test_id == "no-heading-one-liners":
        found = _heading_one_liner_reading(text)
        # Each finding quotes the heading's words and the sentence under it, two slices of the draft (PD-154); a
        # sentence past HEADING_ONE_LINER_QUOTE_CHARACTERS is cut there and marked with an ellipsis. The editor lists
        # them (`listed_matches`): they keep no place.
        # The sentence is its paragraph in the draft, from its true start to its true end: with quotations off the
        # read copy blanks a quotation, which its strip would cut off wherever it stands. The paragraph's bounds are
        # the blank-line breaks around the read sentence, which the blanking keeps.
        draft = _run_draft if _run_draft is not None and len(_run_draft) == len(text) else text
        matches, places = [], []
        for span, heading in found:
            paragraph_start = text.rfind("\n\n", 0, span["start"])
            paragraph_start = 0 if paragraph_start < 0 else paragraph_start + 2
            paragraph_end = text.find("\n\n", span["start"])
            paragraph_end = len(text) if paragraph_end < 0 else paragraph_end
            paragraph = draft[paragraph_start:paragraph_end]
            sentence_start = paragraph_start + len(paragraph) - len(paragraph.lstrip())
            sentence_end = paragraph_start + len(paragraph.rstrip())
            end = min(sentence_end, sentence_start + HEADING_ONE_LINER_QUOTE_CHARACTERS)
            matches += [heading["text"], text[sentence_start:end] + ("\u2026" if end < sentence_end else "")]
            places += [[heading["start"], heading["end"]], [sentence_start, end]]
        _carry_locations(places)
        passed = not result["fired"]
        return {
            "matches": [] if passed else matches,
            # The places as given: a cut sentence's quote ends in an ellipsis, so no search could place it.
            "locations": [] if passed else places,
            "listed_matches": True,
            "candidate_count": 0 if passed else len(found),
            "evidence": (
                f"Found {len(found)} heading(s) each followed by a one-sentence paragraph"
                if not passed
                else f"One-line sections under headings: {len(found)}"
            ),
        }
    units = _over_framed_naming_units(text)
    hits = [u for u in units if u["flag"]]
    return {
        "matches": [text[u["start"]:u["end"]] for u in hits],
        "locations": [[u["start"], u["end"]] for u in hits],
        "candidate_count": len(units),
        "evidence": (
            f"{len(hits)} of {len(units)} headings and labels are over-framed: "
            + ", ".join(repr(u["label"]) for u in hits)
            if hits else f"No over-framed naming in {len(units)} headings and labels"
        ),
    }


def _context_details(test_id, text, result):
    if test_id == "no-formulaic-social-posts":
        matches = [span["text"] for span in result["evidence"]["social_spans"]]
        subtypes = sorted({subtype for _, _, _, subtype in _social_post_reading(text)})
        return {
            "matches": matches,
            "subtypes": subtypes,
            "evidence": (
                f"Found {len(matches)} formulaic social-post frame(s) "
                f"across {', '.join(subtypes)}: {matches}"
                if matches
                else "No formulaic social-post frames"
            ),
        }
    if test_id == "no-negative-parallelisms":
        spans = result["evidence"]["check_negative_parallelisms"]
        verbatim = [span["text"].strip() for span in spans]
        _carry_locations([_stripped_range(text, span) for span in spans])
        count = len(verbatim)
        return {
            "matches": verbatim,
            "candidate_count": count,
            "evidence": (
                f"Found {count} negative-parallelism occurrence(s)"
                if count > 0
                else "No negative parallelisms"
            ),
        }
    minimum_per_sentence = threshold_value(
        "no-compound-modifier-density", "minimum_per_sentence"
    )
    flagged = [modifiers for _, modifiers in _compound_modifier_reading(text)]
    return {
        "evidence": (
            f"Found {len(flagged)} sentence(s) with ≥{minimum_per_sentence} "
            f"AI compound modifiers: {flagged[:2]}"
            if flagged
            else "No dense compound-modifier sentences"
        ),
    }


_DETAILED_TEST_READERS = {
    "no-forced-triads": _listed_rate_details,
    "no-tidy-paragraph-endings": _listed_rate_details,
    "no-boldface-overuse": _listed_rate_details,
    "no-ghost-spectral-density": _distinct_word_details,
    "no-quietness-obsession": _distinct_word_details,
    "no-heading-one-liners": _heading_details,
    "no-over-framed-naming": _heading_details,
    "no-formulaic-social-posts": _context_details,
    "no-negative-parallelisms": _context_details,
    "no-compound-modifier-density": _context_details,
}


def project_detailed_test(test_id, text):
    """Format a registered test's context or measurements for its report."""
    with _shared_readings():
        result = run_test(test_id, text)
        details = _DETAILED_TEST_READERS[test_id](test_id, text, result)
    return {"text": test_id, "passed": not result["fired"], **details}


def _vocabulary_report_details(text, results):
    _, worst_words, (document_families, document_matches, document_places), worst_places = _ai_vocabulary_reading(text)
    (max_count,) = results["no-ai-vocabulary-clustering/paragraph"]["evidence"]["ai_paragraph_max/paragraph"]
    # Also report total count across the whole text
    text_lower = text.lower()
    total = len(_find_ai_words(text_lower, text))
    cluster = results["no-ai-vocabulary-clustering/paragraph"]["fired"]
    document_pair = results["no-ai-vocabulary-clustering/families"]["fired"]
    family_evidence = ", ".join(
        f"{family}={occurrences}"
        for family, occurrences in document_families.items()
    )
    if cluster:
        evidence = f"Worst paragraph has {max_count} AI words: {worst_words} ({total} total in text)"
        if document_pair:
            evidence += f"; document-wide term families: {family_evidence}"
    elif document_pair:
        evidence = f"Document-wide term families: {family_evidence} ({total} total AI words in text)"
    else:
        evidence = f"Max AI words per paragraph: {max_count} ({total} total in text)"
    result = {
        "evidence": evidence,
    }
    # Only the document-family branch carries structured matches. DR-126B fixed
    # that deliberately: `worst_words` comes from a lowercased paragraph, so it
    # cannot supply the source casing and order the structured evidence contract
    # requires, and the paragraph branch falls back to evidence parsing instead.
    if cluster:
        # The paragraph test quotes its words where they stand in the draft (the wrapper cuts each from the draft
        # by place), not as the lowercased evidence above names them.
        result["test_places"] = {"no-ai-vocabulary-clustering/paragraph": worst_places}
    if document_pair:
        result["matches"] = document_matches
        result["match_tests"] = [["no-ai-vocabulary-clustering/families"]] * len(document_matches)

        _carry_locations(document_places)
    return result


def _copula_report_details(text, results):
    patterns = COPULA_AVOIDANCE + _COPULA_FEATURE_BASE
    spans = results["no-copula-avoidance/patterns"]["evidence"]["copula_pattern_spans/patterns"]
    matches = lowered_slices(text, spans, lambda: _lowered_list_reading(text, patterns))
    lead = _copula_lead_reading(text)
    places = [[span["start"], span["end"]] for span in spans]
    match_tests = [["no-copula-avoidance/patterns"]] * len(matches)
    if lead is not None:
        matches.append(lead[0])
        places.append(lead[1])
        match_tests.append(["no-copula-avoidance/lead"])
    _carry_locations(places)
    count = len(matches)
    return {
        "matches": matches,
        "match_tests": match_tests,
        "evidence": f"Found {count}: {matches}" if count > 0 else "None found: " + check_test_names("no-copula-avoidance"),
    }


def _participial_span_details(text, results):
    initial = results["no-superficial-ing/initial"]
    trailing = results["no-superficial-ing/trailing"]
    spans = trailing["evidence"]["ing_trailing_spans/trailing"] + initial["evidence"]["ing_initial_spans/initial"]
    verbatim = [re.sub(r"\s+", " ", span["text"]).strip() for span in spans]
    _carry_locations([_stripped_range(text, span) for span in spans])
    count = len(verbatim)
    return {
        "matches": verbatim,
        "match_tests": ([["no-superficial-ing/trailing"]] * len(trailing["evidence"]["ing_trailing_spans/trailing"])
                        + [["no-superficial-ing/initial"]] * len(initial["evidence"]["ing_initial_spans/initial"])),
        "evidence": (
            f"Found {count} tacked-on -ing phrase(s)"
            if count > 0
            else "No superficial -ing phrases"
        ),
    }


def _list_report_details(text, results):
    block_readings = results["no-excessive-lists/blocks"]["evidence"]
    items = block_readings["list_item_spans/blocks"]
    blocks = block_readings["list_block_spans/blocks"]
    item_lines = [span["text"] for span in items]
    _carry_locations([[span["start"], span["end"]] for span in items])
    bullet_lines = len(item_lines)
    list_blocks = len(blocks)
    total_lines = max(len(text.strip().split('\n')), 1)
    ratio = bullet_lines / total_lines
    return {
        "matches": item_lines,
        "match_tests": [list(results)] * len(item_lines),
        "evidence": (
            f"List items: {bullet_lines} across {list_blocks} block(s); "
            f"line ratio: {ratio:.0%} ({bullet_lines}/{total_lines})"
        ),
    }


def _countdown_report_details(text, results):
    reveal = results["no-countdown-negation/reveal"]
    if reveal["fired"]:
        spans = reveal["evidence"]["countdown_reveal_spans/reveal"]
        matches = [span["text"] for span in spans]
        _carry_locations([[span["start"], span["end"]] for span in spans])
        return {
            "matches": matches,
            "match_tests": [["no-countdown-negation/reveal"]] * len(matches),
            "evidence": f"Found {len(matches)}: " + registries.test_for("no-countdown-negation/reveal")["name"],
        }
    if results["no-countdown-negation/same_subject"]["fired"]:
        max_run, longest, longest_places = _countdown_subject_reading(text)
        _carry_locations(longest_places)
        return {
            # The run, so the finding is quotable rather than a bare count.
            "matches": longest,
            "match_tests": [["no-countdown-negation/same_subject"]] * len(longest),
            "evidence": f"Found {max_run} consecutive same-subject negation sentences",
        }

    return {
        "evidence": "None found: " + check_test_names("no-countdown-negation"),
    }


def _section_report_details(text, results):
    reading = _section_scaffolding_reading(text)
    lines, code_lines, counts = reading["lines"], reading["code_lines"], reading["counts"]
    structural_matches = []
    structural_places = []
    structural_tests = []
    for test_id, part in (
        ("no-section-scaffolding/divider", "dividers"),
        ("no-section-scaffolding/deep_start", "deep_starts"),
        ("no-section-scaffolding/skipped_level", "skipped_levels"),
    ):
        if results[test_id]["fired"]:
            structural_matches += reading[part]
            structural_places += reading["places"][part]
            structural_tests += [[test_id]] * len(reading[part])
    # Flag any normalised line that repeats enough times
    minimum_repeats = threshold_value("no-section-scaffolding", "minimum_repeats")
    repeated = (
        {label: n for label, n in counts.items() if n >= minimum_repeats}
        if results["no-section-scaffolding/repeated"]["fired"] else {}
    )
    if repeated or structural_matches:
        verbatim = []
        verbatim_places = []
        if repeated:
            worst = max(repeated, key=repeated.get)
            # Re-find the verbatim label in the original text (case preserved), at the line it stands on.
            seen = set()
            for label_lc in sorted(repeated, key=lambda k: -repeated[k]):
                for line_number, line in enumerate(lines):
                    if line_number in code_lines:
                        continue
                    stripped = _HEADING_MARKER.sub('', line.strip()).strip()
                    if stripped.lower() == label_lc and stripped not in seen:
                        seen.add(stripped)
                        verbatim.append(stripped)
                        at = reading["starts"][line_number] + line.rfind(stripped)
                        verbatim_places.append([at, at + len(stripped)])
                        break
        _carry_locations(verbatim_places + structural_places)
        evidence_parts = []
        if repeated:
            evidence_parts.append(f"'{worst}' repeated {repeated[worst]} times")
        if structural_matches:
            evidence_parts.append(
                f"{len(structural_matches)} heading-structure issue(s)"
            )
        return {
            "matches": verbatim + structural_matches,
            "match_tests": [["no-section-scaffolding/repeated"]] * len(verbatim) + structural_tests,
            "evidence": "; ".join(evidence_parts),
        }
    return {
        "evidence": "No repeated section labels",
    }


def _signal_stacking_report_details(text, results):
    result = results["overall-signal-stacking"]
    points = result["evidence"]
    vocab = vocabulary_signal_stacking_profile(signal_stacking_text(text))
    components = []
    component_points = {}
    for name, _check_id, _label in SIGNAL_STACKING_COMPONENTS:
        if _signal_stacking_outcome(name, text)["failed"]:
            component_points[name] = points["s1_points/" + name]
            components.append(signal_stacking_label(name))
    score = signal_stacking_score(points)
    minimum_score = threshold_value("overall-signal-stacking", "minimum_points")
    failed = result["fired"]
    return {
        "score": score,
        "threshold": minimum_score,
        "components": components,
        "component_points": component_points,
        "vocabulary_signal_stacking": {
            "points": vocab["points"],
            "reasons": vocab["reasons"],
            "worst_generic": vocab["worst_generic"],
            "gptzero_matches": vocab["gptzero_matches"],
            "kobak_style_distinct": vocab["kobak"]["style_distinct"],
            "kobak_style_density": vocab["kobak"]["style_density"],
            "kobak_style_sample": vocab["kobak"]["style_sample"],
        },
        "evidence": (
            f"Overall signal stacking {score}/{minimum_score} from [{', '.join(components)}]; "
            f"vocab={vocab['points']} point(s), "
            f"worst_generic={vocab['worst_generic']}, "
            f"gptzero={vocab['gptzero_matches']}, "
            f"kobak={vocab['kobak']['style_distinct']} distinct/"
            f"{vocab['kobak']['style_density']:.1f}/1000, "
            f"sample={vocab['kobak']['style_sample']}"
            if failed
            else (
                f"Overall signal stacking {score}/{minimum_score} from [{', '.join(components)}]; "
                f"vocab={vocab['points']} point(s), "
                f"worst_generic={vocab['worst_generic']}, "
                f"gptzero={vocab['gptzero_matches']}, "
                f"kobak={vocab['kobak']['style_distinct']} distinct/"
                f"{vocab['kobak']['style_density']:.1f}/1000"
            )
        ),
    }


_COMBINED_TEST_REPORTS = {
    "no-ai-vocabulary-clustering": _vocabulary_report_details,
    "no-staccato-sequences": _staccato_report_details,
    "no-copula-avoidance": _copula_report_details,
    "no-superficial-ing": _participial_span_details,
    "no-excessive-lists": _list_report_details,
    "no-countdown-negation": _countdown_report_details,
    "no-section-scaffolding": _section_report_details,
    "overall-signal-stacking": _signal_stacking_report_details,
}


def project_combined_tests(check_id, text):
    """Format the results of a check with several tests, or the Signal stacking summary."""
    with _shared_readings():
        results = {row["test"]: row for row in run_check_tests(check_id, text)}
        details = _COMBINED_TEST_REPORTS[check_id](text, results)
    return {"text": check_id, "passed": not any(row["fired"] for row in results.values()), **details}


LEXICAL_CHECKS = {
    "no-ai-vocabulary-clustering", "no-nonliteral-land-surface",
    "no-manufactured-insight", "no-performed-candour",
    "no-formulaic-social-posts",
    "no-collaborative-artifacts", "no-promotional-language",
    "no-significance-inflation", "no-negative-parallelisms",
    "no-copula-avoidance", "no-filler-phrases", "no-generic-conclusions",
    "no-false-concession-hedges", "no-soft-scaffolding",
    "no-orphaned-demonstratives", "no-superficial-ing",
    "no-ghost-spectral-density", "no-quietness-obsession",
    "no-dramatic-transitions", "no-formulaic-openers",
    "no-corporate-ai-speak", "no-excessive-hedging",
    "no-tidy-paragraph-endings", "no-bland-critical-template",
    "no-rubric-echoing", "no-notability-claims", "no-vague-attributions",
    "no-compound-modifier-density", "no-knowledge-cutoff-disclaimers",
}

STATISTICAL_CHECKS = {
    "sentence-length-variance", "word-length-average", "concreteness-average", "no-excessive-lists", "no-this-chains",
    "no-countdown-negation", "no-negation-density",
    "paragraph-length-uniformity", "vocabulary-diversity",
    "no-section-scaffolding", "no-compound-modifier-density",
    "no-paragraph-anaphora", "no-heading-one-liners", "no-modal-stacks",
    # The Biber and Xia feature-rate checks (B7 to B12). They report a density
    # and no longer carry a phrase list, so `lexical` stopped describing them.
    "no-nominalisation-rate", "no-that-relative-rate",
    "no-participial-clause-rate", "no-passive-voice-rate",
    "no-it-pronoun-rate", "no-latinate-verb-rate",
}

AGGREGATE_CHECKS = {"overall-signal-stacking"}

CHECK_THRESHOLDS = {
    "overall-signal-stacking": {
        "minimum_points": 4,
        # Vocabulary contribution (vocabulary_signal_stacking_profile).
        "generic_cluster_two_point_minimum": 4,
        "generic_cluster_one_point_minimum": 2,
        "gptzero_minimum_phrases": 2,
        "kobak_two_point_minimum_density": 35,
        "kobak_one_point_minimum_density": 20,
        "kobak_one_point_distinct_ratio_words": 25,
        "kobak_one_point_distinct_cap": 12,
        "kobak_one_point_distinct_minimum": 3,
        "kobak_two_point_distinct_ratio_words": 12,
        "kobak_two_point_distinct_cap": 25,
        "kobak_two_point_distinct_minimum": 5,
        # Component weights for Signal stacking.
        "weight_single_clause_contrast": 1,
        "weight_manufactured_insight": 2,
        # negative_parallelism has no weight entry: its points always come
        # from the occurrence-count formula, capped by
        # negative_parallelism_maximum_points below, so a declared weight
        # would be a reported number that governs nothing.
        "weight_formulaic_openers": 1,
        "weight_soft_scaffolding": 1,
        "weight_section_scaffolding": 1,
        "weight_tidy_endings": 1,
        "weight_paragraph_uniformity": 2,
        "weight_excessive_lists": 1,
        "weight_collaborative_artifacts": 2,
        "weight_generic_conclusions": 2,
        "weight_bland_critical_template": 1,
        "weight_false_concession": 1,
        "negative_parallelism_maximum_points": 4,
    },
    "no-staccato-sequences": {
        "minimum_run": 3,
        "minimum_repeated_opener_run": 2,
        "rate_minimum_words": 100,
        "maximum_short_rate_per_1000": 30.0,
        "maximum_mean_sentence_words": 15.0,
        "minimum_mean_sentences": 6,
        "run_short_sentence_words": 6,
        "rate_short_sentence_words": 10,
        "mean_band_sample_words": 3,
    },
    "no-soft-scaffolding": {"minimum_candidates": 2},
    "no-orphaned-demonstratives": {"minimum_candidates": 3},
    "no-rhetorical-questions": {
        "minimum_candidates": 1,
        "maximum_prompt_words": 4,
        "maximum_answer_words": 12,
        "maximum_answer_characters": 99,
    },
    "no-ghost-spectral-density": {"minimum_candidates": 3},
    "no-quietness-obsession": {"minimum_candidates": 4},
    "no-false-ranges": {
        "minimum_pairs_per_sentence": 2,
        "maximum_pair_characters": _FALSE_RANGE_MAXIMUM_PAIR_CHARACTERS,
    },
    "no-title-case-headings": {"minimum_heading_words": 3},
    "no-ai-vocabulary-clustering": {"minimum_cluster_terms": 3, "minimum_term_families": 2},
    "no-modal-stacks": {"minimum_per_sentence": 3},
    "no-anaphora": {"minimum_run": 3},
    "no-paragraph-anaphora": {"minimum_run": 3},
    "no-this-chains": {"minimum_run": 3},
    "no-countdown-negation": {"minimum_negations": 2, "minimum_run": 3},
    "no-excessive-lists": {"minimum_items": 8, "minimum_blocks": 2, "minimum_line_ratio": 0.3},
    "no-symmetric-list-items": {"minimum_items": 3, "maximum_deviation": 2},
    "no-unicode-flair": {"minimum_candidates": 2},
    "no-excessive-hedging": {"minimum_candidates": 2, "minimum_quoted_candidates": 3},
    "paragraph-length-uniformity": {"minimum_paragraphs": 7, "maximum_cv": 0.26, "minimum_paragraph_words": 25},
    "word-length-average": {"minimum_words": 100, "maximum_mean_characters": 4.80},
    "concreteness-average": {"minimum_words": 100, "maximum_mean_concreteness": 2.915},
    # The B7 activation review on 2026-09-18 kept the word floor at
    # 100 because no alternative earns its cost, and the candidate rule stays at occurrences.
    # If B7 detection changes materially, all three controls are reassessed together.
    # app_maximum_rate_per_1000 is the app's rate for the same test (PD-203): the app finds nominalisations
    # with its own detector, so it has its own number. grade.py does not apply it or report it.
    "no-nominalisation-rate": {"minimum_words": 100, "minimum_candidates": 3, "maximum_rate_per_1000": 32.0,
                               "app_maximum_rate_per_1000": 35.0},
    "no-that-relative-rate": {"minimum_words": 100, "minimum_candidates": 3, "maximum_rate_per_1000": 4.5},
    "no-participial-clause-rate": {"minimum_words": 100, "minimum_candidates": 3, "maximum_rate_per_1000": 5.5},
    "no-passive-voice-rate": {"minimum_words": 100, "minimum_candidates": 3, "maximum_rate_per_1000": 5.0},
    "no-it-pronoun-rate": {"minimum_words": 100, "minimum_candidates": 3, "maximum_rate_per_1000": 18.0},
    "no-latinate-verb-rate": {"minimum_words": 100, "minimum_candidates": 3, "maximum_rate_per_1000": 2.5},
    "no-tidy-paragraph-endings": {
        "minimum_candidates": 1,
        "maximum_rate_per_1000": 0.5,
        "tidy_minimum_sentence_words": 4,
        "tidy_maximum_abstract_sentence_words": 14,
        "tidy_maximum_balanced_sentence_words": 18,
        "tidy_minimum_clause_words": 2,
        "tidy_maximum_clause_words": 8,
        "tidy_minimum_subject_words": 1,
        "tidy_maximum_subject_words": 5,
    },
    "no-bland-critical-template": {"minimum_candidates": 3},
    "no-rubric-echoing": {"minimum_candidates": 3},
    "no-forced-triads": {"minimum_words": 100, "minimum_candidates": 3, "maximum_rate_per_1000": 4.0},
    "no-negation-density": {"minimum_words": 100, "minimum_candidates": 10, "maximum_rate_per_1000": 12},
    "no-section-scaffolding": {"maximum_label_characters": 60, "minimum_repeats": 3},
    "vocabulary-diversity": {
        "minimum_words": 100,
        "window_words": 150,
        "window_step_words": 25,
        "minimum_mattr": 0.71,
        "upper_tier_mattr": 0.74,
    },
    "no-boldface-overuse": {
        "minimum_candidates": 4,
        "maximum_rate_per_1000": 2.0,
    },
    "no-inline-header-lists": {
        "minimum_candidates": 2,
        "maximum_label_characters": 60,
        "minimum_labels_per_line": 2,
    },
    "no-heading-one-liners": {"minimum_candidates": 2},
    # The calibrated P0-A model's own cut, which the shipped flag applies, read from the model file that holds it
    # (DECLARED_FIGURES).
    "no-over-framed-naming": {"threshold_probability": DECLARED_FIGURES[("no-over-framed-naming", "threshold_probability")]()},
    "no-compound-modifier-density": {"minimum_per_sentence": 3},
    "sentence-length-variance": {"minimum_stdev": 9.0, "minimum_sentences": 6, "minimum_words": 100},
}


# The number each catalogue detector parameter names by its key, by check id: CHECK_THRESHOLDS with each
# declared figure read from where the code holds it. Readers that show a parameter's number read it here.
PARAMETER_VALUES = {
    check: {**(CHECK_THRESHOLDS.get(check) or {}), **{key: figure() for (owner, key), figure in DECLARED_FIGURES.items() if owner == check}}
    for check in dict.fromkeys([*CHECK_THRESHOLDS, *(check for check, _ in DECLARED_FIGURES)])
}


# Genre waivers removed 2026-08-23 by owner decision: no check is suppressed
# by inferred genre. The inference machinery below stays but licenses nothing.
CONTEXT_GATED_CHECKS = {}


# Patterns infer_prose_context and the functions after it read, named so the app's build can read them from here.
_CONTEXT_INGREDIENTS_HEADING = re.compile(
    r"^#{1,6}\s+" + _alt_group(word_lists.get_list(_word_lists, "recipe_ingredients_headings")) + r"\s*$",
    re.M,
)
_CONTEXT_METHOD_HEADING = re.compile(
    r"^#{1,6}\s+(?:" + "|".join(word_lists.get_list(_word_lists, "recipe_method_headings")) + r")\s*$",
    re.M,
)
_CONTEXT_ANY_HEADING = re.compile(r"^#{1,6}\s+", re.M)
_CONTEXT_ACADEMIC_CUE = re.compile(
    r"\b(?:" + "|".join(word_lists.get_alternatives(_word_lists, "academic_context_cues")) + r")\b",
    0,
)
_CONTEXT_FORMAL_REPORT_CUE = re.compile(
    r"\b(?:" + "|".join(word_lists.get_list(_word_lists, "formal_report_context_cues")) + r")\b",
    0,
)
_CONTEXT_DIALOGUE_CUE = re.compile(r"^[A-Z][A-Z ]+:\s", re.M)


@lru_cache(maxsize=8)
def infer_prose_context(text):
    """Infer only high-confidence genre contexts used for false-positive gates."""
    lower = text.casefold()
    contexts = set()
    if _CONTEXT_INGREDIENTS_HEADING.search(lower) and _CONTEXT_METHOD_HEADING.search(lower):
        contexts.add("recipe")
    if ("`" in text or "http" in lower or "api" in lower) and _CONTEXT_ANY_HEADING.search(text):
        contexts.add("technical_documentation")
    if _CONTEXT_ACADEMIC_CUE.search(lower):
        contexts.add("academic")
    if _CONTEXT_FORMAL_REPORT_CUE.search(lower):
        contexts.add("formal_report")
    if _CONTEXT_DIALOGUE_CUE.search(text):
        contexts.add("dialogue_or_fiction")
    return frozenset(contexts)


def apply_context_gate(check_id, result, original_text):
    """Suppress narrow, genre-licensed look-alikes after recognition."""
    contexts = infer_prose_context(original_text)
    reasons = sorted(context for context in contexts if check_id in CONTEXT_GATED_CHECKS.get(context, set()))
    if not reasons or result["passed"]:
        return result
    result = dict(result)
    result["passed"] = True
    result["threshold_met"] = False
    result["context_suppressed"] = True
    result["context_reason"] = ", ".join(reasons)
    return result


def result_threshold(check_id):
    """The numbers a result reports: the check's own. A key starting app_ is the app's number for the
    same check and is left out."""
    value = CHECK_THRESHOLDS.get(check_id)
    if not isinstance(value, dict):
        return value
    return {key: number for key, number in value.items() if not key.startswith("app_")}


def project_programmatic_report(check_id, text):
    """Format test results for text that already has the check's masking."""
    if check_id in _SPAN_TEST_DIAGNOSTICS:
        return project_span_test(check_id, text)
    if check_id in _RATE_TEST_LABELS:
        return project_rate_test(check_id, text)
    if check_id in _MEASURE_TEST_DIAGNOSTICS:
        return project_measure_test(check_id, text)
    if check_id in _CONTEXT_MEASURE_DIAGNOSTICS:
        return project_context_measure(check_id, text)
    if check_id in _DETAILED_TEST_READERS:
        return project_detailed_test(check_id, text)
    return project_combined_tests(check_id, text)


def run_programmatic_report(check_id, text):
    """Place and group the registered test results for a report."""
    check_text = check_input(check_id, text)
    # A skipped clinical occurrence must not steal the position of a later
    # promotional occurrence when legacy string matches are located again.
    evidence_text = _mask_clinical_hearing_loss(text) if check_id == "no-promotional-language" else text
    search_text = _mask_clinical_hearing_loss(check_text) if check_id == "no-promotional-language" else check_text
    global _run_records, _run_locations, _run_draft
    outer = (_run_records, _run_locations, _run_draft)
    _run_records, _run_locations, _run_draft = [], None, evidence_text
    try:
        raw = project_programmatic_report(check_id, check_text)
        records, carried = _run_records, _run_locations
    finally:
        _run_records, _run_locations, _run_draft = outer
    if carried is not None and "locations" not in raw:
        raw = {**raw, "locations": _carried_places(raw.get("matches"), search_text, carried)}
    placed = matches_as_written(raw, evidence_text, search_text, _selected_intervals(check_id, records))
    if "test_places" in placed:
        # A test whose findings are no match of the check quotes each as the draft has it, cut by place.
        test_quotes = {test: [_as_given(evidence_text, start, end) for start, end in places]
                       for test, places in placed["test_places"].items()}
        placed = {**{k: v for k, v in placed.items() if k != "test_places"}, "test_quotes": test_quotes}
    tests = _test_findings(check_id, placed, records)
    result = enrich_check_result(placed, evidence_text)
    result.pop("match_tests", None)
    result.pop("test_quotes", None)
    result.pop("listed_matches", None)
    result["tests"] = tests
    if carried is not None:
        result.pop("locations", None)
    result["threshold"] = result_threshold(check_id)
    if check_id in AGGREGATE_CHECKS:
        result["evidence_type"] = "aggregate"
        result["component_signals"] = result.get("components", [])
        result["component_count"] = len(result["component_signals"])
    elif check_id in STATISTICAL_CHECKS:
        result["evidence_type"] = "statistical"
        result["metric_value"] = (
            result.get("metric")
            if result.get("metric") is not None
            else result.get("candidate_count")
        )
        result["sample_size"] = len(_WORD_RE.findall(check_text))
    else:
        result["evidence_type"] = "lexical"
        result["spans"] = result["candidates"]
        result["match_count"] = result["candidate_count"]
    # Genre inference is switched off (PD-363, 2026-11-09): the gate is not
    # applied. infer_prose_context and apply_context_gate stay for when it
    # is turned back on; the context_gate record keeps its shape.
    gated = dict(result)
    gated["context_gate"] = {
        "applied": bool(gated.get("context_suppressed")),
        "raw_evidence": result.get("evidence"),
        "suppression_reason": gated.get("context_reason"),
        "effective_threshold": gated.get("threshold"),
    }
    return gated


def programmatic_report(text):
    """Run the registered programmatic tests in report order."""
    return [annotate_result(run_programmatic_report(check_id, text)) for check_id in TESTS_BY_CHECK]


def annotate_result(result):
    """Attach the check's severity without changing existing pass/fail semantics."""
    return {**result, "severity": registries.severity_of(result["text"])}


DEPTHS = code_labels.AUDIT_DEPTHS


def action_for_depth(result, depth):
    """Return the required action for one failed check at a rewrite depth."""
    severity = result["severity"]
    if depth == "all":
        return "fix"
    if severity in {"hard_fail", "strong_warning"}:
        return "fix"
    return "preserve_with_disclosure_or_user_decision"


# SEVERITY_LABELS and ACTION_LABELS were migrated to human-eyes/vocabulary.yml
# in U9. Access via registries.severity_label().


# confidence_assessment, checks_table, and markdown_checks_table were removed in U8
# of the audit-report redesign. R14 drops the labelled-confidence framing
# entirely; severity counts + signal_stacking aggregate carry the verdict signal.
# checks_table / markdown_checks_table fed the old human_report's prose-shaped
# all_checks rows; the new contract carries structured-only data and the
# renderer assembles its own table via _markdown_table_from_contract.


AUDIT_SCHEMA_VERSION = "3"
GRADER_VERSION = "phase-2-u8"


def _extract_quoted_phrases(result):
    """Best-effort extract quoted phrases from a check result for the
    common evidence envelope. Looks at a `matches` list field first, then the
    draft's own text its tests cut by place (each test's `quotes`), then
    parses literal-list patterns out of the `evidence` string.
    """
    if isinstance(result.get("matches"), list):
        return [str(m) for m in result["matches"]]
    cut = [quote for test in result.get("tests") or [] for quote in test.get("quotes", [])]
    if cut:
        return [str(q) for q in cut]
    evidence_str = result.get("evidence", "")
    if not isinstance(evidence_str, str):
        return []
    m = re.search(r"\[([^\[\]]*)\]", evidence_str)
    if not m:
        return []
    try:
        parsed = ast.literal_eval(f"[{m.group(1)}]")
    except (ValueError, SyntaxError):
        return []
    return [str(p) for p in parsed if not isinstance(p, (list, dict))]


def _signal_stacking_summary(results):
    result = next((result for result in results if result["text"] == SIGNAL_STACKING_META_CHECK), {})
    declared = result.get("threshold", 4)
    if isinstance(declared, dict):
        declared = declared.get("minimum_points", 4)
    return {
        "score": int(result.get("score", 0)),
        "threshold": int(declared),
        "triggered": not result.get("passed", True),
        "components": list(result.get("components", [])),
        "vocabulary_points": int(result.get("vocabulary_signal_stacking", {}).get("points", 0)),
    }


def _programmatic_aggregates(categories, signal_stacking):
    """Count the same test flags as Markdown. Signal stacking has its own verdict."""
    by_severity = {"hard_fail": 0, "strong_warning": 0, "context_warning": 0}
    by_category = {}
    for category in categories:
        for row in category["tests"]:
            if (row["method"] == "auto_detected" and row["status"] == "flagged"
                    and row["check"] != SIGNAL_STACKING_META_CHECK):
                by_severity[row["severity"]] += 1
                name = category["name"]
                by_category[name] = by_category.get(name, 0) + 1
    return {"by_severity": by_severity, "by_category": by_category, "signal_stacking": signal_stacking}


class AuditWorkBundleError(ValueError):
    """Raised when a private audit-work bundle is missing, stale, or malformed."""


def _canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_bytes(value):
    return hashlib.sha256(value).hexdigest()


def _sha256_json(value):
    return _sha256_bytes(_canonical_json(value).encode("utf-8"))


def markdown_segments(text):
    """Return stable Markdown blocks using UTF-8 byte offsets."""
    lines = text.splitlines(keepends=True)
    segments = []
    offsets = []
    cursor = 0
    for line in lines:
        raw = line.encode("utf-8")
        offsets.append((cursor, cursor + len(raw)))
        cursor += len(raw)

    def add_segment(segment_type, start_index, end_index):
        start = offsets[start_index][0]
        end = offsets[end_index][1]
        segments.append({
            "id": f"{segment_type}:{start}:{end}",
            "type": segment_type,
            "start_byte": start,
            "end_byte": end,
        })

    index = 0
    while index < len(lines):
        stripped = lines[index].strip()
        if not stripped:
            index += 1
            continue
        if re.match(r"^ {0,3}#{1,6}(?:\s|$)", lines[index]):
            add_segment("heading", index, index)
            index += 1
            continue
        if (
            index + 1 < len(lines)
            and re.match(r"^ {0,3}(?:=+|-+)\s*$", lines[index + 1])
            and stripped
        ):
            add_segment("heading", index, index + 1)
            index += 2
            continue
        if re.match(r"^\s*(?:[-+*]|\d+[.)])\s+", lines[index]):
            end = index
            while end + 1 < len(lines) and re.match(
                r"^\s*(?:[-+*]|\d+[.)])\s+", lines[end + 1]
            ):
                end += 1
            add_segment("list_block", index, end)
            index = end + 1
            continue
        end = index
        while end + 1 < len(lines):
            next_line = lines[end + 1]
            if not next_line.strip():
                break
            if re.match(r"^ {0,3}#{1,6}(?:\s|$)", next_line):
                break
            if re.match(r"^\s*(?:[-+*]|\d+[.)])\s+", next_line):
                break
            if end + 2 < len(lines) and re.match(
                r"^ {0,3}(?:=+|-+)\s*$", lines[end + 2]
            ):
                break
            end += 1
        add_segment("paragraph", index, end)
        index = end + 1
    return segments


STRUCTURE_SEGMENT_TYPES = code_labels.STRUCTURE_SEGMENT_TYPES


def _utf8_boundaries(text):
    boundaries = {0}
    cursor = 0
    for char in text:
        cursor += len(char.encode("utf-8"))
        boundaries.add(cursor)
    return boundaries


def load_structure_manifest(path, text):
    """Load caller-supplied structure spans and generate trusted segment IDs."""
    manifest_path = Path(path)
    if not manifest_path.exists():
        raise AuditWorkBundleError(f"structure-manifest path does not exist: {path}")
    try:
        data = json.loads(manifest_path.read_text())
    except json.JSONDecodeError as exc:
        raise AuditWorkBundleError(f"invalid JSON in structure manifest {path}: {exc}") from exc
    if not isinstance(data, dict) or set(data) != {"segments"}:
        raise AuditWorkBundleError("structure manifest must contain only a segments array")
    if not isinstance(data["segments"], list):
        raise AuditWorkBundleError("structure manifest segments must be a list")
    boundaries = _utf8_boundaries(text)
    total_bytes = len(text.encode("utf-8"))
    segments = []
    for index, item in enumerate(data["segments"]):
        required = {"type", "start_byte", "end_byte"}
        if not isinstance(item, dict) or set(item) != required:
            raise AuditWorkBundleError(
                f"structure manifest segment {index} must contain exactly {sorted(required)}"
            )
        segment_type = item["type"]
        start = item["start_byte"]
        end = item["end_byte"]
        if not isinstance(segment_type, str) or segment_type not in STRUCTURE_SEGMENT_TYPES:
            raise AuditWorkBundleError(
                f"structure manifest segment {index} has invalid type {segment_type!r}"
            )
        if not isinstance(start, int) or isinstance(start, bool) or not isinstance(end, int) or isinstance(end, bool):
            raise AuditWorkBundleError(f"structure manifest segment {index} offsets must be integers")
        if start < 0 or end <= start or end > total_bytes:
            raise AuditWorkBundleError(
                f"structure manifest segment {index} offsets {start}:{end} are out of range"
            )
        if start not in boundaries or end not in boundaries:
            raise AuditWorkBundleError(
                f"structure manifest segment {index} offset is not on a UTF-8 boundary"
            )
        segments.append({
            "id": f"{segment_type}:{start}:{end}",
            "type": segment_type,
            "start_byte": start,
            "end_byte": end,
        })
    segments.sort(key=lambda item: (item["start_byte"], item["end_byte"], item["type"]))
    for previous, current in zip(segments, segments[1:]):
        if current["start_byte"] < previous["end_byte"]:
            raise AuditWorkBundleError(
                f"structure manifest segments overlap at {current['start_byte']}"
            )
    if len({segment["id"] for segment in segments}) != len(segments):
        raise AuditWorkBundleError("structure manifest contains duplicate segments")
    return segments


# The rewrite comparison's question. It compares a rewrite with its source, so it is not a writing
# test and the catalogue holds no test for it (PD-130): its record is written here, with the
# rewrite flow's other code. catalogue_tree reads it from this file (outside_judgements), as does
# the app's build, so it is written as a plain literal.
REWRITE_STANCE_DRIFT = {
    "id": "rewrite_stance_drift",
    "severity": "strong_warning",
    "prompt": "Compare the supplied source with the current text. Determine whether the current text preserves the source's position and level of commitment, adds a prescription, recommendation, solution, or call to action, intensifies source stance, reverses source stance, or erases or neutralises source stance. If no source was supplied, answer `source comparison unavailable`. Judge meaning, not shared wording.",
    "verdicts": {
        "type": "state",
        "values": [
            "source comparison unavailable",
            "preserves source stance",
            "adds a prescription, recommendation, solution, or call to action",
            "intensifies source stance",
            "reverses source stance",
            "erases or neutralises source stance"
        ]
    },
    "flagged_when": [
        "adds a prescription, recommendation, solution, or call to action",
        "intensifies source stance",
        "reverses source stance",
        "erases or neutralises source stance"
    ]
}


def semantic_questions():
    """The questions put to the agent, as the work bundle carries them: each agent-judged test's
    id, prompt, verdicts and flagged_when from the catalogue, in the catalogue's order, then the
    rewrite comparison."""
    return [
        {"id": record["id"], "prompt": record["prompt"], "verdicts": record["answer_schema"],
         "flagged_when": record["flagged_when"]}
        for record in registries.load_judgement()["records"]
    ]


def _bundle_bindings(text, segments):
    registry = registries.load_judgement()
    return {
        "content_sha256": _sha256_bytes(text.encode("utf-8")),
        "registry_sha256": _sha256_json(registry),
        "structure_sha256": _sha256_json(segments),
    }


def _byte_offset(text, char_offset):
    return len(text[:char_offset].encode("utf-8"))


def _candidate_segment_id(segments, start_byte, end_byte):
    for segment in segments:
        if segment["start_byte"] <= start_byte and end_byte <= segment["end_byte"]:
            return segment["id"]
    return None


# The candidate routes harvest_semantic_candidates runs, in its order: each kind of passage it harvests and the
# agent question whose reading it focuses.
SEMANTIC_CANDIDATE_ROUTES = (
    ("counted_slogan", "formulaic_parallelism"),
    ("cross_sentence_correction", "formulaic_parallelism"),
    ("two_beat_short_run", "formulaic_parallelism"),
    ("possible_vague_reference", "referential_clarity"),
    ("definite_description", "referential_clarity"),
    ("summarising_tricolon", "semantic_redundancy"),
    ("short_form_triad", "semantic_redundancy"),
)


_HARVEST_SLOGAN_NUMBERS = "|".join(word_lists.get_list(_word_lists, "counted_slogan_numbers"))
_HARVEST_SLOGAN_QUANTIFIERS = "|".join(word_lists.get_list(_word_lists, "counted_slogan_quantifiers"))
_HARVEST_SLOGAN_RE = re.compile(
    rf"(?im)^(?:{_HARVEST_SLOGAN_NUMBERS}|\d+)\s+[a-z][\w'-]*(?:\s+[a-z][\w'-]*)?,\s+"
    rf"(?:{_HARVEST_SLOGAN_NUMBERS}|{_HARVEST_SLOGAN_QUANTIFIERS}|\d+)\s+[a-z][\w'-]*(?:\s+[a-z][\w'-]*)?[.!]?$"
)
_HARVEST_CORRECTION_RE = re.compile(
    rf"(?is)\b[^.!?\n]{{1,70}}\b(?:{'|'.join(word_lists.get_list(_word_lists, 'correction_negations'))})\b[^.!?\n]{{1,70}}[.!?]\s+"
    rf"[^.!?\n]{{1,35}}\b(?:{'|'.join(word_lists.get_list(_word_lists, 'correction_verbs'))})\b[^.!?\n]{{0,70}}[.!?]"
)
_HARVEST_TWO_BEAT_RE = re.compile(
    r"(?m)(?:^|(?<=[.!?])\s+)[A-Z][^.!?\n]{0,38}[.!?]\s+"
    r"[A-Z][^.!?\n]{0,38}[.!?]"
)
_HARVEST_VAGUE_REF_RE = re.compile(
    rf"\b(?:{'|'.join(word_lists.get_list(_word_lists, 'vague_reference_pronouns'))})\b",
    re.IGNORECASE,
)
_HARVEST_DEFINITE_DESC_RE = re.compile(r"\bthe\s+[A-Za-z][\w'-]*", re.IGNORECASE)
_HARVEST_RECAP_RE = re.compile(
    r"(?im)^[^\n.!?]{0,35}\bwhere\b[^\n.!?]{0,70},\s*\bwhy\b[^\n.!?]{0,70},\s*"
    r"(?:and\s+)?\bhow\b[^\n.!?]{0,90}[.!?]?$"
)
_HARVEST_TRIAD_RE = re.compile(
    r"(?im)^[^\n]{0,80}\b[^,\n]{1,30},\s+[^,\n]{1,30},\s+(?:"
    + "|".join(word_lists.get_list(_word_lists, "triad_coordinators"))
    + r")\s+[^,\n.!?]{1,35}[.!?]?$"
)


def harvest_semantic_candidates(text, segments):
    """Collect non-failing spans that focus, but never replace, semantic reading."""
    candidates = []
    seen = set()
    owners = dict(SEMANTIC_CANDIDATE_ROUTES)

    def record_candidate(match, kind):
        owner = owners[kind]
        start_byte = _byte_offset(text, match.start())
        end_byte = _byte_offset(text, match.end())
        value = match.group(0)
        key = (start_byte, end_byte, owner, kind)
        if key in seen:
            return
        seen.add(key)
        candidates.append({
            "kind": kind,
            "text": value,
            "start_byte": start_byte,
            "end_byte": end_byte,
            "line": text.count("\n", 0, match.start()) + 1,
            "segment_id": _candidate_segment_id(segments, start_byte, end_byte),
            "semantic_owner": owner,
        })

    for match in _HARVEST_SLOGAN_RE.finditer(text):
        record_candidate(match, "counted_slogan")
    for match in _HARVEST_CORRECTION_RE.finditer(text):
        record_candidate(match, "cross_sentence_correction")
    for match in _HARVEST_TWO_BEAT_RE.finditer(text):
        if all(len(part.split()) <= 6 for part in re.split(r"[.!?]", match.group(0)) if part.strip()):
            record_candidate(match, "two_beat_short_run")
    for match in _HARVEST_VAGUE_REF_RE.finditer(text):
        record_candidate(match, "possible_vague_reference")
    for match in _HARVEST_DEFINITE_DESC_RE.finditer(text):
        record_candidate(match, "definite_description")
    for match in _HARVEST_RECAP_RE.finditer(text):
        record_candidate(match, "summarising_tricolon")
    for match in _HARVEST_TRIAD_RE.finditer(text):
        record_candidate(match, "short_form_triad")

    return candidates


def build_audit_work_bundle(text, results, segments=None):
    """Create the private artifact passed from deterministic to semantic review."""
    segments = list(segments) if segments is not None else markdown_segments(text)
    # Mae, 2026-10-25 ("Report output"): no output says that anything is missing, not run
    # or unavailable, so the bundle and the report carry no "limitations" field.
    return {
        "schema_version": AUDIT_SCHEMA_VERSION,
        "bindings": _bundle_bindings(text, segments),
        "segments": segments,
        "categories": _audit_categories(results),
        "semantic_candidates": harvest_semantic_candidates(text, segments),
        "semantic_questions": semantic_questions(),
        "semantic_answers": [],
    }


def _semantic_status(record, answer):
    schema_type = record["answer_schema"]["type"]
    if schema_type in code_labels.SCHEMA_TYPES:
        return code_labels.SEMANTIC_STATUS_FLAGGED if answer in record["flagged_when"] else code_labels.SEMANTIC_STATUS_CLEAR
    if schema_type == code_labels.SCHEMA_TYPE_LIST:
        return code_labels.SEMANTIC_STATUS_FLAGGED if answer else code_labels.SEMANTIC_STATUS_CLEAR
    if schema_type == code_labels.SCHEMA_TYPE_COMPOSITE:
        return code_labels.SEMANTIC_STATUS_FLAGGED if answer.get("watchlist_findings") else code_labels.SEMANTIC_STATUS_CLEAR
    raise AuditWorkBundleError(f"semantic id {record['id']!r}: unsupported answer schema")


def _validate_list_answer(item_id, answer, field_names, text):
    if not isinstance(answer, list):
        raise AuditWorkBundleError(f"semantic id {item_id!r}: answer must be a list")
    for index, item in enumerate(answer):
        if not isinstance(item, dict) or set(item) != set(field_names):
            raise AuditWorkBundleError(
                f"semantic id {item_id!r}: list item {index} must contain {field_names}"
            )
        phrase = item[field_names[0]]
        if not isinstance(phrase, str) or phrase not in the_input(text):
            raise AuditWorkBundleError(
                f"semantic id {item_id!r}: evidence phrase {phrase!r} is not in the input"
            )


def _validate_semantic_answer(record, item, text):
    item_id = record["id"]
    allowed = code_labels.SEMANTIC_ANSWER_FIELDS
    if set(item) != allowed:
        raise AuditWorkBundleError(
            f"semantic id {item_id!r}: fields must be exactly {sorted(allowed)}"
        )
    if not isinstance(item["status"], str) or item["status"] not in code_labels.SEMANTIC_STATUSES:
        raise AuditWorkBundleError(
            f"semantic id {item_id!r}: invalid status {item['status']!r}"
        )
    if not isinstance(item["evidence"], list):
        raise AuditWorkBundleError(f"semantic id {item_id!r}: evidence must be a list")
    for phrase in item["evidence"]:
        if not isinstance(phrase, str) or phrase not in the_input(text):
            raise AuditWorkBundleError(
                f"semantic id {item_id!r}: evidence phrase {phrase!r} is not in the input"
            )

    schema = record["answer_schema"]
    schema_type = schema["type"]
    answer = item["answer"]
    if schema_type in code_labels.SCHEMA_TYPES:
        if answer not in schema["values"]:
            raise AuditWorkBundleError(
                f"semantic id {item_id!r}: invalid answer {answer!r}"
            )
    elif schema_type == code_labels.SCHEMA_TYPE_LIST:
        _validate_list_answer(item_id, answer, schema["items"], text)
    elif schema_type == code_labels.SCHEMA_TYPE_COMPOSITE:
        fields = schema["fields"]
        if not isinstance(answer, dict) or set(answer) != set(fields):
            raise AuditWorkBundleError(
                f"semantic id {item_id!r}: composite answer must contain {sorted(fields)}"
            )
        genre = answer["genre_detected"]
        if genre not in fields["genre_detected"]["values"]:
            raise AuditWorkBundleError(
                f"semantic id {item_id!r}: invalid genre {genre!r}"
            )
        _validate_list_answer(
            item_id,
            answer["watchlist_findings"],
            fields["watchlist_findings"]["items"],
            text,
        )
    expected = _semantic_status(record, answer)
    if item["status"] != expected:
        raise AuditWorkBundleError(
            f"semantic id {item_id!r}: status {item['status']!r} contradicts answer; expected {expected!r}"
        )


def validate_audit_work_bundle(text, bundle, results=None):
    """Validate exact semantic coverage and reject stale work."""
    if not isinstance(bundle, dict) or bundle.get("schema_version") != AUDIT_SCHEMA_VERSION:
        raise AuditWorkBundleError(f"audit-work bundle schema_version must be {AUDIT_SCHEMA_VERSION!r}")
    required = code_labels.BUNDLE_REQUIRED_FIELDS
    if set(bundle) != required:
        raise AuditWorkBundleError(
            f"audit-work bundle fields must be exactly {sorted(required)}"
        )
    if not isinstance(bundle["segments"], list):
        raise AuditWorkBundleError("segments must be a list")
    boundaries = _utf8_boundaries(text)
    segment_ids = []
    for index, segment in enumerate(bundle["segments"]):
        required_segment = code_labels.SEGMENT_REQUIRED_FIELDS
        if not isinstance(segment, dict) or set(segment) != required_segment:
            raise AuditWorkBundleError(
                f"segment {index} must contain exactly {sorted(required_segment)}"
            )
        start = segment["start_byte"]
        end = segment["end_byte"]
        segment_type = segment["type"]
        expected_id = f"{segment_type}:{start}:{end}"
        if not isinstance(segment_type, str) or segment_type not in STRUCTURE_SEGMENT_TYPES:
            raise AuditWorkBundleError(f"segment {index} has invalid type {segment_type!r}")
        if (type(start) is not int or type(end) is not int
                or start not in boundaries or end not in boundaries or end <= start):
            raise AuditWorkBundleError(f"segment {index} has invalid UTF-8 offsets {start}:{end}")
        if segment["id"] != expected_id:
            raise AuditWorkBundleError(
                f"segment {index} id {segment['id']!r} should be {expected_id!r}"
            )
        segment_ids.append(segment["id"])
    if len(set(segment_ids)) != len(segment_ids):
        raise AuditWorkBundleError("segments contain duplicate ids")
    expected_bindings = _bundle_bindings(text, bundle["segments"])
    if not isinstance(bundle["bindings"], dict) or set(bundle["bindings"]) != set(expected_bindings):
        raise AuditWorkBundleError("bundle bindings must contain the content, registry and structure hashes")
    for key, expected in expected_bindings.items():
        if bundle["bindings"].get(key) != expected:
            label = key.replace("_sha256", "").replace("_", " ")
            raise AuditWorkBundleError(f"{label} binding does not match the reviewed input")

    current = results if results is not None else programmatic_report(text)
    if bundle["categories"] != _audit_categories(current):
        raise AuditWorkBundleError("auto-detected tests do not match the reviewed input")
    if bundle["semantic_candidates"] != harvest_semantic_candidates(text, bundle["segments"]):
        raise AuditWorkBundleError("semantic_candidates do not match the reviewed input")

    if bundle["semantic_questions"] != semantic_questions():
        raise AuditWorkBundleError("semantic_questions do not match the current questions")
    records = registries.load_judgement()["records"]
    expected_ids = [record["id"] for record in records]
    answers = bundle["semantic_answers"]
    if not isinstance(answers, list):
        raise AuditWorkBundleError("semantic_answers must be a list")
    if any(not isinstance(item, dict) or not isinstance(item.get("id"), str) for item in answers):
        raise AuditWorkBundleError("each semantic answer must have a string id")
    supplied_ids = [item["id"] for item in answers]
    duplicates = sorted({item_id for item_id in supplied_ids if supplied_ids.count(item_id) > 1})
    if duplicates:
        raise AuditWorkBundleError(f"duplicate semantic id(s): {duplicates}")
    unknown = sorted(set(supplied_ids) - set(expected_ids), key=str)
    if unknown:
        raise AuditWorkBundleError(f"unknown semantic id(s): {unknown}")
    missing = sorted(set(expected_ids) - set(supplied_ids))
    if missing:
        raise AuditWorkBundleError(f"missing semantic id(s): {missing}")
    by_id = {item["id"]: item for item in answers}
    cleaned = []
    for record in records:
        item = by_id[record["id"]]
        _validate_semantic_answer(record, item, text)
        cleaned.append({
            **item,
            "severity": record["severity"],
        })
    validated = dict(bundle)
    validated["semantic_answers"] = cleaned
    return validated


@lru_cache(maxsize=1)
def _audit_catalogue():
    """Test identity and order from the catalogue for both Audit outputs."""
    catalogue = registries.load_catalogue_tree(resolve_word_swaps=False)
    return tuple(
        (category["id"], category["name"], tuple(
            (test["id"], pattern["id"], tuple(detector["id"] for detector in test["detectors"]),
             "prompt" in test)
            for pattern in category["patterns"] for test in pattern["tests"]
        ))
        for category in catalogue["categories"]
    )


def _audit_categories(results, answers=()):
    """Report each available result once, at its test's place in the catalogue."""
    rows = {}
    for result in results:
        metric = result.get("metric")
        evidence = {"metric": metric if isinstance(metric, str) and metric else None}
        for entry in _test_entries(result, _extract_quoted_phrases(result)):
            rows[entry["id"]] = {
                **entry, "check": result["text"], "method": "auto_detected",
                "severity": result.get("severity", "context_warning"), "evidence": evidence,
            }
    by_judgement = {item["id"]: item for item in answers}
    categories = []
    for category_id, name, catalogue_tests in _audit_catalogue():
        tests = []
        for test_id, pattern, detectors, judged in catalogue_tests:
            row = rows.get(test_id)
            if judged:
                check = registries.test_for(test_id)["check"]
                answer = by_judgement.get(check)
                if answer is not None:
                    row = {
                        "id": test_id, "check": check, "judgement_id": answer["id"],
                        "method": "agent_assessed", "status": answer["status"],
                        "severity": answer["severity"], "answer": answer["answer"],
                        "quoted_phrases": answer["evidence"],
                    }
            if row is not None:
                tests.append({**row, "pattern": pattern, "detectors": list(detectors)})
        if tests:
            categories.append({"id": category_id, "name": name, "tests": tests})
    return categories


def audit_test_rows(report, method=None):
    """Iterate the tests of either Audit output in catalogue order."""
    for category in report["categories"]:
        for row in category["tests"]:
            if method is None or row["method"] == method:
                yield row


def audit_semantic_answers(report):
    """Read the agent's answers from a v3 report, including the rewrite comparison."""
    try:
        answers = [
            {"id": row["judgement_id"], "status": row["status"], "answer": row["answer"],
             "evidence": row["quoted_phrases"], "severity": row["severity"]}
            for row in audit_test_rows(report, "agent_assessed")
        ]
        rewrite = report["rewrite_comparison"]
        if rewrite is not None:
            if not isinstance(rewrite, dict) or rewrite.get("id") != REWRITE_STANCE_DRIFT["id"]:
                raise ValueError("invalid rewrite comparison")
            answers.append(rewrite)
    except (KeyError, TypeError) as exc:
        raise ValueError("invalid Audit test or answer") from exc
    return answers


def audit_report(results, validated_bundle=None, coverage_mode="full"):
    """Build the public Audit report."""
    if coverage_mode not in {"full", "surface_only"}:
        raise ValueError("coverage_mode must be 'full' or 'surface_only'")
    if coverage_mode == code_labels.COVERAGE_MODE_FULL and validated_bundle is None:
        raise AuditWorkBundleError("complete Audit requires a validated audit-work bundle")
    semantic = [] if validated_bundle is None else validated_bundle["semantic_answers"]
    semantic_flagged = sum(item["status"] == "flagged" for item in semantic)
    rewrite = next((item for item in semantic if item["id"] == REWRITE_STANCE_DRIFT["id"]), None)
    categories = _audit_categories(results, semantic)
    programmatic = _programmatic_aggregates(categories, _signal_stacking_summary(results))
    return {
        "schema_version": AUDIT_SCHEMA_VERSION,
        "coverage_mode": coverage_mode,
        "audit_status": "complete" if coverage_mode == code_labels.COVERAGE_MODE_FULL else "incomplete",
        "categories": categories,
        "rewrite_comparison": rewrite,
        "aggregates": {
            "programmatic": programmatic,
            "semantic": {
                "total": len(semantic),
                "flagged": semantic_flagged,
                "clear": len(semantic) - semantic_flagged,
            },
            "combined": {"flagged": sum(programmatic["by_category"].values()) + semantic_flagged},
        },
        "metadata": {
            "schema_version": AUDIT_SCHEMA_VERSION,
            "grader_version": GRADER_VERSION,
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "run_id": str(uuid.uuid4()),
        },
    }


def _test_entries(result, quoted):
    """The check's tests as the report lists them (PD-386), in the catalogue's order: each test's id, whether it
    flagged, and the quoted phrases a flagged test found (all the check's, for a check that quotes its evidence);
    a clear test quotes nothing."""
    entries = []
    activation = result.get("activation")
    for test in result["tests"]:
        flagged = test["fired"] and not result["passed"]
        phrases = ([] if not flagged else list(test["quotes"]) if "quotes" in test
                   else list(quoted) if test["matches"] is None else [quoted[index] for index in test["matches"]])
        status = "flagged" if flagged else "clear"
        entry = {"id": test["id"], "status": status, "quoted_phrases": phrases}
        if activation is not None:
            entry.update(status="not_checked", activation=activation)
        entries.append(entry)
    return entries


def table_cell(value):
    """Escape a value for a Markdown table cell."""
    return str(value).replace("\n", " ").replace("|", "\\|")


# The `overall-signal-stacking` meta-check is suppressed at the per-test level: the verdict line already
# carries its signal.
SIGNAL_STACKING_META_CHECK = "overall-signal-stacking"


def format_two_layer(results, depth="balanced", heading=None, mode="default", agent_judgement_items=None):
    """Render the audit contract as user-facing Markdown.

    The default audit shape (R5):
      - heading + counts/severity/signal-stacking (R1–R3)
      - flagged items from both blocks inline (R6/R7 — auto-detected first,
        then agent-assessed; clear items don't appear in the default body)
      - next-step prompt (R8) offering the full coverage report, suggestions,
        rewrite, or save-to-file

    The full-report shape (R11–R14, mode='full_report'): same default content
    PLUS two per-block sections inserted before the next-step prompt:
      - **Auto-detected** — N flagged of M tests
        Brief note + one coverage table of tests per catalogue category, in
        the catalogue's order (R12, R13)
      - **Agent-assessed** — N flagged of M tests
        Brief note + one flat coverage table, a row per agent-judged test (R14)

    Both modes carry the same summary block, the same flagged items in the
    audit body, and the same trailing next-step prompt — full-report mode
    only adds the two per-block sections.

    The `overall-signal-stacking` meta-check is suppressed from the audit
    body; its signal lives in the third summary line. All user-facing
    strings flow through human-eyes/scripts/vocabulary.json.
    """
    if mode not in {"default", "full_report"}:
        raise ValueError(f"mode must be 'default' or 'full_report', got {mode!r}")

    depth_key = depth.lower() if isinstance(depth, str) else "balanced"
    if heading is None:
        heading = registries.string_for("templates.audit_summary_heading")
    signal_stacking = _signal_stacking_summary(results)
    judgement = agent_judgement_items or []
    visible = _visible_tests(_audit_categories(results))

    checked = [row for row in visible if row["status"] != "not_checked"]
    summary_block = _format_summary_block(heading, signal_stacking, checked, judgement)
    auto_block = _format_auto_detected_block(checked, depth_key, mode)
    agent_block = _format_agent_assessed_block(judgement, mode)
    next_step = _format_next_step(mode)

    parts = [summary_block, auto_block, agent_block]
    skipped = _format_not_checked(visible)
    if skipped:
        parts.append(skipped)
    return "\n\n".join([*parts, next_step])


def _visible_tests(categories):
    """Read the tests shown in the Auto-detected block, in catalogue order."""
    tests = []
    for row in audit_test_rows({"categories": categories}, "auto_detected"):
        if row["check"] == SIGNAL_STACKING_META_CHECK:
            continue
        record = registries.test_for(row["id"])
        tests.append({"id": row["id"], "name": record["name"], "category": record["category"],
                      "what_to_do": record["what_to_do"], "status": row["status"],
                      "severity": row["severity"], "quoted_phrases": row["quoted_phrases"],
                      "metric": row["evidence"]["metric"], "activation": row.get("activation")})
    return tests


def _format_not_checked(visible):
    rows = []
    for test in visible:
        if test["status"] == "not_checked":
            activation = test["activation"]
            detail = registries.string_for(
                "not_checked_reasons." + activation["requirement"], **activation,
            )
            rows.append(registries.string_for("templates.not_checked_row", name=test["name"], detail=detail))
    if rows:
        return registries.string_for("templates.not_checked_heading") + "\n\n" + "\n".join(rows)
    return ""


def _visible_severity_counts(checks):
    counts = {"hard_fail": 0, "strong_warning": 0, "context_warning": 0}
    for check in checks:
        severity = check.get("severity", "context_warning")
        if severity in counts:
            counts[severity] += 1
    return counts


SEVERITY_DESCENDING = {"hard_fail": 0, "strong_warning": 1, "context_warning": 2}


def _format_summary_block(heading, signal_stacking, visible, judgement):
    """Render the audit summary block (heading + 3 summary lines).

    R5 opener:
      1. Heading (default '**Audit summary**')
      2. Counts line: `Auto-detected: X of Y flagged · Agent-assessed: A of B flagged`
      3. Severity line: `Severity: N hard fail · M strong warning · P context warning`
         (severity counts aggregate auto-detected + agent-assessed flagged items)
      4. Signal stacking line: clear (...) or triggered: N of M threshold (...)

    Flagged items are rendered separately by _format_auto_detected_block
    and _format_agent_assessed_block so each block can carry its own mini-
    header and (in full-report mode) brief note + coverage tables.
    """
    flagged_visible = [c for c in visible if c["status"] == "flagged"]
    judgement_flagged = [j for j in judgement if j.get("status") == code_labels.SEMANTIC_STATUS_FLAGGED]
    auto_sev = _visible_severity_counts(flagged_visible)
    agent_sev = _visible_severity_counts(judgement_flagged)
    by_sev = {k: auto_sev[k] + agent_sev[k] for k in auto_sev}

    counts_line = registries.string_for(
        "templates.counts_line",
        auto_flagged=len(flagged_visible), auto_total=len(visible),
        agent_flagged=len(judgement_flagged), agent_total=len(judgement),
    )
    severity_line = registries.string_for(
        "templates.severity_line",
        hard_fail=by_sev["hard_fail"],
        strong_warning=by_sev["strong_warning"],
        context_warning=by_sev["context_warning"],
    )
    severity_prefix = registries.string_for("inline_labels.severity_prefix")
    stacking_line = _signal_stacking_line(signal_stacking)

    return "\n".join([
        heading,
        counts_line,
        f"{severity_prefix} {severity_line}",
        stacking_line,
    ])


def _sort_by_severity_descending(checks):
    """Sort flagged items by severity descending (x > ! > ?), preserving
    incoming order for ties."""
    return sorted(
        enumerate(checks),
        key=lambda pair: (SEVERITY_DESCENDING.get(pair[1].get("severity"), 99), pair[0]),
    )


def _format_auto_detected_block(visible, depth_key, mode):
    """Render the **Auto-detected** section: mini-header + flagged items.

    In default mode: mini-header + severity-descending flagged items.
    In full-report mode: same, plus brief note + per-category coverage tables.
    Mini-header always renders even when there are no flagged items (R9 —
    no all-clear collapse). When the block has no flags, render an
    explicit all-clear sentence so the section reads intentional.
    """
    minihead = registries.string_for("templates.auto_detected_minihead")
    flagged = [c for c in visible if c["status"] == "flagged"]
    sorted_flagged = [c for _, c in _sort_by_severity_descending(flagged)]

    parts = [minihead]
    if sorted_flagged:
        item_lines = "\n".join(_layer_1_pattern_block(c, depth_key, mode) for c in sorted_flagged)
        parts.append(item_lines)
    else:
        parts.append(registries.string_for(
            "templates.auto_detected_all_clear", total=len(visible),
        ))
    if mode == "full_report":
        parts.append(registries.string_for("templates.brief_note_auto_detected"))
        parts.append(_format_layer_2(visible, depth_key))
    return "\n\n".join(parts)


def _format_agent_assessed_block(judgement, mode):
    """Render the **Agent-assessed** section: mini-header + flagged items.

    In default mode: mini-header + severity-descending flagged items.
    In full-report mode: same, plus brief note + a coverage table per catalogue category, a row per test.
    Mini-header always renders even when there are no flagged items.
    Empty-judgement (no `--judgement-file` supplied) renders a different
    sentence than all-clear (judgement supplied, every item clear) — the
    user should know whether the agent reading ran or was skipped.
    """
    minihead = registries.string_for("templates.agent_assessed_minihead")
    judgement_flagged = [j for j in judgement if j.get("status") == code_labels.SEMANTIC_STATUS_FLAGGED]
    sorted_flagged = [j for _, j in _sort_by_severity_descending(judgement_flagged)]

    parts = [minihead]
    if sorted_flagged:
        item_lines = []
        for item in sorted_flagged:
            item_lines.extend(_render_judgement_item(item))
        parts.append("\n".join(item_lines))
    elif not judgement:
        parts.append(registries.string_for("templates.agent_assessed_not_supplied"))
    else:
        parts.append(registries.string_for(
            "templates.agent_assessed_all_clear", total=len(judgement),
        ))
    if mode == "full_report":
        parts.append(registries.string_for("templates.brief_note_agent_assessed"))
        parts.append(_format_agent_assessed_coverage(judgement))
    return "\n\n".join(parts)


def _format_agent_assessed_coverage(judgement):
    """R14 / R15, PD-386 and PD-387: the agent-assessed tests' coverage tables, one per catalogue category in the
    catalogue's order, a row per test as the auto-detected tables have: `Test | Severity | Result | Detail`, the
    Detail of a flagged row its `what_to_do`, of a clear row empty. The rewrite comparison is no catalogue test
    (PD-130) and has no `what_to_do`: it follows the categories under its own label, a flagged row pointing back to
    its line above.

    Falls back to a single `agent reading not provided` row when the contract carries no agent-judgement items so
    the table never renders empty in full-report mode.
    """
    header = registries.string_for("templates.category_subtable_header")
    separator = registries.string_for("templates.category_subtable_separator")
    if not judgement:
        empty_row = (
            f"| {table_cell('-')} "
            f"| {table_cell('-')} "
            f"| {table_cell('-')} "
            f"| {table_cell('agent reading not provided')} |"
        )
        return "\n".join([header, separator, empty_row])
    order = registries.test_order()
    tests, outside = [], []
    for item in judgement:
        entry = {"status": item.get("status", "clear"), "severity": item.get("severity", "context_warning")}
        if item.get("id") in order:
            record = registries.test_for(item["id"])
            tests.append({**entry, "id": item["id"], "name": record["name"], "category": record["category"],
                          "what_to_do": record["what_to_do"]})
        else:
            label = _judgement_label(item.get("id", ""))
            outside.append({**entry, "name": label, "category": label, "what_to_do": "(see above)"})
    tests.sort(key=lambda test: order[test["id"]])
    sections = [_format_layer_2(tests, None)] if tests else []
    sections += [_layer_2_section(entry["category"], [entry], None) for entry in outside]
    return "\n\n".join(sections)


def _format_next_step(mode="default"):
    """Trailing next-step prompt under a `**Next steps**` heading.

    Default mode offers the full coverage report among the next steps.
    Full-report mode drops that option (the writer just read it) and
    keeps the remaining three: suggestions, full rewrite, save to file.
    The heading is recognised by TOP_LEVEL_SECTION_HEADER_RE as a
    top-level boundary so audit-shape checks can scope past it.
    """
    if mode == "full_report":
        prompt = registries.string_for("templates.next_step_prompt_full_report_mode")
    else:
        prompt = registries.string_for("templates.next_step_prompt_with_full_report")
    heading = registries.string_for("templates.next_steps_heading")
    return f"{heading}\n\n{prompt}"


def _signal_stacking_line(signal_stacking):
    """R3 stand-alone signal-stacking line.

    Clear: static reassurance line (no params).
    Triggered: `Signal stacking: triggered — {score} of {threshold} threshold ({components})`.
    """
    if signal_stacking.get("triggered"):
        components = signal_stacking.get("components") or []
        return registries.string_for(
            "templates.signal_stacking_triggered",
            score=signal_stacking.get("score", 0),
            threshold=signal_stacking.get("threshold", 0),
            components=", ".join(components) if components else "none",
        )
    return registries.string_for("templates.signal_stacking_clear")


def _layer_1_pattern_block(test, depth_key, mode="default"):
    """One flagged test's line (auto-detected, no Action), named by the test's `name`.

    Render priority:
      1. quoted phrase(s): `<glyph> <name>: "<phrase>"` (caps at 3 in
         default mode with `(+N more)`; full-report mode renders all)
      2. metric string: `<glyph> <name>: <metric>` for checks whose
         signal is a draft-wide measurement (e.g. type-token ratio)
         rather than a quotable span
      3. bare opener: `<glyph> <name>` for structural patterns with
         neither a quotable instance nor a stand-alone metric
    """
    del depth_key
    glyph = registries.string_for(f"severity_glyphs.{test['severity']}")
    name = test["name"]
    quoted = _format_quoted_phrases(test, mode)
    if quoted:
        return registries.string_for(
            "templates.flagged_pattern_block_no_action",
            glyph=glyph, name=name, quoted=quoted,
        )
    metric = test["metric"]
    if metric:
        return registries.string_for(
            "templates.flagged_pattern_block_no_action",
            glyph=glyph, name=name, quoted=metric,
        )
    return registries.string_for(
        "templates.flagged_pattern_block_no_quote_no_action",
        glyph=glyph, name=name,
    )


LAYER_1_PHRASE_CAP = 3


def _format_quoted_phrases(test, mode="default"):
    """Quote the phrases a flagged test found, for its line.

    Default mode caps at LAYER_1_PHRASE_CAP findings and appends `(+N more)` overflow
    so the inline block stays compact for noisy checks. Full-report mode
    renders every phrase the contract carries — there's no overflow because
    the reader explicitly asked for the full coverage report.
    """
    phrases = [p for p in test["quoted_phrases"] if p]
    if not phrases:
        return ""
    if mode == "full_report":
        return ", ".join(f'"{p}"' for p in phrases)
    # A finding's quotes count as one item (QUOTES_PER_FINDING): a heading stays with its sentence.
    per_finding = QUOTES_PER_FINDING.get(test["id"], 1)
    visible = phrases[:LAYER_1_PHRASE_CAP * per_finding]
    quoted = ", ".join(f'"{p}"' for p in visible)
    overflow = (len(phrases) - len(visible)) // per_finding
    if overflow > 0:
        return f"{quoted} (+{overflow} more)"
    return quoted


def _format_layer_2(visible, depth_key):
    """Group the visible tests by catalogue category and render sub-tables.

    Categories with every test clear collapse to a one-liner (R3); otherwise
    a Test/Severity/Result/Detail sub-table is rendered. Categories and the
    tests in each follow the catalogue's order.
    """
    grouped = {category: [] for category in registries.category_names()}
    for test in visible:
        grouped[test["category"]].append(test)
    return "\n\n".join(_layer_2_section(category, tests, depth_key)
                        for category, tests in grouped.items() if tests)


def _layer_2_section(category, tests, depth_key):
    total = len(tests)
    flagged = [t for t in tests if t["status"] == "flagged"]
    if not flagged:
        return registries.string_for(
            "templates.category_collapse",
            category=category, clear=total, total=total,
        )
    heading = registries.string_for(
        "templates.category_subtable_heading",
        category=category, flagged=len(flagged), total=total,
    )
    header = registries.string_for("templates.category_subtable_header")
    separator = registries.string_for("templates.category_subtable_separator")
    rows = [_layer_2_row(test, depth_key) for test in tests]
    return "\n".join([heading, "", header, separator, *rows])


def _layer_2_row(test, depth_key):
    """4-column coverage row (R15, R18): Test | Severity | Result | Detail.

    The test's `name`, its severity as severity_label() renders it, and for a
    flagged row its `what_to_do` (PD-386); a clear row's Detail is empty.
    """
    del depth_key  # action depth is no longer surfaced in coverage tables (R18)
    severity = registries.severity_label(test["severity"])
    if test["status"] == "flagged":
        result = registries.status_label("flagged")
        detail = test["what_to_do"]
    else:
        result = registries.status_label("clear")
        detail = ""
    return (
        f"| {table_cell(test['name'])} "
        f"| {table_cell(severity)} "
        f"| {table_cell(result)} "
        f"| {table_cell(detail)} |"
    )


def _judgement_label(item_id):
    """An agent-judged test's `name` from the catalogue. The rewrite comparison is no catalogue test (PD-130):
    its label is its id in words."""
    if item_id == REWRITE_STANCE_DRIFT["id"]:
        return item_id.replace("_", " ").capitalize()
    return registries.test_for(item_id)["name"]


def _agent_glyph(item):
    """Severity glyph for an agent-judgement item — defaults to context_warning if missing."""
    return registries.string_for(
        f"severity_glyphs.{item.get('severity', 'context_warning')}"
    )


def _advice_for_phrase(line, phrase):
    """The agent test's `advice` line for one quoted finding: its `{text}` is the quoted phrase; a line with no
    `{text}` follows the phrase."""
    if "{text}" in line:
        return line.replace("{text}", phrase)
    return f'"{phrase}": {line}'


def _render_finding_bullets(entries, why_field, line, fields):
    """Render a list of finding entries as sub-bullets (R7).

    Each entry is `  - <advice>: <why>`, or `  - <advice>` when the why-field
    is empty: the test's `advice` line for the quoted phrase (the entry's
    first field), in front of the agent's reason (PD-395). Used by both
    list-flagged and composite-flagged code paths.
    """
    lines = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        advice = _advice_for_phrase(line, entry.get(fields[0], ""))
        why = entry.get(why_field, "") if why_field else ""
        if why:
            lines.append(registries.string_for(
                "templates.agent_judgement_finding_with_why",
                advice=advice, why=why,
            ))
        else:
            lines.append(registries.string_for(
                "templates.agent_judgement_finding_phrase_only",
                advice=advice,
            ))
    return lines


def _render_judgement_item(item):
    """Render one agent-judgement item — returns a list of lines.

    U5 (R7): flagged items use the glyph + bold-name shape from
    `severity_glyphs.<severity>` on the item. State items render inline
    (`<glyph> **<label>** — <value>`); list and composite items render a
    glyph + bold header followed by sub-bullets per finding. Clear items
    keep the U2 dash-prefixed shape (they aren't surfaced in the default
    audit body — U6 handles per-block sections, this unit only converges
    the flagged shape).
    """
    item_id = item.get("id", "")
    label = _judgement_label(item_id)
    status_value = item.get("status", "clear")
    status_label = registries.status_label(status_value)
    answer = item.get("answer")
    is_flagged = status_value == code_labels.SEMANTIC_STATUS_FLAGGED

    try:
        record = registries.judgement_for(item_id)
    except KeyError:
        return [registries.string_for(
            "templates.agent_judgement_item_status_only",
            label=label, status=status_label,
        )]

    schema_type = record.get("answer_schema", {}).get("type")

    if schema_type in code_labels.SCHEMA_TYPES:
        if is_flagged:
            # A catalogue test's `advice` line stands in front of the agent's answer (PD-395); the rewrite
            # comparison is no catalogue test and has none.
            advice = registries.agent_advice_for(item_id)
            if advice is None:
                return [registries.string_for(
                    "templates.agent_assessed_flagged_state",
                    glyph=_agent_glyph(item), name=label, value=str(answer),
                )]
            return [registries.string_for(
                "templates.agent_assessed_flagged_state_with_advice",
                glyph=_agent_glyph(item), name=label, advice=advice, value=str(answer),
            )]
        # Clear: keep the U2 single-line shape; both clear and flagged carry the same enum.
        return [registries.string_for(
            "templates.agent_judgement_item_with_value",
            label=label, status=status_label, value=str(answer),
        )]

    if schema_type == code_labels.SCHEMA_TYPE_LIST:
        if is_flagged and answer:
            return _render_judgement_list_item(item, record, label)
        return [registries.string_for(
            "templates.agent_judgement_item_status_only",
            label=label, status=status_label,
        )]

    if schema_type == code_labels.SCHEMA_TYPE_COMPOSITE:
        return _render_judgement_composite_item(item, record, label, status_label, is_flagged)

    return [registries.string_for(
        "templates.agent_judgement_item_status_only",
        label=label, status=status_label,
    )]


def _render_judgement_list_item(item, record, label):
    """List-shape flagged item: glyph + bold header, sub-bullets per finding (R7)."""
    answer = item.get("answer") or []
    fields = record.get("answer_schema", {}).get("items", []) or []
    why_field = next((f for f in fields if f.startswith("why_")), None)
    header = registries.string_for(
        "templates.agent_assessed_flagged_block",
        glyph=_agent_glyph(item), name=label,
    )
    return [header, *_render_finding_bullets(answer, why_field, registries.agent_advice_for(record["id"]), fields)]


def _render_judgement_composite_item(item, record, label, status_label, is_flagged):
    """Composite-shape item (genre slot): inline genre clause + watchlist sub-bullets.

    Flagged (R7): `<glyph> **<label>** — Genre detected: <genre>` header
    followed by sub-bullets for each `watchlist_findings` entry. Clear:
    keep the U2 dash-prefixed shape with status word — `with_findings` /
    `pending` template depending on whether the genre's watchlist is
    populated.
    """
    answer = item.get("answer") if isinstance(item.get("answer"), dict) else {}
    genre = answer.get("genre_detected", "default")
    findings = answer.get("watchlist_findings") or []

    if is_flagged:
        header = registries.string_for(
            "templates.agent_assessed_flagged_composite_genre",
            glyph=_agent_glyph(item), name=label, genre=genre,
        )
        return [header, *_render_finding_bullets(findings, "why_flagged", registries.agent_advice_for(record["id"]), record["answer_schema"]["fields"]["watchlist_findings"]["items"])]

    if findings:
        header = registries.string_for(
            "templates.agent_judgement_genre_with_findings",
            label=label, status=status_label, genre=genre,
        )
        return [header, *_render_finding_bullets(findings, "why_flagged", registries.agent_advice_for(record["id"]), record["answer_schema"]["fields"]["watchlist_findings"]["items"])]

    return [registries.string_for(
        "templates.agent_judgement_genre_with_findings",
        label=label, status=status_label, genre=genre,
    )]


def depth_results(results):
    """Summarise readiness by rewrite depth.

    Balanced does not silently approve preserved warnings; it indicates what
    still needs disclosure or user decision. All requires a clean pass.
    """
    failures = [r for r in results if not r["passed"]]
    by_severity = {}
    for result in failures:
        by_severity.setdefault(result["severity"], []).append(result["text"])

    hard_failures = by_severity.get("hard_fail", [])
    strong_warnings = by_severity.get("strong_warning", [])
    context_warnings = by_severity.get("context_warning", [])
    check_status = "fail" if failures else "pass"

    if hard_failures or strong_warnings:
        balanced_summary = registries.string_for("depth_summary.balanced_strong_or_hard")
    elif context_warnings:
        balanced_summary = registries.string_for("depth_summary.balanced_context_only")
    else:
        balanced_summary = registries.string_for("depth_summary.balanced_clean")

    all_summary = registries.string_for(
        "depth_summary.all_clean" if not failures else "depth_summary.all_failures"
    )

    return {
        "balanced": {
            "status": check_status,
            "check_status": check_status,
            "required_fixes": hard_failures + strong_warnings,
            "preservable_with_disclosure": context_warnings,
            "user_decision_needed": context_warnings,
            "must_fix": hard_failures + strong_warnings,
            "needs_user_decision": context_warnings,
            "summary": balanced_summary,
        },
        "all": {
            "status": check_status,
            "check_status": check_status,
            "required_fixes": [r["text"] for r in failures],
            "preservable_with_disclosure": [],
            "user_decision_needed": [],
            "must_fix": [r["text"] for r in failures],
            "needs_user_decision": [],
            "summary": all_summary,
        },
    }


def read_input(filepath):
    """The file two ways: `(text, given)`, the text the checks read (each CRLF or lone CR as one LF, every offset
    counting in it) and the file as given, whose stretches every quote is (PD-154, _as_given)."""
    with open(filepath, encoding="utf-8", newline="") as handle:
        given = handle.read()
    return _LINE_END_RE.sub("\n", given), given


@contextlib.contextmanager
def input_as_given(text, given):
    """While it lasts, quotes are cut, and agents' evidence compared, against `given`, the input as given."""
    global _input_as_given
    outer, _input_as_given = _input_as_given, _input_map(text, given)
    try:
        yield
    finally:
        _input_as_given = outer


def the_input(text):
    """The input as given, when `text` is the reading of the input being graded (input_as_given); else `text`."""
    return _input_as_given[1] if _input_as_given is not None and _input_as_given[0] == text else text


def grade_file(filepath, assertion_names=None):
    """Grade a file against specified assertions (or all if none specified).

    The checks read the file with each CRLF or lone CR as one LF, and every offset counts in that reading; every quote
    is cut from the file as given, its line endings kept (PD-154, _as_given)."""
    return grade_input(*read_input(filepath), assertion_names)


def grade_input(text, given, assertion_names=None):
    """Grade an input already read (read_input): the checks read `text`, quotes are cut from `given`."""
    with input_as_given(text, given):
        results = []
        checks_to_run = assertion_names or TESTS_BY_CHECK
        for name in checks_to_run:
            if name in TESTS_BY_CHECK:
                results.append(annotate_result(run_programmatic_report(name, text)))
        return results


# ---------------------------------------------------------------------------
# Audit-shape assertions
# ---------------------------------------------------------------------------
# These checks evaluate the *agent's output* against the user's *input*, not
# the prose itself. They live in their own registry because they take two
# arguments (output_text, input_text) and produce contract-shape results, not
# AI-writing-pattern results. They are not annotated with severity metadata.

# Phase 3 (U11/U13) — the audit's programmatic block opens with a plain
# "Audit" line followed by a "Severity:" verdict line. The lookahead pins
# the match to that pair so a stray "Audit" word in a longer malformed
# response cannot trigger a false positive.
_section_names = word_lists.get_map(_word_lists, "audit_section_headings")

AUDIT_HEADER_RE = re.compile(
    rf"^\*\*{_section_names['audit_summary']}\*\*[ \t]*$" + code_labels.AUDIT_HEADER_LOOKAHEAD,
    re.MULTILINE,
)
REWRITE_HEADER_RE = re.compile(rf"^\*\*{_section_names['rewrite']}\*\*\s*$", re.MULTILINE)
DRAFT_HEADER_RE = re.compile(rf"^\*\*{_section_names['draft']}\*\*\s*$", re.MULTILINE)
SUGGESTIONS_HEADER_RE = re.compile(rf"^\*\*{_section_names['suggestions']}[,]?[^*]*\*\*\s*$", re.MULTILINE)
SECTION_HEADER_RE = re.compile(r"^\*\*[^*]+\*\*\s*$", re.MULTILINE)
# Top-level section boundaries — used for sections whose bodies legitimately
# contain nested bold-only headers (e.g. Suggestions has `**Pattern Name**`
# per flag, which would otherwise be mistaken for a section terminator by
# SECTION_HEADER_RE). The audit body opens with `**Audit summary**` and
# extends past its mini-headers (`**Auto-detected**`, `**Agent-assessed**`)
# until `**Next steps**`. The mini-headers sit *inside* the audit body and
# are not top-level boundaries.
TOP_LEVEL_SECTION_HEADER_RE = re.compile(
    r"^\*\*(?:" + "|".join(_section_names.values()) + r")[^*]*\*\*\s*$",
    re.MULTILINE,
)
QUOTED_PHRASE_RE = re.compile(r'["“]([^"”]+)["”]')

# Phase 3 (U11/U13) — the canonical all-clear single-line response emitted
# by format_two_layer when every programmatic check is clear, every
# agent-judgement item is clear, and aggregate signal stacking has not
# triggered. Replaces the Phase-1 "Audit clean: no AI tells detected,
# agent reading clean" form (which was the placeholder shape U4-U10
# inherited and is now retired).
#
# The regex anchors to the start of a line (re.MULTILINE) so the canonical
# phrase cannot be embedded inside a longer malformed response. A leading
# blockquote marker `> ` is allowed for cases where the line is rendered
# as a blockquote. The audit-shape checks below enforce mutual exclusivity:
# a response containing both this line AND a block header (Audit/Severity
# pair, **Agent-judgement reading**) is ambiguous and fails — agents must
# choose one shape, not both.
ALL_CLEAR_LINE_RE = code_labels.ALL_CLEAR_LINE_RE

# Phase 3 (U11/U13) — the Layer 1 per-flagged-pattern block format.
# U5 (R6) retired the trailing `— Action: <verb>` clause. Current shape:
# Flagged-item line: `<glyph> <name>: "<phrase>"` (or `<glyph> <name>` for
# structural patterns with no quotable instance). Glyphs are x (hard_fail),
# ! (strong_warning), ? (context_warning). The colon-and-quoted-phrase tail
# is optional. Pattern names are unbold (post-rework).
# A flag line opens with its glyph and the test's `name`, which starts with a letter or a quotation mark
# ('Refers to' opening sentence, 'That' and 'who' clauses).
FLAG_LINE_OPENER = r"^[x!?]\s+['‘]?[A-Za-z]"
LAYER_1_BLOCK_RE = re.compile(
    FLAG_LINE_OPENER + r"[^\n]*$",
    re.MULTILINE,
)


def _section_text(output_text, header_re, terminator_re=SECTION_HEADER_RE):
    """Return the text of a section starting at header_re, ending at the next terminator-matching line.

    The audit section terminates at any bold-only line (its own body is single-line
    flag blocks, then U11 section tables open with bold headers). The suggestions and
    agent-judgement sections legitimately contain nested bold blocks per flag, so they
    must terminate only on top-level section boundaries — pass TOP_LEVEL_SECTION_HEADER_RE.
    """
    match = header_re.search(output_text)
    if not match:
        return None
    start = match.end()
    next_match = terminator_re.search(output_text, start)
    end = next_match.start() if next_match else len(output_text)
    return output_text[start:end]


def _audit_section(output_text):
    """Audit body extends from `**Audit summary**` to `**Next steps**`.

    Mini-headers `**Auto-detected**` and `**Agent-assessed**` sit inside the
    audit body and are not boundaries. Use TOP_LEVEL_SECTION_HEADER_RE as
    the terminator so it stops at Next steps / Suggestions / Rewrite / Draft
    instead of the first nested bold header.
    """
    return _section_text(output_text, AUDIT_HEADER_RE, TOP_LEVEL_SECTION_HEADER_RE)


def _suggestions_section(output_text):
    return _section_text(output_text, SUGGESTIONS_HEADER_RE, TOP_LEVEL_SECTION_HEADER_RE)


def _flag_blocks(audit_text):
    """Return Layer 1 per-flagged-test blocks in the new audit shape.

    Each block is a single line of the form
    `<glyph> **<test name>** — ["<phrase>" — ]Action: <action>`. Returns the
    raw line strings so callers can re-parse for quoted phrases or Action
    presence.
    """
    if not audit_text:
        return []
    return LAYER_1_BLOCK_RE.findall(audit_text)


def _audit_body_flagged_count(output_text):
    """Count flagged items in the audit body (both blocks inline).

    Flagged items from both auto-detected and agent-assessed blocks render
    in the audit body, all with the same `<glyph> <name>` opener (post-
    rework: test names render unbold). The combined count feeds the
    suggestion-flag parity check — one suggestion per flag regardless of
    source.
    """
    audit = _audit_section(output_text)
    if not audit:
        return 0
    return len(re.findall(FLAG_LINE_OPENER, audit, re.MULTILINE))


def _suggestion_blocks(suggestions_text):
    """Return paragraphs in the suggestions section that contain a 'Try' marker."""
    if not suggestions_text:
        return []
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", suggestions_text) if p.strip()]
    return [p for p in paragraphs if code_labels.TRY_LINE_RE.search(p)]


def check_audit_shape_block_precedes_rewrite_block(output_text, input_text=None):
    """Verify the audit appears before any rewrite or suggestions block."""
    name = "audit-shape-block-precedes-rewrite-block"
    audit = AUDIT_HEADER_RE.search(output_text)
    rewrite = REWRITE_HEADER_RE.search(output_text) or DRAFT_HEADER_RE.search(output_text)
    suggestions = SUGGESTIONS_HEADER_RE.search(output_text)
    if rewrite and suggestions:
        follow = rewrite if rewrite.start() < suggestions.start() else suggestions
    else:
        follow = rewrite or suggestions
    if not audit:
        return {"text": name, "passed": False, "evidence": "No audit header found in output"}
    if not follow:
        return {"text": name, "passed": False, "evidence": "No rewrite, draft, or suggestions header found in output"}
    if audit.start() < follow.start():
        return {"text": name, "passed": True, "evidence": f"audit at offset {audit.start()}; follow-up at offset {follow.start()}"}
    return {"text": name, "passed": False, "evidence": f"follow-up appears before audit (audit={audit.start()}, follow={follow.start()})"}


def _collapse_whitespace_inside_quotes(text):
    """Collapse runs of whitespace (including newlines) inside `"..."` spans.
    Layer-1 flag blocks are conceptually single-line, but verbatim quotes from
    multi-line input spans (e.g. a triad split across lines) can carry embedded
    newlines that break line-anchored regex matching. Whitespace inside quotes
    has no semantic meaning for the audit-shape checks — collapse so the regex
    sees a single-line block."""
    return re.sub(r'"([^"]+)"', lambda m: '"' + re.sub(r'\s+', ' ', m.group(1)).strip() + '"', text, flags=re.DOTALL)


def _normalise_for_substring_match(s):
    """Lowercase + collapse whitespace runs to a single space. Used by
    check_every_flag_block_contains_input_substring so quoted phrases match
    the input modulo case (codex lowercases when echoing the script's
    deterministic Layer 1) and modulo whitespace (a verbatim quote can wrap
    where the input wraps)."""
    return re.sub(r'\s+', ' ', s.lower()).strip()


def check_every_flag_block_contains_input_substring(output_text, input_text=None):
    """Each Layer 1 flag block carrying a quoted phrase must quote a substring
    of the input. Structural patterns render with no quoted phrase and
    are excluded — they have no quotable instance to anchor.

    Comparison is case-insensitive and whitespace-collapsed; verbatim quotes
    from the deterministic renderer can wrap on a different boundary than
    the input file, and codex sometimes lowercases when echoing."""
    name = "every-flag-block-contains-input-substring"
    if input_text is None:
        return {"text": name, "passed": False, "evidence": "input_text required for this check"}
    audit = _audit_section(output_text)
    if not audit:
        return {"text": name, "passed": True, "evidence": "no audit section (vacuously true)"}
    blocks = _flag_blocks(_collapse_whitespace_inside_quotes(audit))
    if not blocks:
        return {"text": name, "passed": True, "evidence": "no flag blocks (vacuously true)"}
    norm_input = _normalise_for_substring_match(input_text)
    misses = []
    for block in blocks:
        phrases = QUOTED_PHRASE_RE.findall(block)
        if not phrases:
            continue  # structural patterns carry no quoted phrase
        if not any(_normalise_for_substring_match(phrase) in norm_input for phrase in phrases):
            misses.append(block[:80])
    if misses:
        return {"text": name, "passed": False, "evidence": f"{len(misses)} block(s) lack input-matching quotes: {misses[:3]}"}
    return {"text": name, "passed": True, "evidence": f"all {len(blocks)} flag block(s) anchor to input"}


def check_final_non_empty_line_ends_with_question(output_text, input_text=None):
    """The output's last non-empty line must end with '?'."""
    name = "final-non-empty-line-ends-with-question"
    lines = [line for line in output_text.rstrip().split("\n") if line.strip()]
    if not lines:
        return {"text": name, "passed": False, "evidence": "output is empty"}
    last = lines[-1].rstrip()
    if last.endswith("?"):
        return {"text": name, "passed": True, "evidence": f"final line: {last[:80]}"}
    return {"text": name, "passed": False, "evidence": f"final line does not end with '?': {last[:80]}"}


def check_no_large_prose_block_not_in_input(output_text, input_text=None):
    """Audit-only outputs must not contain a rewrite or draft block."""
    name = "no-large-prose-block-not-in-input"
    rewrite = REWRITE_HEADER_RE.search(output_text)
    draft = DRAFT_HEADER_RE.search(output_text)
    if rewrite:
        return {"text": name, "passed": False, "evidence": f"found **Rewrite** header at offset {rewrite.start()}"}
    if draft:
        return {"text": name, "passed": False, "evidence": f"found **Draft** header at offset {draft.start()}"}
    return {"text": name, "passed": True, "evidence": "no rewrite or draft block present"}


def check_suggestion_block_count_equals_flag_count(output_text, input_text=None):
    """Number of suggestion blocks must equal total flagged items in the
    audit body (auto-detected + agent-assessed combined). U6 inlined
    agent-flagged items into the audit body (R5), so a single audit-body
    count covers both — there's no longer a separate parallel block to
    count."""
    name = "suggestion-block-count-equals-flag-count"
    flag_count = _audit_body_flagged_count(output_text)
    suggestion_count = len(_suggestion_blocks(_suggestions_section(output_text)))
    if flag_count == suggestion_count:
        return {"text": name, "passed": True,
                "evidence": f"{flag_count} audit-body flag(s) and {suggestion_count} suggestion(s) match"}
    return {"text": name, "passed": False,
            "evidence": f"{flag_count} audit-body flag(s) vs {suggestion_count} suggestion(s)"}


def check_every_suggestion_block_has_replacement(output_text, input_text=None):
    """Each suggestion block must contain a 'Try' replacement."""
    name = "every-suggestion-block-has-replacement"
    suggestions = _suggestions_section(output_text)
    if suggestions is None:
        return {"text": name, "passed": True, "evidence": "no suggestions section (vacuously true)"}
    blocks = _suggestion_blocks(suggestions)
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", suggestions) if p.strip()]
    flag_like = [p for p in paragraphs if code_labels.FLAG_LIKE_BLOCK_RE.search(p)]
    if not flag_like:
        return {"text": name, "passed": False, "evidence": "suggestions section has no flag-shaped blocks"}
    missing = [p.split("\n", 1)[0] for p in flag_like if not code_labels.TRY_LINE_RE.search(p)]
    if missing:
        return {"text": name, "passed": False, "evidence": f"{len(missing)} suggestion block(s) missing 'Try': {missing[:3]}"}
    return {"text": name, "passed": True, "evidence": f"all {len(blocks)} suggestion block(s) include 'Try'"}


def check_audit_shape_has_programmatic_block(output_text, input_text=None):
    """An Audit response must open with the `Audit` / `Auto-detected:` (or
    `Severity:`, pre-U4) header pair. U6 retired the parallel
    `**Agent-judgement reading**` block — agent-assessed flagged items now
    render inline in the audit body — so this check no longer accepts an
    agent-judgement-only shape. R9 retired the all-clear collapse, so the
    single-line all-clear phrase is a legacy shape and not a valid
    alternative either; a response containing it fails as ambiguous."""
    name = "audit-shape-has-programmatic-block"
    has_block = bool(AUDIT_HEADER_RE.search(output_text))
    has_all_clear = bool(ALL_CLEAR_LINE_RE.search(output_text))
    if has_all_clear and has_block:
        return {"text": name, "passed": False,
                "evidence": "ambiguous shape: response contains both an Audit header and the legacy all-clear single-line phrase"}
    if has_block:
        return {"text": name, "passed": True, "evidence": "Audit header present"}
    if has_all_clear:
        return {"text": name, "passed": False,
                "evidence": "legacy all-clear single-line shape; R9 retired the collapse — expected full Audit header even on zero-flag drafts"}
    return {"text": name, "passed": False, "evidence": "no Audit header found"}


# U3 (audit-output redesign) — measurement lock for the new audit shape.
# These regexes match lines specific to the post-U4 renderer output. They
# are intentionally strict on end-of-line so they fail on the old shape
# (e.g. severity line carrying an inline `· signal stacking: ...` suffix)
# even when the audit body is otherwise present. The locked-red baseline
# flips green organically as U4–U7 each ship their renderer slice.
NEW_COUNTS_LINE_RE = code_labels.NEW_COUNTS_LINE_RE
NEW_SEVERITY_LINE_RE = code_labels.NEW_SEVERITY_LINE_RE
NEW_SIGNAL_STACKING_LINE_RE = code_labels.NEW_SIGNAL_STACKING_LINE_RE
# Glyph + plain-name opener (post-rework: pattern names render unbold). Shared
# by auto-detected and agent-assessed flagged items.
NEW_FLAGGED_ITEM_OPENER_RE = re.compile(FLAG_LINE_OPENER, re.MULTILINE)
# The pre-U5 agent-judgement item shape. Allowed in its own `**Agent-judgement reading**`
# section; forbidden inside the audit section once U5 merges agent items into the audit body.
OLD_AGENT_JUDGEMENT_FLAGGED_LINE_RE = code_labels.OLD_AGENT_JUDGEMENT_FLAGGED_LINE_RE
# New 4-column coverage table header (R15) and the pre-U4 3-column shape for diffing.
NEW_COVERAGE_HEADER_RE = code_labels.NEW_COVERAGE_HEADER_RE
OLD_COVERAGE_HEADER_RE = code_labels.OLD_COVERAGE_HEADER_RE


def check_audit_shape_counts_line(output_text, input_text=None):
    """R1: audit body must include `Auto-detected: X of Y flagged · Agent-assessed: A of B flagged`."""
    name = "audit-shape-counts-line"
    audit = _audit_section(output_text)
    if not audit:
        return {"text": name, "passed": True, "evidence": "no audit section (vacuously true)"}
    if NEW_COUNTS_LINE_RE.search(audit):
        return {"text": name, "passed": True, "evidence": "R1 counts line present"}
    return {"text": name, "passed": False,
            "evidence": "missing R1 counts line ('Auto-detected: X of Y flagged · Agent-assessed: A of B flagged')"}


def check_audit_shape_severity_line(output_text, input_text=None):
    """R2: severity line is `Severity: N hard fail · M strong warning · P context warning` —
    space-separated lowercase, no inline signal-stacking suffix (signal stacking is its own R3 line)."""
    name = "audit-shape-severity-line"
    audit = _audit_section(output_text)
    if not audit:
        return {"text": name, "passed": True, "evidence": "no audit section (vacuously true)"}
    if NEW_SEVERITY_LINE_RE.search(audit):
        return {"text": name, "passed": True, "evidence": "R2 severity line present"}
    return {"text": name, "passed": False,
            "evidence": "missing R2 severity line ('Severity: N hard fail · M strong warning · P context warning'); "
                        "or line still carries the pre-U4 inline signal-stacking suffix"}


def check_audit_shape_signal_stacking_line(output_text, input_text=None):
    """R3: a stand-alone `Signal stacking: clear (...)` or `Signal stacking: triggered — N of M threshold (...)` line."""
    name = "audit-shape-signal-stacking-line"
    audit = _audit_section(output_text)
    if not audit:
        return {"text": name, "passed": True, "evidence": "no audit section (vacuously true)"}
    if NEW_SIGNAL_STACKING_LINE_RE.search(audit):
        return {"text": name, "passed": True, "evidence": "R3 signal-stacking line present"}
    return {"text": name, "passed": False,
            "evidence": "missing R3 signal-stacking line ('Signal stacking: clear (...)' or 'Signal stacking: triggered — N of M threshold (...)')"}


def check_audit_shape_flagged_items_glyph_shape(output_text, input_text=None):
    """R6, R7: flagged items in the audit body use a glyph + bold-name opener.
    The pre-U5 `- Label — Flagged: ...` agent-judgement shape must not leak
    into the audit section once U5 merges agent items into the audit body."""
    name = "audit-shape-flagged-items-glyph-shape"
    audit = _audit_section(output_text)
    if audit is None:
        return {"text": name, "passed": True, "evidence": "no audit section (vacuously true)"}
    if OLD_AGENT_JUDGEMENT_FLAGGED_LINE_RE.search(audit):
        return {"text": name, "passed": False,
                "evidence": "audit section contains pre-U5 '- Label — Flagged:' shape; expected glyph + bold-name openers"}
    if not NEW_FLAGGED_ITEM_OPENER_RE.search(audit):
        return {"text": name, "passed": True, "evidence": "no flagged items in audit (vacuously true)"}
    return {"text": name, "passed": True,
            "evidence": "all flagged items use glyph + bold-name opener"}


def check_audit_shape_severity_in_coverage_table(output_text, input_text=None):
    """R15: coverage tables include a Severity column (`| Test | Severity | Result | Detail |`)."""
    name = "audit-shape-severity-in-coverage-table"
    has_new = bool(NEW_COVERAGE_HEADER_RE.search(output_text))
    has_old = bool(OLD_COVERAGE_HEADER_RE.search(output_text))
    if not has_new and not has_old:
        return {"text": name, "passed": True, "evidence": "no coverage tables (vacuously true)"}
    if has_old:
        return {"text": name, "passed": False,
                "evidence": "found pre-U4 coverage header '| Pattern | Result | Action |'; "
                            "expected '| Test | Severity | Result | Detail |'"}
    return {"text": name, "passed": True, "evidence": "coverage table includes Severity column"}


def check_audit_shape_no_action_column(output_text, input_text=None):
    """R18: coverage tables drop the Action column."""
    name = "audit-shape-no-action-column"
    has_new = bool(NEW_COVERAGE_HEADER_RE.search(output_text))
    has_old = bool(OLD_COVERAGE_HEADER_RE.search(output_text))
    if not has_new and not has_old:
        return {"text": name, "passed": True, "evidence": "no coverage tables (vacuously true)"}
    if has_old:
        return {"text": name, "passed": False,
                "evidence": "coverage tables still include the Action column"}
    return {"text": name, "passed": True, "evidence": "coverage tables drop the Action column"}


AUDIT_SHAPE_CHECKS = {
    "audit-shape-block-precedes-rewrite-block": check_audit_shape_block_precedes_rewrite_block,
    "every-flag-block-contains-input-substring": check_every_flag_block_contains_input_substring,
    "final-non-empty-line-ends-with-question": check_final_non_empty_line_ends_with_question,
    "no-large-prose-block-not-in-input": check_no_large_prose_block_not_in_input,
    "suggestion-block-count-equals-flag-count": check_suggestion_block_count_equals_flag_count,
    "every-suggestion-block-has-replacement": check_every_suggestion_block_has_replacement,
    "audit-shape-has-programmatic-block": check_audit_shape_has_programmatic_block,
    "audit-shape-counts-line": check_audit_shape_counts_line,
    "audit-shape-severity-line": check_audit_shape_severity_line,
    "audit-shape-signal-stacking-line": check_audit_shape_signal_stacking_line,
    "audit-shape-flagged-items-glyph-shape": check_audit_shape_flagged_items_glyph_shape,
    "audit-shape-severity-in-coverage-table": check_audit_shape_severity_in_coverage_table,
    "audit-shape-no-action-column": check_audit_shape_no_action_column,
}


def check_audit_shape(check_name, output_text, input_text=None):
    """Run a single audit-shape check by name."""
    fn = AUDIT_SHAPE_CHECKS.get(check_name)
    if fn is None:
        raise KeyError(f"Unknown audit-shape check: {check_name!r}; known: {sorted(AUDIT_SHAPE_CHECKS)}")
    return fn(output_text, input_text)


# ---------------------------------------------------------------------------
# Re-grading helper
# ---------------------------------------------------------------------------

def regrade(text, depth="balanced"):
    """Re-grade prose at a chosen depth.

    Returns a dict with depth-aware fail counts so an eval grader can verify
    that a rewrite or draft cleared what the chosen depth requires.

    Keys:
        depth: the depth queried.
        results: every annotated check result (passed and failed).
        fails: count of failures the chosen depth requires fixing.
        failed_checks: names of those failures.
        all_failures: count of all failures regardless of depth.
        all_failed_checks: names of all failed checks.
    """
    if depth not in DEPTHS:
        raise ValueError(f"depth must be one of {DEPTHS}, got {depth!r}")
    results = programmatic_report(text)
    failures = [r for r in results if not r["passed"]]
    must_fix = [r for r in failures if action_for_depth(r, depth) == code_labels.ACTION_FIX]
    return {
        "depth": depth,
        "results": results,
        "fails": len(must_fix),
        "failed_checks": [r["text"] for r in must_fix],
        "all_failures": len(failures),
        "all_failed_checks": [r["text"] for r in failures],
    }


USAGE = (
    "Usage:\n"
    "  grade.py preflight <file> --work-bundle <path> [--structure-manifest <path>]\n"
    "  grade.py audit <file> --work-bundle <path> [--format json|markdown] "
    "[--depth balanced|all] [--full-report]\n"
    "  grade.py audit <file> --surface-only [--format json|markdown] "
    "[--depth balanced|all]\n"
    "  --skip-quotations on either command leaves quoted text unchecked"
)


def _pop_option(args, name, default=None):
    if name not in args:
        return default
    index = args.index(name)
    if index + 1 >= len(args):
        raise ValueError(f"{name} requires a value")
    value = args[index + 1]
    del args[index:index + 2]
    return value


def _format_surface_only(results, depth):
    visible = _visible_tests(_audit_categories(results))
    checked = [row for row in visible if row["status"] != "not_checked"]
    summary = _format_summary_block(
        registries.string_for("templates.surface_scan_heading"),
        _signal_stacking_summary(results),
        checked,
        [],
    )
    findings = _format_auto_detected_block(checked, depth, "default")
    limitation = registries.string_for("templates.surface_scan_limitation")
    skipped = _format_not_checked(visible)
    return "\n\n".join(part for part in (summary, findings, skipped, limitation) if part)


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print(USAGE, file=sys.stderr)
        return 2
    if "--judgement-file" in args or args[0] not in code_labels.CLI_COMMANDS:
        print(
            "Legacy grader invocation is no longer accepted. Run `grade.py preflight "
            "<file> --work-bundle <path>`, complete semantic_answers, then run "
            "`grade.py audit <file> --work-bundle <path>`. For deterministic development "
            "output, run `grade.py audit <file> --surface-only`.",
            file=sys.stderr,
        )
        return 2

    command = args.pop(0)
    try:
        work_path = _pop_option(args, "--work-bundle")
        structure_path = _pop_option(args, "--structure-manifest")
        output_format = _pop_option(args, "--format", "json")
        depth = _pop_option(args, "--depth", "all").lower()
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    surface_only = "--surface-only" in args
    if surface_only:
        args.remove("--surface-only")
    if "--skip-quotations" in args:
        args.remove("--skip-quotations")
        global CHECK_QUOTATIONS
        CHECK_QUOTATIONS = False
    mode = "full_report" if "--full-report" in args else "default"
    if "--full-report" in args:
        args.remove("--full-report")
    if output_format not in code_labels.OUTPUT_FORMATS or depth not in DEPTHS:
        print(USAGE, file=sys.stderr)
        return 2
    if len(args) != 1:
        print(USAGE, file=sys.stderr)
        return 2

    filepath = args[0]
    source_path = Path(filepath)
    if not source_path.exists():
        print(f"input path does not exist: {filepath}", file=sys.stderr)
        return 1
    # One reading of the input for the whole command: preflight, the bundle's validation, grading and the report all
    # use this one value, and cut and compare quotes against the file as given (PD-154).
    text, given = read_input(source_path)
    with input_as_given(text, given):
        results = grade_input(text, given)

        if command == code_labels.CLI_COMMAND_PREFLIGHT:
            if surface_only or not work_path:
                print("preflight requires --work-bundle and does not accept --surface-only", file=sys.stderr)
                return 2
            inferred_segments = markdown_segments(text)
            if structure_path:
                external_segments = load_structure_manifest(structure_path, text)
                segments = external_segments + inferred_segments
            else:
                segments = inferred_segments
            bundle = build_audit_work_bundle(text, results, segments=segments)
            Path(work_path).write_text(json.dumps(bundle, indent=2) + "\n")
            return 0

        if structure_path:
            print("--structure-manifest is accepted by preflight only", file=sys.stderr)
            return 2
        if surface_only and work_path:
            print("audit accepts either --surface-only or --work-bundle, not both", file=sys.stderr)
            return 2
        if not surface_only and not work_path:
            print("complete Audit requires --work-bundle; use --surface-only explicitly for a surface scan", file=sys.stderr)
            return 1

        try:
            if surface_only:
                bundle = None
                report = audit_report(results, None, coverage_mode="surface_only")
            else:
                try:
                    raw_bundle = json.loads(Path(work_path).read_text())
                except FileNotFoundError:
                    raise AuditWorkBundleError(f"work-bundle path does not exist: {work_path}")
                except json.JSONDecodeError as exc:
                    raise AuditWorkBundleError(f"invalid JSON in work bundle {work_path}: {exc}") from exc
                bundle = validate_audit_work_bundle(text, raw_bundle, results)
                report = audit_report(results, bundle, coverage_mode="full")
        except AuditWorkBundleError as exc:
            print(f"audit-work bundle: {exc}", file=sys.stderr)
            return 1

        if output_format == code_labels.OUTPUT_FORMAT_JSON:
            print(json.dumps(report, indent=2))
        elif surface_only:
            print(_format_surface_only(results, depth))
        else:
            print(format_two_layer(
                results,
                depth=depth,
                mode=mode,
                agent_judgement_items=bundle["semantic_answers"],
            ))
        return 0


if __name__ == "__main__":
    sys.exit(main())
