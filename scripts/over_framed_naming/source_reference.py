"""Research-only source-locator separation before frozen wording features.

Only trailing parenthetical machine-like source locators. No arbitrary parentheses,
quotes, numeric annotations, author/year citations or comma qualifiers are removed.
Original input is retained; spans use Unicode code-point offsets in that input.
"""
import re

from _decomp import P   # the patterns, written in text_rules.py
SHORT, FULL, TAIL = re.compile(P["REF_SHORT"]), re.compile(P["REF_FULL"]), re.compile(P["REF_TAIL"])
def separate(text):
    end=len(text);references=[]
    while (m:=TAIL.search(text[:end])):
        inner=m.group(1).strip()
        if not (SHORT.fullmatch(inner) or FULL.fullmatch(inner)):break
        # A reference-only input is not turned into an empty model input.
        wording=text[:m.start()].rstrip()
        if not wording:break
        references.insert(0,dict(text=text[m.start():end],start=m.start(),end=end))
        end=len(wording)
    return dict(original=text,wording=text[:end],wording_start=0,wording_end=end,references=references)
