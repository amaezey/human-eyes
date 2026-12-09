"""Subdimensions of the five manifestations. Nothing here assumes the five are correct."""
import re

from naming import decimal, digits   # a digit is one of naming.DIGIT_RUNS
import code_labels
import text_rules

P = {k: digits(v) for k, v in text_rules._WORDING_PATTERNS}   # each pattern by name, written in text_rules.py
W = {k: set(v.split()) for k, v in text_rules._WORDING_WORDS}
NOUNY, FIN = W["NOUNY"], W["FIN"]

def tagpairs(r):
    out=[]
    for t in (r.get("pos_tags") or "").split():
        i=t.rfind("/")
        if i>0: out.append((t[:i], t[i+1:]))
    return out

def feats(r):
    s = r["core_after_stripping"]
    raw = r["text"]
    tg = tagpairs(r)
    words = s.split()
    # split on the first separator that could carry a tail
    mcom = re.search(P["COMMA"], s); msem = re.search(P["SEMICOLON"], s)
    mdash= re.search(P["DASH"], s)
    tail = None
    for m in (mcom, msem, mdash):
        if m: tail = s[m.end():].strip(); break
    head = s[:mcom.start()] if mcom else s
    f = {}
    texts = {"core": s, "raw": raw, "tail": tail}
    for name, text, test, pattern, case in text_rules._WORDING_FEATURES:   # one pattern's test of one text
        value = texts[text]
        rx = re.compile(P[pattern], re.I if case else 0)
        f[name] = bool(value) and bool((rx.match if test == code_labels.REGEX_TEST_MATCH else rx.search)(value))
    L = dict(text_rules._WORDING_LIMITS)
    f["q_tail_short"]   = bool(tail) and len(tail.split()) <= L["TAIL_SHORT_MAX"]
    f["q_tail_long"]    = bool(tail) and len(tail.split()) >= L["TAIL_LONG_MIN"]
    f["q_head_is_np"]   = not any(p in FIN for w,p in tg[:len(head.split())])
    f["q_two_tails"]    = len(re.findall(P["COMMA"], s)) >= L["TWO_TAILS_MIN"]
    f["c_cardinal"]     = any(p in W["CARDINAL"] for w,p in tg)
    f["c_big_number"]   = any(p in W["CARDINAL"] and (decimal(w.replace(",","")) or 0)>=L["BIG_NUMBER_MIN"] for w,p in tg)
    f["x_unresolved"]   = False
    for i,(w,p) in enumerate(tg):
        if re.fullmatch(P["PRONOUN_ONLY"], w, re.I) and not any(q in NOUNY for _,q in tg[:i]):
            f["x_unresolved"] = True; break
    f["l_finite"]       = any(p in FIN for w,p in tg)
    f["l_participle"]   = any(p in W["PARTICIPLE"] for w,p in tg)
    f["l_imperative"]   = bool(tg) and tg[0][1] in W["IMPERATIVE"]
    f["l_fullstop"]     = raw.rstrip().endswith(L["FULL_STOP"])
    f["l_two_clauses"]  = sum(1 for w,p in tg if p in FIN) >= L["TWO_CLAUSES_MIN"]
    f["t_cap_the"]      = raw.strip().startswith(L["CAP_THE"])
    f["t_lower_the"]    = raw.strip().startswith(L["LOWER_THE"])
    the = bool(re.match(P["THE_START"], s, re.I)) and len(tg)>1
    f["t_the_common"]   = the and tg[1][1] in W["THE_COMMON"]
    f["t_the_proper"]   = the and tg[1][1] in W["THE_PROPER"]
    f["z_long"]         = len(words) >= L["LONG_MIN"]
    f["z_very_long"]    = len(words) >= L["VERY_LONG_MIN"]
    f["z_short"]        = len(words) <= L["SHORT_MAX"]
    f["z_caps_start"]   = raw[:1].isupper()
    f["z_colon"]        = L["COLON"] in s
    return f

