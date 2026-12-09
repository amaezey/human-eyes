"""Selector for the G14 finder: which naming.segment candidates on lines without Markdown structure are
names. The model asset (name_selector_model.json) is gradient-boosted trees ('trees', 'base') over the 'ctx2'
features: naming.features without the lexical families, plus title_ratio, document-relative numbers from the
document's own lines, and line-position evidence. A model asset of any other kind fails loudly.
"""
from bisect import bisect_left, bisect_right
from functools import lru_cache
import math
import re
import statistics

import naming
import code_labels

SELECTOR = dict(naming.text_rules._SELECTOR_PATTERNS)   # its patterns and words, written in text_rules.py
WORDS = {k: v.split() for k, v in naming.text_rules._SELECTOR_WORDS}
LEXICAL = tuple(WORDS['LEXICAL'])
WORD = naming.WORD
TERM = '.!?,;:'
QUOTE = re.escape(naming.text_rules._QUOTE_MARKER)
MARKS = rf'^[ \t{QUOTE}#]*(?:{naming.digits(naming.text_rules._NAME_BULLET_MARK)})?'   # quote, heading and bullet marks
BULLETLINE = naming.BULLET
OPEN, CLOSE = '([{', ')]}'


# Mae (CRITERIA.md): multi-sentence paragraphs are not names. A boundary is . ! or ?, optionally a closing
# quote or bracket, whitespace, then more text. A period after a leading list number, a single-letter
# initial or one of these abbreviations is not a boundary. Markdown headings are exempt (callers decide).
SENTENCE_END = re.compile(r'[.!?]["\'”’)\]]*\s+(?=\S)')
ABBREVIATIONS = set(WORDS['ABBREVIATIONS'])


def sentence_ends(text):
    """End offsets of the sentence boundaries in text (see multi_sentence)."""
    for m in SENTENCE_END.finditer(text):
        if text[m.start()] == '.':
            before = text[:m.start()].split()
            token = before[-1].lstrip('(["\'“‘') if before else ''
            if len(token) == 1 and token.isalpha(): continue          # initial: THOMAS J. KARL
            if token in ABBREVIATIONS: continue                          # e.g. / Dr. / No.
            if len(before) == 1 and token.isdecimal(): continue         # list number: 1. Get Your Vaccine
        yield m.end()


def multi_sentence(text):
    return next(sentence_ends(text), None) is not None


# Mae (CRITERIA.md): text that is only numbers or symbols is not a name. Same pattern as the structural layer.
VALUE = re.compile(f'(?:{naming.SPACE}|{naming.DIGIT}|[.,%:/–—+\\-()xX£$€#~≈<>])*')


def value_only(text):
    return bool(VALUE.fullmatch(text))


# Mae (CRITERIA.md): narrative is content, not a name. Without formatting, a line that opens with a whole
# clause and runs on past a colon ("Jeff Bezos had a big realization in 1994: the world of retail...") is
# a sentence of prose. Kept as names: Title Case text, fragments of one or two words, short text (up to eight
# words) ending on a verb or preposition that the colon completes ("The final answer is:", "This E-mail was sent to:"), and text
# opened by a wh-word or preposition ("If the river remains poisoned:"). Part-of-speech tags only.
FINITE = set(dict(naming.text_rules._WORDING_WORDS)['FIN'].split())   # a finite verb's tags
COLON = re.compile(SELECTOR['COLON'])
EMPHASIS, FIELD = re.compile(SELECTOR['EMPHASIS']), re.compile(SELECTOR['FIELD'])
QUOTED = re.compile(r'\([^()]*\)|\[[^\[\]]*\]|"[^"]*"|“[^”]*”')
LINE_START = re.compile(rf'[ \t{QUOTE}]*(?:{naming.digits(naming.text_rules._NAME_BULLET_MARK)})?["“*_`]*')


def _main_clause(pos):
    """A subject, then the first finite verb, with no relative clause between them ("Fixes that delete facts",
    "The reason it looked like a stranger") and no subordinate one ("My view, since you'll ask")."""
    f = next((i for i, p in enumerate(pos) if p in FINITE), None)
    if f is None or pos[0] in WORDS['SUBORDINATE_OPENING_TAGS'] or any(p in WORDS['RELATIVE_TAGS'] for p in pos[:f]): return False
    if f >= 2 and pos[f - 1] == 'PRP' and (pos[f - 2].startswith('NN') or pos[f - 2] == 'IN'): return False
    return any(p.startswith(('NN', 'PRP', 'EX')) for p in pos[:f])


def sentence_before_colon(text, start, end):
    """The candidate lies inside the sentence that runs from its line's start, or from the previous sentence's
    end, to a colon, and that text is a whole clause. Every piece of it goes with it, so no shorter span of it
    is picked instead. "I'll keep it simple. Short Version: ..." judges only "Short Version"."""
    line_start = text.rfind('\n', 0, start) + 1; line_end = text.find('\n', end); line_end = len(text) if line_end < 0 else line_end
    body = LINE_START.match(text, line_start, line_end).end()
    colon = COLON.search(text, body, line_end)
    if colon is None: return False
    body += max(sentence_ends(text[body:colon.start()]), default=0)   # only the sentence the colon ends
    if start < body or end > colon.start() or not text[colon.end():line_end].strip(' \t*_`'): return False
    return _is_sentence(text[body:colon.start()])


@lru_cache(maxsize=30000)
def _is_sentence(s):
    s = s.strip().rstrip('*_`"”').strip(); words = [w for w in s.split() if w[:1].isalpha()]
    if len(s.split()) < 3 or sum(w[:1].isupper() for w in words) / max(1, len(words)) >= .6: return False
    s = QUOTED.sub(' ', s).strip()   # a quoted or bracketed example is not the line's own clause
    pos = naming.tags(s)
    if not pos or (len(s.split()) <= 8 and pos[-1] in FINITE | {'IN', 'TO'}): return False
    if _main_clause(pos): return True
    lead, _, rest = s.rpartition(',')   # an opening phrase, then the clause: "In 2002, the memo's author had a vision"
    return bool(lead) and bool(rest.strip()) and _main_clause(naming.tags(rest.strip()))


def _bucket(n): return 0 if n <= 1 else 1 if n <= 3 else 2 if n <= 6 else 3 if n <= 10 else 4 if n <= 20 else 5


def _lines(text):
    out = []; at = 0; raw = text.split('\n'); read = naming.scan_text(text)
    for i, line in enumerate(raw):
        s, at = at, at + len(line) + 1
        if read[i][3] == code_labels.MD_KIND_FENCE or not line.strip(): continue   # as the selector was fitted: fenced code is not the document's text, indented code is
        body = re.sub(MARKS, '', line)
        body = EMPHASIS.sub(r'\2', body).strip()
        iso = (i == 0 or not raw[i - 1].strip()) and (i + 1 == len(raw) or not raw[i + 1].strip())
        field = FIELD.match(body)
        prev = raw[i - 1] if i else ''; nxt = raw[i + 1] if i + 1 < len(raw) else ''
        nb = re.sub(MARKS + r'[*_`"“]*', '', nxt)
        out.append(dict(start=s, end=s + len(line), chars=len(line.rstrip()), raw=i,
                        wrap_next=bool(nxt.strip()) and body[-1:] not in '.!?:;' and nb[:1].islower() and not BULLETLINE.match(nxt),
                        wrap_prev=bool(prev.strip()) and prev.rstrip()[-1:] not in '.!?:;' and body[:1].islower() and not BULLETLINE.match(line),
                        words=len(WORD.findall(body)), isolated=iso, terminal=body[-1:] in TERM, upper=body[:1].isupper(),
                        field=bool(field)))
    return out


def _shape(l): return (l['isolated'], _bucket(l['words']), l['terminal'], l['upper'])


def _context(text):
    """Per-document numbers shared by every candidate; None when the document has no text lines."""
    L = _lines(text)
    if not L: return None
    lw = sorted(l['words'] for l in L); shapes = {}
    for j, l in enumerate(L): shapes.setdefault(_shape(l), []).append(j)
    nextlonger = {sh: sum(1 for j in js if j + 1 < len(L) and L[j + 1]['words'] > L[j]['words'] * 2) / len(js) for sh, js in shapes.items()}
    width = {}; run = []
    for l in L + [None]:   # widest line of each run of adjacent lines (hard-wrap evidence)
        if l is None or (run and l['raw'] != run[-1]['raw'] + 1):
            for x in run: width[x['raw']] = max(y['chars'] for y in run)
            run = []
        if l is not None: run.append(l)
    return dict(L=L, starts=[l['start'] for l in L], lw=lw, med=statistics.median(lw), shapes=shapes, nextlonger=nextlonger,
                short_open=sum(1 for l in L if l['words'] <= 8 and not l['terminal']) / len(L),
                isolated=sum(l['isolated'] for l in L) / len(L), fields=sum(l['field'] for l in L), width=width,
                wraps=sum(l['wrap_next'] for l in L) / len(L))


def _ctx(text, u, c):
    L = c['L']; j = max(0, bisect_right(c['starts'], u['start']) - 1); l = L[j]; med = c['med']; n = len(L)
    cw = len(WORD.findall(naming.norm(u['text'])))
    sh = _shape(l); same = len(c['shapes'][sh]) - 1
    nxt = L[j + 1]['words'] if j + 1 < n else 0
    pre = text[l['start']:u['start']]; post = text[u['end']:l['end']]
    whole = not pre.strip(' \t' + naming.text_rules._QUOTE_MARKER + '#*_`-+•.()0123456789') and not post.strip(' \t*_`:#')
    f = dict(line_rel=math.log((l['words'] + 1) / (med + 1)), cand_rel=math.log((cw + 1) / (med + 1)),
             line_pct=bisect_left(c['lw'], l['words']) / len(c['lw']), cand_line=cw / max(1, l['words']),
             shape_same=math.log1p(same), shape_frac=same / n, shape_nextlonger=c['nextlonger'][sh] if same else 0.0,
             next_line_rel=math.log((nxt + 1) / (l['words'] + 1)), doc_short_open=c['short_open'], doc_isolated=c['isolated'],
             doc_fields=c['fields'] / n, doc_lines=math.log1p(n), whole_line=whole, isolated=l['isolated'],
             short_open_x_doc=(l['words'] <= 8 and not l['terminal']) * c['short_open'],
             field_x_docfields=(u.get('separator') == ':') * c['fields'] / n)
    lead = re.sub(MARKS, '', pre); bare = lead.strip(' \t*_`'); inside = text[u['start']:u['end']]
    depth = sum(lead.count(x) for x in OPEN) - sum(lead.count(x) for x in CLOSE)
    widest = max(1, c['width'].get(l['raw'], l['chars']))
    f.update(c2_wrap_next=l['wrap_next'] and not post.strip(), c2_wrap_prev=l['wrap_prev'] and not bare,
             c2_width=l['chars'] / widest, c2_doc_wraps=c['wraps'],
             c2_wrap_x_width=(l['wrap_next'] and not post.strip()) * l['chars'] / widest,
             c2_mid_line=bool(bare), c2_pre_words=math.log1p(len(WORD.findall(lead))), c2_post_words=math.log1p(len(WORD.findall(post))),
             c2_sentence_start=not bare or bare[-1:] in '.!?:;', c2_bracket_depth=min(3, max(0, depth)),
             c2_in_quote=bool(bare) and bare[-1:] in '"“\'‘`',
             c2_unbalanced=any(inside.count(a) != inside.count(b) for a, b in WORDS['BRACKET_PAIRS']) or inside.count('"') % 2 == 1,
             c2_post_alnum=post[:1].isalnum(), c2_pre_alnum=pre[-1:].isalnum())
    return {'ctx_' + k: float(v) for k, v in f.items()}


def features(u, text=None, context=None):
    f = {k: v for k, v in naming.features(u).items() if not k.startswith(LEXICAL)}
    ws = [w for w in u['text'].split() if w[:1].isalpha()]
    f['title_ratio'] = sum(w[:1].isupper() for w in ws) / max(1, len(ws))
    if context is not None: f.update(_ctx(text, u, context))
    return f


def score(f, m):
    z = m['base']
    for nodes in m['trees']:
        n = nodes[0]
        while 'v' not in n: n = nodes[n['l'] if f.get(n['f'], 0.0) <= n['t'] else n['r']]
        z += n['v']
    return 1 / (1 + math.exp(-max(-700, min(700, z))))


def check_model(model):
    """The one selector the check runs: gradient-boosted trees over the 'ctx2' features, kept by the highest."""
    if model.get('mode') != 'ctx2' or not isinstance(model.get('trees'), list) or not isinstance(model.get('base'), (int, float)) or model.get('select', code_labels.MODEL_SELECT_MAX) != code_labels.MODEL_SELECT_MAX:
        raise ValueError(f"the selector model must be gradient-boosted trees over the ctx2 features, kept by the highest (got mode {model.get('mode')!r})")


def probabilities(text, units, model):
    """Numeric-only, multi-sentence and sentence-before-colon candidates are 0.0."""
    context = _context(text)
    return [0.0 if value_only(u['text']) or never_a_name(text, u) else score(features(u, text, context), model) for u in units]


def never_a_name(text, u):
    return multi_sentence(u['text']) or value_only(u['text']) or sentence_before_colon(text, u['start'], u['end'])
