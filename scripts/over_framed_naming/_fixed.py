"""The parts of the over-framed naming study's core stripper that the wording pipeline's safe_core reads."""
import re

from _decomp import P, W   # the patterns and words, written in text_rules.py
NUMCOMMA = re.compile(P["NUMCOMMA"])
FUNC = W["FUNC"]
def is_reference(inner):
    """A bracket holding a citation, a date or an id list, not a qualifier."""
    s = inner.strip()
    if re.search(P["YEAR"], s): return True
    for part in re.split(P["LIST_SPLIT"], s):
        toks = part.split()
        if not toks: return False
        for t in toks:
            bare = t.strip("#.").lower()
            if bare in FUNC: return False
            if not re.fullmatch(P["ID_TOKEN"], t): return False
            if t[:1].islower() and not re.search(P["ID_DIGIT"], t): return False
    return True
BRACKET = re.compile(P["BRACKET"])
