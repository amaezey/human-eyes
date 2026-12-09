"""Declared internal label tables, parser tags, and wire-format regexes for skill scripts."""

import re

# --- Catalogue & registry schemas -----------------------------------------
JUDGEMENT_FIELDS = ("prompt", "verdicts", "flagged_when")
REQUIRED_JUDGEMENT_FIELDS = {"id", "test_id", "severity", "prompt", "answer_schema", "flagged_when"}
VALID_JUDGEMENT_SCHEMA_TYPES = {"trichotomy", "state", "list", "composite"}
SCHEMA_TYPES = ("state", "trichotomy")
SCHEMA_TYPE_LIST = "list"
SCHEMA_TYPE_COMPOSITE = "composite"
VALID_EDITOR_CATEGORIES = ("word or phrase", "structure", "whole text", "manual")
STALE_REMOVAL_FIELDS = ("allowGenericRemoval", "removeUnit")
SUPPLIED_CATALOGUE_KEYS = {"catalogue", "judgement"}
BLOCK_FIELDS = ("conditions", "definitions", "trigger_phrases")
SCHEMA_ANNOTATIONS = {"$schema", "$id", "$defs", "$comment", "title", "description", "default", "examples"}
SCHEMA_CHECKED_KEYWORDS = {
    "$ref", "allOf", "anyOf", "oneOf", "not", "if", "then", "else", "type", "const", "enum",
    "minLength", "maxLength", "pattern", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
    "minItems", "maxItems", "uniqueItems", "items", "required", "properties", "additionalProperties",
    "minProperties", "maxProperties", "propertyNames",
}
SCHEMA_TYPE_INT = "integer"
SCHEMA_TYPE_NUM = "number"
SCHEMA_TYPE_BOOL = "boolean"
RETURNS_OF_KIND = {
    "hit": "spans",
    "count": "per-unit numbers",
    "rate": "per-unit numbers",
    "run": "per-unit numbers",
    "length": "per-unit numbers",
    "score": "per-unit numbers",
    "points": "points",
    "answer": "answer",
}
VERDICT_FLAGGED_BY_TYPE = {"list": "non_empty", "composite": "non_empty_findings"}

# --- HTML & Markdown segmenters -------------------------------------------
HTML_BLOCK_TAGS = (
    "address|article|aside|base|basefont|blockquote|body|caption|center|col|colgroup|dd|details|dialog|dir|div|dl|dt|"
    "fieldset|figcaption|figure|footer|form|frame|frameset|h1|h2|h3|h4|h5|h6|head|header|hr|html|iframe|legend|li|link|"
    "main|menu|menuitem|nav|noframes|ol|optgroup|option|p|param|section|source|summary|table|tbody|td|tfoot|th|thead|"
    "title|tr|track|ul"
)
_HTML_ATTRIBUTE = r"""[ \t\x0b\x0c]+[A-Za-z_:][A-Za-z0-9_.:-]*(?:[ \t\x0b\x0c]*=[ \t\x0b\x0c]*(?:[^ \t\x0b\x0c\r\n"'=<>`\x00]+|'[^']*'|"[^"]*"))?"""
HTML_BLOCKS = (
    (r"<(?:script|pre|style|textarea)(?:[ \t\x0b\x0c>]|$)", r"</(?:script|pre|style|textarea)>", 1, 1),
    (r"<!--", r"-->", 1, 0),
    (r"<\?", r"\?>", 1, 0),
    (r"<![A-Z]", r">", 1, 0),
    (r"<!\[cdata\[", r"\]\]>", 1, 1),
    (r"</?(?:" + HTML_BLOCK_TAGS + r")(?:[ \t\x0b\x0c]|/?>|$)", "", 1, 1),
    (
        r"(?:<[A-Za-z][A-Za-z0-9-]*(?:" + _HTML_ATTRIBUTE + r")*[ \t\x0b\x0c]*/?>|"
        r"</[A-Za-z][A-Za-z0-9-]*[ \t\x0b\x0c]*>)[ \t\x0c]*$",
        "",
        0,
        0,
    ),
)

MD_KIND_BLANK = "blank"
MD_KIND_DEFINITION = "definition"
MD_KIND_FENCE = "fence"
MD_KIND_INDENTED = "indented"
MD_KIND_HTML = "html"
MD_KIND_HEADING = "heading"
MD_KIND_SETEXT = "setext"
MD_KIND_UNDERLINE = "underline"
MD_KIND_THEMATIC = "thematic"
MD_KIND_PARAGRAPH = "paragraph"
MD_KIND_STRONG = "strong"
MD_KIND_DEL = "del"
MD_KIND_CODE = "code"
MD_KIND_BULLET = "bullet"
MD_KIND_ORDERED = "ordered"
MD_HEADING_OR_THEMATIC = (MD_KIND_HEADING, MD_KIND_THEMATIC)
MD_PARAGRAPH_OR_SETEXT = (MD_KIND_PARAGRAPH, MD_KIND_SETEXT)
MD_PARAGRAPH_OR_HEADING = (MD_KIND_PARAGRAPH, MD_KIND_HEADING)
MD_FENCE_OR_HTML_OPENERS = (MD_KIND_FENCE, MD_KIND_INDENTED, MD_KIND_HTML)
MD_BLANK_OR_DEFINITION = (MD_KIND_BLANK, MD_KIND_DEFINITION)
MD_SETEXT_OR_UNDERLINE = (MD_KIND_SETEXT, MD_KIND_UNDERLINE)
MD_LIST_MARKS = (MD_KIND_BULLET, MD_KIND_ORDERED)
PREFIX_SECTION = "section"
PREFIX_LIST = "list"
PREFIX_EVIDENCE_KINDS = (PREFIX_SECTION, PREFIX_LIST)
PREFIX_EXEMPT_KINDS = ("table_cell", "quantity", "literal")
MODEL_SELECT_MAX = "max"
REGEX_TEST_MATCH = "match"
UNICODE_CAT_NONSPACING_MARK = "Mn"
UNICODE_CAT_LOWERCASE_LETTER = "Ll"

# --- Wording feature DSL & naming word lists ------------------------------
WORDING_FEATURES = (
    ("q_comma_tail", "core", "search", "COMMA", 0), ("q_semicolon", "core", "search", "SEMICOLON", 0),
    ("q_dash_tail", "core", "search", "DASH", 0), ("q_paren_aside", "core", "search", "PAREN", 0),
    ("q_tail_prep", "tail", "match", "TAIL_PREP", 1), ("q_tail_partic", "tail", "match", "TAIL_PARTIC", 0),
    ("q_tail_negation", "tail", "match", "NEG", 1), ("c_fraction", "core", "search", "FRACTION", 1),
    ("c_ordinal", "core", "search", "ORDINAL_WORD", 1), ("c_identifier", "raw", "search", "IDENT", 0),
    ("c_count_head", "core", "match", "COUNT_HEAD", 1), ("c_rank_word", "core", "search", "RANK_WORD", 1),
    ("c_status_word", "core", "search", "STATUS_WORD", 1), ("x_pronoun", "core", "search", "PRONOUN_WORD", 1),
    ("x_backref", "core", "search", "BACKREF_WORD", 1), ("x_backref_start", "core", "match", "BACKREF_START", 1),
    ("x_deixis", "core", "search", "DEIXIS_WORD", 1), ("x_bare_start", "core", "match", "BARE_START", 1),
    ("l_wh", "core", "match", "WH", 1), ("l_copula", "core", "search", "COPULA", 1),
    ("l_relative", "core", "search", "RELATIVE", 1),
)
WORDING_POS_GROUPS = (
    ("NOUNY", "NN NNS NNP NNPS"),
    ("FIN", "VBZ VBP VBD MD"),
    ("CARDINAL", "CD"),
    ("PARTICIPLE", "VBG VBN"),
    ("IMPERATIVE", "VB"),
    ("THE_COMMON", "NN NNS JJ"),
    ("THE_PROPER", "NNP NNPS"),
    ("DROPPED_TAGS", ", : . ( ) `` ''"),
)
NAMING_CONTAINERS = ("CONTAINERS", "quote item")
NAMING_NEIGHBOURS = ("NEIGHBOURS", "previous next")

# --- Parser & tagger morphological labels ---------------------------------
UD_TENSE_PAST = "Past"
UD_NUM_SING = "Sing"
UD_VERB_PART = "Part"
KNIV_OFFSET_PERWORD = "perword"

# --- Grader internal labels, morphology & spelling ------------------------
KOBAK_IGNORED_STYLE_POS = {"preposition", "pronoun", "pronoun/adverb", "particle"}
QUOTE_CONTINUE_READINGS = ("opened", "closes")
NOMINALISATION_ADJECTIVE_DETACH = (("er", ""), ("er", "e"), ("est", ""), ("est", "e"), ("ier", "y"), ("iest", "y"))
NOMINALISATION_REFUSAL_RULES = ("tagger", "phrase", "premodifier")
NOMINALISATION_DEFINITION_STOP_RULES = ("phrase", "coordination", "title")
PARTICIPIAL_CLAUSE_HOST_STATES = {"host", "weak"}
THAT_RELATIVE_STATUS_READY = "ready"
THAT_RELATIVE_DECISION_REMOVE = "remove"
FRONTED_OPENS_DEGREE = "degree"

# --- CLI, work-bundle & report wire formats -------------------------------
AUDIT_DEPTHS = ("balanced", "all")
ACTION_FIX = "fix"
CLI_COMMANDS = {"preflight", "audit"}
CLI_COMMAND_PREFLIGHT = "preflight"
OUTPUT_FORMATS = {"json", "markdown"}
OUTPUT_FORMAT_JSON = "json"
COVERAGE_MODE_FULL = "full"
STRUCTURE_SEGMENT_TYPES = {"heading", "paragraph", "list_block", "slide_title", "caption"}
SEMANTIC_ANSWER_FIELDS = {"id", "status", "answer", "evidence"}
SEMANTIC_STATUS_CLEAR = "clear"
SEMANTIC_STATUS_FLAGGED = "flagged"
SEMANTIC_STATUSES = {SEMANTIC_STATUS_CLEAR, SEMANTIC_STATUS_FLAGGED}
BUNDLE_REQUIRED_FIELDS = {
    "schema_version", "bindings", "segments", "categories",
    "semantic_candidates", "semantic_questions", "semantic_answers",
}
SEGMENT_REQUIRED_FIELDS = {"id", "type", "start_byte", "end_byte"}

AUDIT_HEADER_LOOKAHEAD = r"(?=\r?\n(?:Auto-detected:|Severity:))"
ALL_CLEAR_LINE_RE = re.compile(
    r"^\s*(?:>\s*)?\d+\s+of\s+\d+\s+clear\s*·\s*agent\s+reading\s+clean\s*·\s*signal\s+stacking:\s*clear\.",
    re.IGNORECASE | re.MULTILINE,
)
TRY_LINE_RE = re.compile(r"^\s*Try\s*[:\s]", re.MULTILINE)
FLAG_LIKE_BLOCK_RE = re.compile(r'(^\s*-\s*["“])|(^\s*Where\s*:)|(^\s*Try\s*[:\s])', re.MULTILINE)
NEW_COUNTS_LINE_RE = re.compile(
    r"^Auto-detected:\s+\d+\s+of\s+\d+\s+flagged\s+·\s+Agent-assessed:\s+\d+\s+of\s+\d+\s+flagged\s*$",
    re.MULTILINE,
)
NEW_SEVERITY_LINE_RE = re.compile(
    r"^Severity:\s+\d+\s+hard\s+fail\s+·\s+\d+\s+strong\s+warning\s+·\s+\d+\s+context\s+warning\s*$",
    re.MULTILINE,
)
NEW_SIGNAL_STACKING_LINE_RE = re.compile(
    r"^Signal\s+stacking(?::\s+clear\s*\(.+\)|\s+triggered:\s+\d+\s+of\s+\d+\s+threshold\s*\(.+\))\s*$",
    re.MULTILINE,
)
OLD_AGENT_JUDGEMENT_FLAGGED_LINE_RE = re.compile(r"^-\s+[^—\n]+—\s+Flagged", re.MULTILINE)
NEW_COVERAGE_HEADER_RE = re.compile(
    r"^\|\s*Test\s*\|\s*Severity\s*\|\s*Result\s*\|\s*Detail\s*\|\s*$",
    re.MULTILINE,
)
OLD_COVERAGE_HEADER_RE = re.compile(
    r"^\|\s*Pattern\s*\|\s*Result\s*\|\s*Action\s*\|\s*$",
    re.MULTILINE,
)
META_KIND_VALUE = "value"
