"""grade.py's grammar parser: kniv-v7-tiny-en (dragonscale-ai, Apache-2.0), the same model the app runs
with the same tokenizer and sentence splitter, the same
first-subword indices, the same tree decoding, and XPOS derived from UPOS and FEATS. One thread, so that
the scores match the app's single-threaded WASM run as closely as the two runtimes allow (on 1,009 test
sentences 18 differ in some field, all near-ties; none changes a grade.py count on the 156 samples).

HUMAN_EYES_KNIV_DIR can point to the model files at the pinned revision.
Each file is checked against its published SHA-256 before it is loaded.
Needs onnxruntime, tokenizers and numpy."""
import hashlib, json, re, bisect, os
from pathlib import Path
import sys
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import code_labels
import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer
from onnx_u8u8 import to_u8u8

KNIV_REVISION = "b1a3d24b8be1c3108fae34eb562dd5d1995a5b3b"
KNIV_FILES = {
    "plain-int8.onnx": "cbee7dea98a669d27e10e14e9b99dfb3b1a77a67d5a769de85cd8e581e97ebdc",
    "dep_rel-int8.onnx": "688bf087ab3081e8ce664dc885d0fbf40f7afc68e6683140e651d07778fe49b4",
    "onnx_meta.json": "8f9f20e70aaf8f718f002ff4269b69f69e13b2ea3c2606a30bd84f5b458b16ef",
    "tokenizer.json": "6c8aaa9a542084f2457eab775d4eeb51f92a70c0fd9de28d5edb0ddec3c08d30",
}


def model_dir():
    if os.environ.get("HUMAN_EYES_KNIV_DIR"):
        return Path(os.environ["HUMAN_EYES_KNIV_DIR"])
    cache_root = Path(os.environ["XDG_CACHE_HOME"]) if os.environ.get("XDG_CACHE_HOME") else Path.home() / ".cache"
    return cache_root / "human-eyes" / "kniv" / KNIV_REVISION


_DIR = model_dir()
for _name, _hash in KNIV_FILES.items():
    _path = _DIR / _name
    if not _path.is_file():
        raise FileNotFoundError(f"{_name} not found in {_DIR} (set HUMAN_EYES_KNIV_DIR to the directory with the pinned model files)")
    if hashlib.sha256(_path.read_bytes()).hexdigest() != _hash:
        raise ValueError(f"{_name} is not the pinned kniv-v7-tiny-en file (SHA-256 differs)")
so = ort.SessionOptions(); so.log_severity_level = 3; so.intra_op_num_threads = 1; so.inter_op_num_threads = 1
so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
meta = json.loads((_DIR / "onnx_meta.json").read_text(encoding="utf-8")); L = meta["labels"]
# The weights are rewritten from int8 to uint8 (exactly the same arithmetic) so the result does not depend on the
# CPU: onnx_u8u8.py says why.
plain = ort.InferenceSession(to_u8u8((_DIR / "plain-int8.onnx").read_bytes())[0], so, providers=["CPUExecutionProvider"])
deprel = ort.InferenceSession(str(_DIR / "dep_rel-int8.onnx"), so, providers=["CPUExecutionProvider"])
tok = Tokenizer.from_file(str(_DIR / "tokenizer.json")); tok.no_padding(); tok.no_truncation()
ROUND = 0.0
FIRST = "perword"
# Python's str.split() whitespace, which the JS host copies (PYSPACE_CHARS)
_SENT_END = re.compile(r"(?<=[.!?])[\"')\]]*\s+(?=[A-Z0-9\"'(\[])")
_URLISH = re.compile(r"""(?:https?://|www\.)\S+|\S+@\S+\.\w+""")
_CLITIC = re.compile(r"(?i)(.+?)(n['’]t|['’]s|['’]re|['’]ve|['’]ll|['’]d|['’]m)$")
_TOKEN = re.compile(r"""\d+(?:[.,]\d+)*(?:%|st|nd|rd|th)?|\w+(?:[-'’]\w+)*|\.\.\.|[^\w\s]""")
def tokenize(text):
    out = []
    for chunk in text.split():
        if _URLISH.fullmatch(chunk): out.append(chunk); continue
        for t in _TOKEN.findall(chunk):
            m = _CLITIC.match(t)
            if m and m.group(1): out.extend([m.group(1), m.group(2)])
            else: out.append(t)
    return out
def split_sentences(text):
    parts = [p.strip() for p in _SENT_END.split(text) if p.strip()]
    return parts or ([text.strip()] if text.strip() else [])
def apply_script(word, script):
    case, strip, append = script.split('|', 2)
    w = word.lower() if case else word
    return w[:len(w) - int(strip)] + append
def _r(x):
    return np.round(x / ROUND) * ROUND if ROUND > 0 else x
def _cycle(heads):
    state = [0] * len(heads)
    for start in range(1, len(heads)):
        path, j = [], start
        while j > 0 and state[j] == 0:
            state[j] = 1; path.append(j); j = int(heads[j])
        if j > 0 and state[j] == 1: return path[path.index(j):]
        for k in path: state[k] = 2
    return None
def _cle(S_):
    N = S_.shape[0]; heads = S_.argmax(1); heads[0] = -1
    cyc = _cycle(heads)
    if cyc is None: return heads
    inC = set(cyc); rest = [i for i in range(N) if i not in inC]; c = len(rest)
    S2 = np.full((c + 1, c + 1), -np.inf); S2[:c, :c] = S_[np.ix_(rest, rest)]
    held = S_[cyc, heads[cyc]]; enter = S_[np.ix_(cyc, rest)] - held[:, None]
    S2[c, :c] = enter.max(0); leave = S_[np.ix_(rest, cyc)]; S2[:c, c] = leave.max(1)
    np.fill_diagonal(S2, -np.inf)
    sub = _cle(S2); out = heads.copy()
    for k, d in enumerate(rest):
        if d == 0: continue
        out[d] = cyc[leave[k].argmax()] if sub[k] == c else rest[sub[k]]
    h = sub[c]; out[cyc[enter[:, h].argmax()]] = rest[h]
    return out
def tree_heads(S_):
    heads = _cle(S_)
    roots = [i for i in range(1, len(heads)) if heads[i] == 0]
    if len(roots) <= 1: return heads
    best, bs = heads, -np.inf
    for r in roots:
        T = S_.copy(); T[1:, 0] = -np.inf; T[r, 0] = S_[r, 0]
        h = _cle(T); sc = T[np.arange(1, len(h)), h[1:]].sum()
        if sc > bs: best, bs = h, sc
    return best
def log_softmax(x):
    m = x.max(-1, keepdims=True); return x - m - np.log(np.exp(x - m).sum(-1, keepdims=True))
def xpos(upos, feats):
    f = dict(x.split('=', 1) for x in feats.split('|')) if feats not in ('_', '') else {}
    if upos in ('VERB', 'AUX'):
        vf, t = f.get('VerbForm'), f.get('Tense')
        if vf == 'Fin' and f.get('Mood') == 'Imp': return 'VB'
        if vf == 'Fin' and t is None: return 'MD'
        if vf == 'Fin' and t == code_labels.UD_TENSE_PAST: return 'VBD'
        if vf == 'Fin' and t == 'Pres': return 'VBZ' if f.get('Person') == '3' and f.get('Number') == code_labels.UD_NUM_SING else 'VBP'
        if vf == 'Inf': return 'VB'
        if vf == 'Ger' or (vf == code_labels.UD_VERB_PART and t == 'Pres'): return 'VBG'
        if vf == code_labels.UD_VERB_PART: return 'VBN'
        return 'VB'
    if f.get('PronType') in ('Int', 'Rel'): return 'WP'
    return '_'
def run_raw(text):
    sents = [s for s in (tokenize(x) for x in split_sentences(text)) if s]
    if not sents: return None
    tokens = [w for s in sents for w in s]; sp = []; p = 0
    for s in sents: sp.append((p, p + len(s))); p += len(s)
    ids = tok.encode(' '.join(tokens), add_special_tokens=True).ids
    if FIRST == code_labels.KNIV_OFFSET_PERWORD:
        first = []; pos = 1
        for i, w in enumerate(tokens):
            first.append(pos); pos += len(tok.encode(w if i == 0 else ' ' + w, add_special_tokens=False).ids)
    else:
        e = tok.encode(' '.join(tokens), add_special_tokens=True); starts, q = [], 0
        for w in tokens: starts.append(q); q += len(w) + 1
        first = [-1] * len(tokens)
        for ti, (a, b) in enumerate(e.offsets):
            if b <= a: continue
            wi = bisect.bisect_right(starts, b - 1) - 1
            if first[wi] < 0: first[wi] = ti
    if len(ids) > meta['max_subwords']: raise ValueError('too long')
    W = len(tokens); sent = np.full(W, -1, dtype=np.int64)
    for j, (a, b) in enumerate(sp): sent[a:b] = j
    first = np.asarray(first, dtype=np.int64)
    x = {'input_ids': np.asarray([ids], dtype=np.int64), 'attention_mask': np.ones((1, len(ids)), dtype=np.int64),
         'first_subword': first[None], 'word_mask': np.ones((1, W), dtype=bool), 'sent_of_word': sent[None],
         'sent_ids': np.arange(len(sp), dtype=np.int64)}
    o = dict(zip(meta['graphs']['plain']['outputs'], plain.run(None, x)))
    return tokens, sp, o
def parse(text):
    r = run_raw(text)
    if r is None: return ''
    tokens, sp, o = r
    arc = o['arc'][0]; W = len(tokens); head = np.zeros(W, dtype=np.int64); local = []
    for (a, b) in sp:
        n = b - a
        lp = log_softmax(_r(arc[a:a + n].astype(np.float64)))
        M = np.full((n + 1, n + 1), -np.inf)
        for k in range(n):
            M[k + 1, 0] = lp[k, 0]; M[k + 1, 1:] = lp[k, a + 1:a + n + 1]; M[k + 1, k + 1] = -np.inf
        h = [int(v) for v in tree_heads(M)[1:]]; local.append(h)
        head[a:b] = [0 if hh == 0 else a + hh for hh in h]
    rel = _r(deprel.run(None, {'rel_dep': o['rel_dep'], 'rel_head': o['rel_head'], 'head': head[None]})[0][0]).argmax(-1)
    upos = _r(o['pos'][0]).argmax(-1); morph = _r(o['morph'][0]).argmax(-1); lemma = _r(o['lemma'][0]).argmax(-1)
    out = ''; cur = 0
    for si, (a, b) in enumerate(sp):
        for i in range(a, b):
            k = text.find(tokens[i], cur); cur = k + len(tokens[i]) if k >= 0 else cur
            nxt = text.find(tokens[i + 1], cur) if i + 1 < len(tokens) else -1
            u = L['pos'][upos[i]]; f = L['morph'][morph[i]] or '_'
            out += '\t'.join([str(i - a + 1), tokens[i], apply_script(tokens[i], L['lemma'][lemma[i]]), u, xpos(u, f), f,
                              str(local[si][i - a]), L['dep'][rel[i]], '_', 'SpaceAfter=No' if nxt == cur else '_']) + '\n'
        out += '\n'
    return out
if __name__ == '__main__':
    import sys, time
    src = json.load(open(sys.argv[1])); t0 = time.time()
    res = {k: parse(k) for k in src}
    json.dump(res, open(sys.argv[2], 'w')); print(len(res), 'parsed', round(time.time() - t0, 1), 's')
