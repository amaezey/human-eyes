"""The Penn Treebank word tokenizer, as NLTK's `NLTKWordTokenizer` applies it.

The tagger's weights were trained on Treebank tokens, so the text must be cut the same
way before it is tagged: punctuation off the words, contractions split at the clitic
("don't" is "do" + "n't", "can't" is "ca" + "n't"), quotes to their Treebank forms.
Each rule below is one of NLTK's, in NLTK's order, over one sentence at a time.
Rewritten from nltk/tokenize/destructive.py (Apache License 2.0, The NLTK Project).
"""

from pathlib import Path
import re
import sys


def _contraction_rules():
    scripts_dir = str(Path(__file__).resolve().parent.parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import word_lists

    loaded = word_lists.load_word_lists()
    rules = []
    for row in word_lists.get_rows(loaded, "treebank_contraction_splits"):
        first = re.escape(row["first"])
        second = re.escape(row["second"])
        tail = r"(?=\s)" if row["before_space"] else r"\b"
        rules.append((re.compile(rf"(?i)\b({first})({second}){tail}"), r" \1 \2 "))
    return rules

RULES = [
    # Opening quotes: a curly or chevron opener, or a run of backticks, is its own token.
    (re.compile("([«“‘„]|[`]+)"), r" \1 "),
    # A straight double quote that opens the sentence becomes the Treebank opener ``.
    (re.compile(r'^"'), r"``"),
    (re.compile(r"(``)"), r" \1 "),
    # A double quote (or two single quotes) after a space or an opening bracket also opens.
    (re.compile(r"([ \(\[{<])(\"|'{2})"), r"\1 `` "),
    # An apostrophe before a one-letter word is a quote, not a clitic ('a → ' a).
    (re.compile(r"(?i)(')(?!re|ve|ll|m|t|s|d|n)(\w)\b"), r"\1 \2"),
    # A period at the very end comes off the word, with any closers after it.
    (re.compile(r'([^\.])(\.)([\]\)}>"\'»”’ ]*)\s*$'), r"\1 \2 \3 "),
    # A colon or comma comes off unless a digit follows (3,36 and 10:30 stay whole).
    (re.compile(r"([:,])([^\d])"), r" \1 \2"),
    (re.compile(r"([:,])$"), r" \1 "),
    # An ellipsis of two or more periods is one token.
    (re.compile(r"\.{2,}"), r" \g<0> "),
    # These symbols are always their own token.
    (re.compile(r"[;@#$%&]"), r" \g<0> "),
    # The final-period rule again, for a sentence whose closers were straight quotes.
    (re.compile(r'([^\.])(\.)([\]\)}>"\']*)\s*$'), r"\1 \2\3 "),
    (re.compile(r"[?!]"), r" \g<0> "),
    # A closing single quote after a word, before a space, comes off (cats' → cats ').
    (re.compile(r"([^'])' "), r"\1 ' "),
    (re.compile(r"[*]"), r" \g<0> "),
    # Brackets of every kind are their own token.
    (re.compile(r"[\]\[\(\)\{\}\<\>]"), r" \g<0> "),
    # A double hyphen is a dash token.
    (re.compile(r"--"), r" -- "),
]

# After the sentence is padded with one space each side.
ENDING_RULES = [
    # Closing curly and chevron quotes are their own token.
    (re.compile("([»”’])"), r" \1 "),
    # Two single quotes, or a straight double quote, is the Treebank closer ''.
    (re.compile(r"''"), " '' "),
    (re.compile(r'"'), " '' "),
    (re.compile(r"\s+"), " "),
    # Possessive and short clitics split from the word: 's 'm 'd and a bare '.
    (re.compile(r"([^' ])('[sS]|'[mM]|'[dD]|') "), r"\1 \2 "),
    # Verb clitics and the negative split from the word: 'll 're 've n't.
    (re.compile(r"([^' ])('ll|'LL|'re|'RE|'ve|'VE|n't|N'T) "), r"\1 \2 "),
    # Fused words split in two, as the Treebank did: cannot, gimme, gonna, gotta, wanna.
    (re.compile(r"(?i)\b(can)(not)\b"), r" \1 \2 "),
    (re.compile(r"(?i)\b(d)('ye)\b"), r" \1 \2 "),
    *_contraction_rules(),
    # 'tis and 'twas split after the t.
    (re.compile(r"(?i) ('t)(is)\b"), r" \1 \2 "),
    (re.compile(r"(?i) ('t)(was)\b"), r" \1 \2 "),
]


def tokenize(sentence):
    """Treebank tokens of one sentence, in order."""
    for pattern, replacement in RULES:
        sentence = pattern.sub(replacement, sentence)
    sentence = " " + sentence + " "
    for pattern, replacement in ENDING_RULES:
        sentence = pattern.sub(replacement, sentence)
    return sentence.split()


def token_offsets(sentence, tokens):
    """Where each Treebank token starts in the sentence it was cut from.

    Walks the sentence once. A token the tokenizer rewrote (a straight quote
    turned into `` or '') is placed on its one source character; one that cannot
    be placed at all gets None. The app uses the same rule in `tokenOffsets`.
    """
    cursor = 0
    offsets = []
    for token in tokens:
        while cursor < len(sentence) and sentence[cursor].isspace():
            cursor += 1
        width = len(token)
        if not sentence.startswith(token, cursor):
            if token in ("``", "''") and cursor < len(sentence) and sentence[cursor] == '"':
                width = 1
            else:
                found = sentence.find(token, cursor)
                if found < 0:
                    offsets.append(None)
                    continue
                cursor = found
        offsets.append(cursor)
        cursor += width
    return offsets
