"""G14 complete candidate: a hybrid finder and a two-part wording judge. Standard library only.

Finder
  Structure where the document states it: Markdown headings, whole-line bold and bold lead-ins,
  table header cells and first-column cells, whole lines ending in a colon, and note-type markers
  (Mae's criteria, complete-v1/CRITERIA.md). Everywhere else, naming.segment's candidates with the
  learned selector in name_selector.py, except candidates on a line or table row a structural name
  already owns.
Judge
  Warn when P0-A flags (the calibrated scorer and cut in pipeline.py, unchanged) or when the
  static-vector classifier's probability reaches its cut. A one-word name never warns.
Assets: name_selector_model.json (selector), static-384/ (vocab, int8 piece vectors, scale),
static384_judge.json (W, b, cut). Offsets are code points.
"""
from array import array
from functools import lru_cache
import json
import math
from pathlib import Path
import re
import unicodedata

import name_selector
import naming
import pipeline
import text_rules   # on the path once naming is imported
import code_labels
from wording_pipeline import Pipeline

HERE = Path(__file__).resolve().parent
VERSION = 'G14-complete-candidate-2026-09-27'

# ---------- structural names ----------
# The names Markdown structure states are naming.names', read from the scan; what GitHub shows of a name is
# naming.inline's reading (https://github.github.com/gfm/#inlines).


# A count ("17 of 24", "2 of 4"): two values, as value_only reads them, either side of "of".
# In a table's first column it is a figure, not a name; "2 of 4 methods compared" is still read.
COUNT = re.compile(f'(.+?){naming.SPACE}+of{naming.SPACE}+(.+)', re.I | re.S)


def count_only(text):
    m = COUNT.fullmatch(text)
    return bool(m) and all(name_selector.value_only(part) and re.search(naming.DIGIT, part) for part in m.groups())


def structural_names(text):
    """naming.names, less what is no name: a count in a first cell, a value alone, and outside a heading,
    more than one sentence (Mae's criteria, complete-v1/CRITERIA.md)."""
    units = []
    for u in naming.names(text):
        s = u['scored']
        if u['first_column'] and count_only(s): continue
        if s and not name_selector.value_only(s) and (u['kind'] == 'heading' or not name_selector.multi_sentence(s)):
            units.append(dict(kind=u['kind'], start=u['start'], end=u['end'], label=text[u['start']:u['end']], scored=s))
    return units


def find(text, model):
    read = naming.scan_text(text)
    marked = structural_names(text)
    taken = []   # line spans owned by structure
    for u in marked:
        a = text.rfind('\n', 0, u['start']) + 1; z = text.find('\n', u['end'])
        taken.append((a, len(text) if z < 0 else z))
    at = 0
    for line, r in zip(text.split('\n'), read):
        # Code, a table, an HTML block and a link reference definition hold no free-text name; nor, as the finder
        # has always read it, does a line of paragraph text that opens with a pipe (free-text candidates come from
        # paragraph text alone, so a heading that opens with a pipe is a name, from naming.names).
        if r[3] in naming.UNNAMED_KINDS or (r[1] < 4 and line.startswith('|', naming._first(line, r[0]))):
            taken.append((at, at + len(line)))
        at += len(line) + 1
    # Numeric-only units are never free-text names.
    free = [u for u in naming.segment(text) if not name_selector.value_only(u['text'])
            and not any(max(a, u['start']) < min(z, u['end']) for a, z in taken)]
    ps = name_selector.probabilities(text, free, model)
    out = [dict(kind=u['kind'], start=u['start'], end=u['end'], label=text[u['start']:u['end']],
                scored=naming.strip(naming.visible(text, u['start'], u['end'])), naming_probability=u['probability'])
           for u in naming.select(free, ps, model['threshold'])]
    out += [dict(u, naming_probability=1.0) for u in marked]
    return sorted(out, key=lambda u: u['start'])


# ---------- static vectors (complete-v1/static_encoder.py tokenize + Compact) ----------
def _basic(text):
    text = unicodedata.normalize('NFD', text.lower())
    text = ''.join(c for c in text if unicodedata.category(c) != code_labels.UNICODE_CAT_NONSPACING_MARK)
    out, word = [], ''
    for c in text:
        cat = unicodedata.category(c)
        if c in naming.SPACE_CHARS or (cat.startswith('C') and not re.fullmatch(naming.DIGIT, c)):
            if word: out.append(word); word = ''
        elif cat.startswith('P') or c in text_rules._ASCII_PUNCTUATION or any(a <= ord(c) < a + n for a, n in text_rules._STATIC_SPLIT_RUNS):
            if word: out.append(word); word = ''
            out.append(c)
        else: word += c
    if word: out.append(word)
    return out


def _wordpiece(word, vocab):
    if len(word) > 100: return ['[UNK]']
    pieces, start = [], 0
    while start < len(word):
        end, cur = len(word), None
        while start < end:
            s = word[start:end] if start == 0 else '##' + word[start:end]
            if s in vocab: cur = s; break
            end -= 1
        if cur is None: return ['[UNK]']
        pieces.append(cur); start = end
    return pieces


class StaticJudge:
    def __init__(self, folder=HERE / 'static-384', model=HERE / 'static384_judge.json'):
        meta = json.loads((folder / 'meta.json').read_text())
        self.vocab = {t: i for i, t in enumerate((folder / 'vocab.txt').read_text(encoding='utf-8').split('\n'))}
        self.dim = meta['dim']
        self.q = array('b'); self.q.frombytes((folder / 'pieces.i8').read_bytes())
        m = json.loads(model.read_text())
        self.W, self.b, self.cut = m['W'], m['b'], m['cut']

    def vector(self, text):
        v = [0.0] * self.dim; d = self.dim
        for w in _basic(text):
            for p in _wordpiece(w, self.vocab):
                i = self.vocab.get(p)
                if i is None: continue
                row = self.q[i * d:(i + 1) * d]
                for j in range(d): v[j] += row[j]
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / n for x in v]

    def probability(self, text):
        return 1 / (1 + math.exp(-(sum(a * w for a, w in zip(self.vector(text), self.W)) + self.b)))


# ---------- checker ----------
# A line ends as text_rules._LINE_END ends one: at \n, \r\n or a lone \r. The finder reads each as
# \n; offsets are then put back into the text as given, so no warning holds a line break's \r.
BREAK = re.compile(text_rules._LINE_END)


def lines_as_newlines(text):
    """The text with each line break as \\n, and for each of its offsets, where it sits in `text`
    (None when the text holds no line break but \\n)."""
    if all(m.group() == '\n' for m in BREAK.finditer(text)): return text, None
    plain, back, i = [], [], 0
    while i < len(text):
        back.append(i)
        m = BREAK.match(text, i)
        plain.append('\n' if m else text[i]); i += len(m.group()) if m else 1
    back.append(len(text))
    return ''.join(plain), back


class Checker(pipeline.Checker):
    """Inherits pipeline.Checker.score (P0-A)."""
    def __init__(self):
        self.scorer = Pipeline()
        self.selector = json.loads((HERE / 'name_selector_model.json').read_text())
        name_selector.check_model(self.selector)
        self.judge = StaticJudge()

    def document(self, text):
        # The check reads the document after its front matter (PD-416), found once its line ends are read as \n and
        # past a byte order mark, as GitHub finds it; its positions are put back into the whole document.
        whole, back = lines_as_newlines(text)
        skip = text_rules.front_matter_end(whole, bom=True)
        plain = whole[skip:]
        units = find(plain, self.selector)
        for u in units:
            u.update(self.score(u['scored'], plain, u['start']))
            u['p0a_flag'] = u['flag']
            u['static_probability'] = self.judge.probability(u['scored'])
            # A single word has nothing in front of the thing it names, so it is never G14 (Mae, 2026-09-29).
            u['flag'] = len(naming.WORD.findall(u['scored'])) > 1 and (u['p0a_flag'] or u['static_probability'] >= self.judge.cut)
            u['start'] += skip; u['end'] += skip
            if back: u['start'], u['end'] = back[u['start']], back[u['end']]
            u['label'] = text[u['start']:u['end']]
            u.update(source=u['label'], utf16_start=len(text[:u['start']].encode('utf-16-le')) // 2,
                     utf16_end=len(text[:u['end']].encode('utf-16-le')) // 2)
        return dict(version=VERSION, scope='Naming units only', severity='Strong warning',
                    p0_cut=self.scorer.cut, static_cut=self.judge.cut,
                    units=units, findings=[u for u in units if u['flag']])


@lru_cache(maxsize=1)
def checker():
    return Checker()
