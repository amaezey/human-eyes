"""Local naming-role and exact-boundary recognition, independent of wording scores.

The segmenter exposes structural alternatives. Only actual heading markup is a
positive decision; bold, line breaks, field delimiters and prose are evidence for
the learned selector in name_selector.py. Source offsets are Python code points (exclusive end).
"""
from collections import Counter
from functools import lru_cache
import math
from pathlib import Path
import re
import sys

# text_rules.py and the part-of-speech tagger sit beside grade.py, one folder up.
if str(Path(__file__).resolve().parent.parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import code_labels
import text_rules  # noqa: E402
from tagger.perceptron import PerceptronTagger  # noqa: E402

# What over-framed naming reads as a digit and as whitespace: the runs in text_rules.py.
DIGIT_RUNS, SPACE_RUNS = text_rules.DIGIT_RUNS, text_rules.SPACE_RUNS


def _class(runs):
    return '[' + ''.join(f'{re.escape(chr(a))}-{re.escape(chr(a + n - 1))}' for a, n in runs) + ']'


DIGIT, SPACE = _class(DIGIT_RUNS), _class(SPACE_RUNS)
SPACE_CHARS = ''.join(chr(c) for a, n in SPACE_RUNS for c in range(a, a + n))


def digits(source):
    """`source`, a regular expression, with each \\d read as a digit of DIGIT_RUNS, inside a class or out."""
    out, i, inside = [], 0, False
    while i < len(source):
        if source[i] == '\\' and i + 1 < len(source):
            out.append((DIGIT[1:-1] if inside else DIGIT) if source[i + 1] == 'd' else source[i:i + 2]); i += 2; continue
        inside = (inside or source[i] == '[') and not (inside and source[i] == ']')
        out.append(source[i]); i += 1
    return ''.join(out)


def is_digit(c):
    """What Python's str.isdigit() accepts, read from DIGIT_RUNS and text_rules._ISDIGIT_EXTRA."""
    return c in text_rules._ISDIGIT_EXTRA or decimal(c) is not None


def decimal(text):
    """The number `text` writes in digits of DIGIT_RUNS, or None when it holds anything else."""
    value = 0
    for ch in text:
        run = next((a for a, n in DIGIT_RUNS if a <= ord(ch) < a + n), None)
        if run is None: return None
        value = value * 10 + (ord(ch) - run) % 10
    return value if text else None


def strip(text):
    """`text` without the whitespace at either end."""
    return text.strip(SPACE_CHARS)


# GitHub's block structure, read once per document by scan() as cmark-gfm reads it (the GitHub Flavored
# Markdown specification's appendix, "A parsing strategy", and its tables extension): each line first goes on
# in the open block quotes, list items and blocks that it continues, then may open new ones, and a line that
# opens nothing new, continues no paragraph's containers and would go on a paragraph is a lazy line of it.
# Whitespace in structure is space and tab (text_rules._MD_SPACE); a tab runs to the next stop of four columns.
MARKER = text_rules._LIST_MARKER


class _Cursor:
    """A place in a line: the index of the next character, its column, and the columns of a tab already
    passed that are still to be read as spaces."""
    def __init__(self, line): self.line, self.at, self.col, self.spare = line, 0, 0, 0

    def indent(self):
        n, col = self.spare, self.col + self.spare
        for c in self.line[self.at:]:
            if c == ' ': n += 1; col += 1
            elif c == '\t': step = 4 - col % 4; n += step; col += step
            else: break
        return n

    def take(self, n):
        """Read n columns of whitespace."""
        used = min(n, self.spare); self.spare -= used; self.col += used; n -= used
        while n > 0 and self.at < len(self.line) and self.line[self.at] in text_rules._MD_SPACE:
            step = 1 if self.line[self.at] == ' ' else 4 - self.col % 4
            self.at += 1
            if step > n: self.spare = step - n; self.col += n; return
            self.col += step; n -= step

    def skip_indent(self): self.take(self.indent())

    def first(self):
        """The index of the line's first character after its indentation."""
        k = self.at
        while k < len(self.line) and self.line[k] in text_rules._MD_SPACE: k += 1
        return k

    def blank(self): return self.first() == len(self.line)

    def mark(self, width):
        """Read a marker `width` characters long at the first character after the indentation."""
        self.skip_indent(); self.at += width; self.col += width; self.spare = 0

    def quote(self):
        """Read a block quote marker here if there is one, and the space after it that belongs to it."""
        if self.indent() > 3 or not self.line.startswith(text_rules._QUOTE_MARKER, self.first()): return False
        self.mark(len(text_rules._QUOTE_MARKER))
        if self.at < len(self.line) and self.line[self.at] in text_rules._MD_SPACE: self.take(1)
        return True


class _Block:
    """An open block: its kind, its number, and what it needs to go on."""
    def __init__(self, kind, number, **data):
        self.kind, self.number, self.lines, self.filled, self.tried, self.lazy = kind, number, [], False, False, {}
        self.__dict__.update(data)


WORDS = {k: tuple(v.split()) for k, v in text_rules._NAMING_WORDS}   # its word lists, written in text_rules.py
CONTAINERS = WORDS['CONTAINERS']
BOM = '\ufeff'
CODE_KINDS = WORDS['CODE_KINDS']   # the kinds of line scan() reads as code
TABLE_KINDS = WORDS['TABLE_KINDS']
UNNAMED_KINDS = CODE_KINDS + TABLE_KINDS + WORDS['OTHER_UNNAMED_KINDS']   # lines no free-text name is read in


def scan(lines, labels=None, marks=None, lazy_lines=None):
    """For each line: where its text starts inside the block quotes and list items holding it, how many
    columns that text is indented, which containers hold it (each by a number), what the line is, and the
    number of the block it belongs to. A line is 'blank', 'paragraph', 'heading' (ATX), 'setext' (a setext
    heading's text) or 'underline', 'fence' (in, opening or closing a fenced code block), 'indented'
    (indented code), 'html' (in an HTML block), 'thematic', 'definition' (a link reference definition, which
    GitHub shows nothing of), or 'table_header', 'table_delimiter' or 'table_row'. The labels of the
    definitions go on `labels`, and on `marks`, for each line, the container marks read on it: each
    ('quote', start, end), or ('bullet' or 'ordered', start, end) for a list item it opens; and on `lazy_lines` the
    lazy lines, whose text keeps its leading whitespace, as cmark keeps it."""
    out, made = [], [0]
    stack = [_Block('document', 0)]

    def new(kind, **data):
        made[0] += 1
        return _Block(kind, made[0], **data)

    def resolve(block):
        """cmark's resolve_reference_link_definitions: the link reference definitions opening a paragraph's
        text become 'definition' lines. Whether text is left."""
        rows, content, ends = [k for k in block.lines if out[k][3] == code_labels.MD_KIND_PARAGRAPH], '', []
        for k in rows:
            content += lines[k][_first(lines[k], out[k][0]):] + '\n'; ends.append(len(content))
        at = 0
        while content.startswith('[', at) and (d := text_rules.reference_definition(content, at)):
            if labels is not None: labels.append(d[0])
            at = d[1]
        for k in rows[:sum(e <= at for e in ends)]: out[k][3] = code_labels.MD_KIND_DEFINITION
        block.lines = [k for k in block.lines if out[k][3] != code_labels.MD_KIND_DEFINITION]
        return bool(block.lines)

    def close(block):
        if block.kind == 'paragraph' and not getattr(block, 'resolved', False): resolve(block)
        if block.kind == 'indented':   # blank lines at the end of indented code are not code
            for n in reversed(block.lines):
                if out[n][3] != 'blank_code': break
                out[n][3] = 'blank'
        for n in block.lines:
            if out[n][3] == 'blank_code': out[n][3] = 'indented'

    def record(n, c, kind, block):
        out.append([c.at, c.indent(), tuple(b.number for b in stack if b.kind in CONTAINERS), kind, block.number])
        block.lines.append(n)

    for n, line in enumerate(lines):
        c, depth, closed = _Cursor(line), 1, False
        if n == 0 and line.startswith(BOM): c.at = len(BOM)   # a byte order mark opening the text is not read
        while depth < len(stack):   # the open blocks the line goes on in
            b = stack[depth]
            if b.kind == 'quote':
                at = c.first()
                if not c.quote(): break
                if marks is not None: marks.setdefault(n, []).append(('quote', at, at + len(text_rules._QUOTE_MARKER)))
            elif b.kind == 'item':
                if c.indent() >= b.width: c.take(b.width)
                elif c.blank() and b.filled: c.skip_indent()
                else: break
            elif b.kind == 'fence':
                if c.indent() < 4 and text_rules.fence_closes(line[c.first():], b.marks):
                    record(n, c, 'fence', b); close(stack.pop()); closed = True; break
                c.take(min(c.indent(), b.offset))
            elif b.kind == 'indented':
                if c.indent() >= 4: c.take(4)
                elif c.blank(): c.skip_indent()
                else: break
            elif b.kind == 'html':
                if b.end[0] is None and c.blank(): break
            elif b.kind == 'paragraph':
                if c.blank(): break
            elif b.kind == 'table':
                if c.blank() or not text_rules.table_cells(line[c.first():]): break
            else: break
            depth += 1
        if closed: continue
        all_matched, container, lazy = depth == len(stack), stack[depth - 1], stack[-1].kind == 'paragraph'
        opened, setext, table = [], False, False
        kind = container.kind
        while kind not in code_labels.MD_FENCE_OR_HTML_OPENERS:   # the blocks the line opens
            indent, rest = c.indent(), line[c.first():]
            indented, interrupting = indent >= 4, kind == 'paragraph'
            if not indented and kind == 'item' and opened and text_rules._TASK_ITEM.match(line):   # from the line's start, a byte order mark included, as cmark-gfm reads it
                c.at += 3; c.col += 3; c.spare = 0   # a task list item's checkbox: the rest of the line is paragraph text
                break
            if not indented and rest.startswith(text_rules._QUOTE_MARKER):
                at = c.first(); c.quote(); opened.append(new('quote')); kind = 'quote'; lazy = False   # an opened container ends laziness
                if marks is not None: marks.setdefault(n, []).append(('quote', at, at + len(text_rules._QUOTE_MARKER)))
                continue
            if not indented and text_rules._MD_ATX_OPEN.match(rest):
                opened.append(new('heading')); break
            if not indented and (fence := text_rules.fence_opening(rest)):
                opened.append(new('fence', marks=fence, offset=indent)); break
            if not indented and (html := text_rules.html_block(rest, interrupting)):
                opened.append(new('html', end=html)); break
            if not indented and interrupting and text_rules._MD_SETEXT_UNDERLINE.match(rest):
                setext = True; break
            if not indented and text_rules._MD_THEMATIC_BREAK.match(rest):
                opened.append(new('thematic')); break
            m = MARKER.match(rest) if not indented else None
            if m and not (interrupting and (not rest[m.end():].strip(text_rules._MD_SPACE)
                                            or (m.group(1)[-1] in '.)' and int(m.group(1)[:-1]) != 1))):
                lead, width, at = indent, len(m.group(1)), c.first()
                c.mark(width)
                gap = c.indent() if rest[m.end():].strip(text_rules._MD_SPACE) else 0
                pad = gap if 1 <= gap <= 4 else 1
                c.take(min(gap, pad))
                opened.append(new('item', width=lead + width + pad)); kind = 'item'; lazy = False
                if marks is not None: marks.setdefault(n, []).append(('ordered' if m.group(1)[-1] in '.)' else 'bullet', at, at + width))
                continue
            if indented and not lazy and not c.blank():
                c.take(4); opened.append(new('indented')); break
            if not indented and interrupting and not container.tried and text_rules._TABLE_DELIMITER_ROW.match(rest):
                last = container.lines[-1]   # a lazy line keeps its indentation, a tab's unread columns as spaces
                head = text_rules.table_cells(' ' * container.lazy[last] + lines[last][out[last][0]:] if last in container.lazy
                                              else lines[last][_first(lines[last], out[last][0]):])
                if head and len(head) == len(text_rules.table_cells(rest)): table = True
                else: container.tried = True   # cmark-gfm tries a paragraph for a table header once
            break
        if not opened and not setext and not table and not all_matched and not c.blank() and stack[-1].kind == 'paragraph':
            record(n, c, 'paragraph', stack[-1]); stack[-1].lazy[n] = c.spare   # a lazy line
            if lazy_lines is not None: lazy_lines.add(n)
            continue
        for b in reversed(stack[depth:]): close(b)
        del stack[depth:]
        if setext and not resolve(container):   # only definitions: the underline is the paragraph's text
            record(n, c, 'paragraph', container); continue
        if setext:   # the paragraph is a setext heading's text, and this line its underline
            for k in container.lines: out[k][3] = 'setext'
            container.resolved = True; record(n, c, 'underline', container); close(stack.pop()); continue
        if table:   # the paragraph's last line heads a table, and this line is its delimiter row
            head, grid = container.lines.pop(), new('table')
            out[head][3], out[head][4] = 'table_header', grid.number; grid.lines.append(head)
            container.resolved = True   # the table takes the paragraph's last line before its definitions are read
            close(stack.pop()); stack[-1].filled = True; stack.append(grid); record(n, c, 'table_delimiter', grid); continue
        if opened and stack[-1].kind in WORDS['ENDED_BLOCK_KINDS']: close(stack.pop())   # a new block ends them
        for b in opened:
            stack[-1].filled = True; stack.append(b)
        tip = stack[-1]
        if tip.kind in code_labels.MD_HEADING_OR_THEMATIC:
            record(n, c, tip.kind, tip); close(stack.pop())
        elif tip.kind == 'fence':
            record(n, c, 'fence', tip)
        elif tip.kind == 'indented':
            record(n, c, 'blank_code' if c.blank() else 'indented', tip)
        elif tip.kind == 'html':
            record(n, c, 'html', tip)
            if text_rules.html_block_ends(tip.end, line[c.first():]): close(stack.pop())
        elif tip.kind in WORDS['ENDED_BLOCK_KINDS']:
            record(n, c, 'table_row' if tip.kind == 'table' else 'paragraph', tip)
        elif c.blank():
            out.append([c.at, c.indent(), tuple(b.number for b in stack if b.kind in CONTAINERS), 'blank', 0])
        else:
            tip.filled = True; para = new('paragraph'); stack.append(para); record(n, c, 'paragraph', para)
    for b in reversed(stack[1:]): close(b)
    return [tuple(r) for r in out]


def _first(line, at):
    """The index of `line`'s first character from `at` that is no space or tab."""
    while at < len(line) and line[at] in text_rules._MD_SPACE: at += 1
    return at


@lru_cache(maxsize=4)
def reading(text):
    """scan() of `text`'s lines, split at \\n, and the normalised labels of its link reference definitions: read
    once per document by every part of the check."""
    labels, marks, lazy = [], {}, set()
    lines = tuple(scan(text.split('\n'), labels, marks, lazy))
    return lines, frozenset(x for x in map(text_rules.normal_label, labels) if x), {n: tuple(v) for n, v in marks.items()}, frozenset(lazy)


def scan_text(text):
    """scan() of `text`'s lines, split at \\n."""
    return reading(text)[0]


# ---------- the names Markdown structure states, read from the scan ----------
LABELS = dict(text_rules._LABEL_PATTERNS)
NOTE, COLON_LINE = re.compile(digits(LABELS['NOTE']), re.I), re.compile(digits(LABELS['COLON_LINE']))


class Block:
    """One paragraph, heading or table cell as the scan reads it: its lines (`rows`), its inline Markdown
    (`source`, the text of each line after its containers and indentation, joined by \\n), where each source
    character sits in the document (`at`), and what GitHub shows of it (`shown`, an Inline)."""
    def __init__(self, kind, rows, pieces, refs, table=False):
        self.kind, self.rows = kind, rows
        self.source = '\n'.join(p for p, _ in pieces)
        self.at, self.starts = [], []
        for piece, base in pieces:
            self.starts.append(len(self.at))
            self.at.extend(range(base, base + len(piece))); self.at.append(base + len(piece))
        self.shown = inline(self.source, refs, table)

    def place(self, lo, hi):
        """The document range of the source range [lo, hi)."""
        return self.at[lo], self.at[hi - 1] + 1 if hi > lo else self.at[lo]

    def row_of(self, k):
        return max(j for j, s in enumerate(self.starts) if s <= k)

    def text_start(self, j):
        """Where row j's text starts: its first character that is no space or tab."""
        k = self.starts[j]
        while k < len(self.source) and self.source[k] in text_rules._MD_SPACE: k += 1
        return k


@lru_cache(maxsize=4)
def blocks(text):
    """The document's paragraphs, headings and table cells, each a Block, in order."""
    lines, (read, refs, _, lazy) = text.split('\n'), reading(text)
    starts = [0]
    for line in lines: starts.append(starts[-1] + len(line) + 1)
    # a line's text from its first character that is no space or tab; a lazy line's with its leading whitespace
    piece = lambda n: (lines[n][(k := read[n][0] if n in lazy else _first(lines[n], read[n][0])):], starts[n] + k)
    out, n = [], 0
    while n < len(lines):
        kind, number = read[n][3], read[n][4]
        if kind in code_labels.MD_PARAGRAPH_OR_SETEXT:
            rows = [n]
            while n + 1 < len(lines) and read[n + 1][3] == kind and read[n + 1][4] == number: n += 1; rows.append(n)
            pieces = [piece(k) for k in rows]
            if kind == 'setext':   # a heading's text has no space at its end
                last, base = pieces[-1]; pieces[-1] = (last.rstrip(text_rules._MD_SPACE), base)
            out.append(Block('heading' if kind == 'setext' else 'paragraph', rows, pieces, refs))
        elif kind == 'heading':
            line, first = lines[n], _first(lines[n], read[n][0])
            m = ATX.match(line, first)
            if m and m.group(1) is not None:
                out.append(Block('heading', [n], [(m.group(1), starts[n] + m.start(1))], refs))
        elif kind in ('table_header', 'table_row'):
            first = _first(lines[n], read[n][0])
            for i, (c, d) in enumerate(text_rules.table_cells(lines[n][first:])):
                if kind == 'table_row' and i: break
                if c < d:
                    b = Block('table header' if kind == 'table_header' else 'table cell', [n], [(lines[n][first + c:first + d], starts[n] + first + c)], refs, table=True)
                    b.first_column = i == 0; out.append(b)
        n += 1
    return tuple(out)


@lru_cache(maxsize=4)
def bold_lines(text):
    """The lines, by number, that are all bold as the scan and the inline reader read them: a paragraph or
    setext heading line whose text, space and tab aside, is one strong run from its first character to its last."""
    out = set()
    for b in blocks(text):
        if b.kind not in code_labels.MD_PARAGRAPH_OR_HEADING or len(b.starts) != len(b.rows): continue
        for j, n in enumerate(b.rows):
            k = b.text_start(j); end = b.starts[j + 1] - 1 if j + 1 < len(b.starts) else len(b.source)
            while end > k and b.source[end - 1] in text_rules._MD_SPACE: end -= 1
            if any(m[0] == code_labels.MD_KIND_STRONG and m[1][0] == k and m[2][1] == end for m in b.shown.matches): out.add(n)
    return frozenset(out)


def _lead(b, k):
    """The strong run opening the line that starts at source offset k, inside any emphasis opening there too."""
    while True:
        m = next((x for x in b.shown.matches if x[1][0] == k), None)
        if m is None or m[0] == code_labels.MD_KIND_STRONG: return m
        k = m[1][1]


def _ends_line(b, row, k):
    """Whether nothing but space and tab follows source offset k on its line of block b: a colon line's colon
    ends its line as written, as the check has always read it."""
    end = b.starts[row + 1] - 1 if row + 1 < len(b.starts) else len(b.source)
    return not b.source[k:end].strip(text_rules._MD_SPACE)


@lru_cache(maxsize=4)
def names(text):
    """The names Markdown structure states in `text`, each with its kind, its range and what GitHub shows of it
    (`scored`): every heading; a table's header cells and the first cell of each row; and in a paragraph, a
    line that opens with a strong run (its text, a colon at its end left off), a note-type marker before
    content, or a whole line ending in a colon as written (its text before the colon) that no bracket left open
    above it holds. A note or a colon line is read only where what GitHub shows of the line comes from that line alone,
    so no name holds or cuts a code span or a link over a line end."""
    out = []
    for b in blocks(text):
        shown = b.shown
        if b.kind != 'paragraph':
            out.append(dict(kind=b.kind, start=b.at[0], end=b.place(0, len(b.source))[1], scored=strip(shown.text), first_column=getattr(b, 'first_column', None)))
            continue
        lines, at = [], 0
        for line in shown.text.split('\n'): lines.append((at, at + len(line))); at += len(line) + 1
        whole = {}
        for va, vz in lines:   # a line GitHub shows, by the source line it comes from alone
            if va == vz: continue
            lo, hi = shown.source(va, vz)
            if b.row_of(lo) == b.row_of(hi - 1) and lo == b.text_start(b.row_of(lo)): whole[b.row_of(lo)] = (va, vz)
        code = [k for k, (x, y) in enumerate(shown.spans) if any(a <= x and y <= z for a, z in shown.code)]
        depth, open_at = 0, {}   # a bracket opened in the text above a line and not closed, outside code
        for k, ch in enumerate(shown.text):
            if ch == '\n': open_at[k + 1] = depth
            elif k not in code and ch in '([': depth += 1
            elif k not in code and ch in ')]': depth = max(0, depth - 1)
        for j in range(len(b.starts)):
            m = _lead(b, b.text_start(j))
            if m is not None:
                lo, hi = m[1][1], m[2][0]
                kept = [k for k, (x, y) in enumerate(shown.spans) if lo <= x and y <= hi]
                while kept and shown.text[kept[-1]] == ':': kept.pop()
                if not kept: continue
                if len(kept) < len([k for k, (x, y) in enumerate(shown.spans) if lo <= x and y <= hi]):
                    hi = shown.source(kept[0], kept[-1] + 1)[1]
                a, z = b.place(lo, hi)
                out.append(dict(kind='label', start=a, end=z, scored=strip(''.join(shown.text[k] for k in kept)), first_column=None))
                continue
            if j not in whole: continue
            va, vz = whole[j]
            line = shown.text[va:vz]
            g = NOTE.match(line) or (COLON_LINE.fullmatch(line) if not open_at.get(va) and _ends_line(b, j, shown.spans[vz - 1][1]) else None)
            if g is None or g.end(1) == g.start(1): continue
            a, z = b.place(*shown.source(va + g.start(1), va + g.end(1)))
            out.append(dict(kind='label', start=a, end=z, scored=strip(line[g.start(1):g.end(1)]), first_column=None))
    return tuple(out)


def visible(text, start, end):
    """What GitHub shows of text[start:end]: the paragraph or heading text in it, without its Markdown."""
    shown = []
    for b in blocks(text):
        if b.at[-1] < start or b.at[0] >= end: continue
        shown.append(''.join(ch for ch, (x, y) in zip(b.shown.text, b.shown.spans) if y > x and start <= b.at[x] and b.at[y - 1] < end
                             or ch == '\n' and start <= b.at[x] < end))
    return '\n'.join(shown)


# ---------- inline reading (https://github.github.com/gfm/#inlines), as cmark-gfm reads it ----------
PUNCTUATION = frozenset(chr(c) for a, n in text_rules._MARKDOWN_PUNCTUATION_RUNS for c in range(a, a + n))
ENTITIES = dict(text_rules._HTML_ENTITIES)


def _entity(m):
    """The text an entity or numeric character reference shows."""
    if m.group(3) is not None: return ENTITIES.get(m.group(3), m.group())
    code = int(m.group(1), 16) if m.group(1) is not None else int(m.group(2))
    return chr(code) if 0 < code <= 0x10FFFF and not 0xD800 <= code < 0xE000 else '�'


def _domain(s, at, short):
    """cmark-gfm's check_domain: how far from `at` a host name runs, or 0 when there is none; it needs a
    period unless `short`, and no "_" in its last two parts."""
    np = u1 = u2 = 0; i = 1; size = len(s) - at
    while i < size - 1:
        if s[at + i] == '\\' and i < size - 2: i += 1
        ch = s[at + i]
        if ch == '_': u2 += 1
        elif ch == '.': u1, u2 = u2, 0; np += 1
        elif ch in text_rules._CMARK_ISSPACE or ch in PUNCTUATION and ch != '-': break
        i += 1
    if u1 or u2: return 0
    return i if short or np else 0


def _autolink_end(s, start, end):
    """cmark-gfm's autolink_delim: where an extended autolink running from `start` to `end` stops, its trailing
    punctuation, an entity at its end and an unbalanced ")" left out."""
    lt = s.find('<', start, end)
    if lt >= 0: end = lt
    while end > start:
        last = s[end - 1]
        if last in text_rules._AUTOLINK_TRAILING: end -= 1
        elif last == ';':
            k = end - 2
            while k > start and s[k].isascii() and s[k].isalpha(): k -= 1
            end = k if k < end - 2 and s[k] == '&' else end - 1
        elif last == ')':
            if s.count(')', start, end) <= s.count('(', start, end): break
            end -= 1
        else: break
    return end


def _extended_autolink(s, i, nodes):
    """An extended autolink (https://github.github.com/gfm/#autolinks-extension-) at s[i]: (start, end), or
    None. A "www." one starts after a space, "*", "_", "~" or "("; a URL one at the ":" after "http", "https"
    or "ftp", whose letters are taken back off the text before it."""
    if s.startswith('www.', i) and (i == 0 or s[i - 1] in text_rules._CMARK_ISSPACE or s[i - 1] in '*_~('):
        end = _domain(s, i, False)
        if not end: return None
        end += i
        while end < len(s) and s[end] not in text_rules._CMARK_ISSPACE and s[end] != '<': end += 1
        end = _autolink_end(s, i, end)
        return (i, end) if end > i else None
    if s[i] == ':' and s.startswith('//', i + 1):
        k = i
        while k > 0 and s[k - 1].isascii() and s[k - 1].isalpha() and len(nodes) >= i - k + 1 and isinstance(nodes[-(i - k + 1)], tuple) and nodes[-(i - k + 1)][0] == s[k - 1]: k -= 1
        if s[k:i].lower() not in WORDS['AUTOLINK_SCHEMES']: return None
        width = _domain(s, i + 3, True)
        if not width: return None
        end = i + 3 + width
        while end < len(s) and s[end] not in text_rules._CMARK_ISSPACE and s[end] != '<': end += 1
        end = _autolink_end(s, k, end)
        return (k, end) if end > i + 3 else None
    return None


class Inline:
    """What GitHub shows for one block's inline Markdown: `text`, and for each of its characters, the source
    range it comes from (`spans`); the emphasis, strong and strikethrough `matches`, each (kind, opening marks,
    closing marks) as source ranges; the `code` spans; and the `extents` of every inline node (code span,
    autolink, raw HTML, link, image, emphasis), so a name can be widened to whole nodes."""
    def __init__(self, text, spans, matches, code, extents):
        self.text, self.spans, self.matches, self.code, self.extents = text, spans, matches, code, extents

    def source(self, a, z):
        """The source range of text[a:z], widened to the whole of every inline node it cuts."""
        lo, hi = self.spans[a][0], self.spans[z - 1][1]
        moved = True
        while moved:
            moved = False
            for x, y in self.extents:
                if x < hi and lo < y and not (lo <= x and y <= hi):
                    lo, hi, moved = min(lo, x), max(hi, y), True
        return lo, hi


def inline(source, refs=frozenset(), table=False):
    """Read `source`, the inline Markdown of one block, as cmark-gfm reads it (https://github.github.com/gfm/#inlines):
    a backslash before ASCII punctuation shows the punctuation and before a line end breaks the line; a run of
    backticks with a closing run as long is a code span, its line ends shown as spaces; an autolink shows its
    address; raw HTML shows nothing; an entity shows its character; runs of "*" and "_" pair as emphasis, and
    runs of one or two "~" as strikethrough, by the characters either side of them (#left-flanking-delimiter-run),
    and their marks go; a link, inline or by a reference to one of `refs` (normalised labels), shows its text,
    and an image nothing (#links, #images). Spaces at a line's ends go. In a table cell "\\|" is "|" first
    (#tables-extension)."""
    if table:
        s, origin, k = [], [], 0
        while k < len(source):
            if source.startswith('\\|', k): s.append('|'); origin.append(k); k += 2
            else: s.append(source[k]); origin.append(k); k += 1
        s = ''.join(s); origin.append(len(source))
    else:
        s, origin = source, None
    nodes, delims, brackets, matches, code, extents, i = [], [], [], [], [], [], 0   # nodes: (text, spans), or a run of marks

    def space(k): return k < 0 or k >= len(s) or s[k] in text_rules._MARKDOWN_SPACE
    def punct(k): return 0 <= k < len(s) and s[k] in PUNCTUATION
    def flanking_punct(k): return punct(k) and s[k] not in text_rules._FLANKING_NOT_PUNCTUATION
    def text(t, a, z): nodes.append((t, [(a, z)] * len(t)))

    def pair(bottom):
        """Pair the runs of delims[bottom:] as the renderer does, recording each pair's marks."""
        floor, k = {}, bottom
        while k < len(delims):
            closer = delims[k]
            if not closer['close']: k += 1; continue
            key, found = (closer['c'], closer['orig'] % 3), None   # cmark-gfm bounds the search by mark and length alone
            for j in range(k - 1, bottom - 1, -1):
                o = delims[j]
                if o['at'] <= floor.get(key, -1): break
                if o['c'] != closer['c'] or not o['open']: continue
                if closer['c'] == '~':
                    if o['n'] == closer['n']: found = j; break
                    continue
                if not ((o['close'] or closer['open']) and closer['orig'] % 3 and (o['orig'] + closer['orig']) % 3 == 0):
                    found = j; break
            if found is None:
                floor[key] = delims[k - 1]['at'] if k > bottom else -1
                if not closer['open']: del delims[k]
                else: k += 1
                continue
            o = delims[found]
            use = closer['n'] if closer['c'] == '~' else 2 if o['n'] >= 2 and closer['n'] >= 2 else 1
            oa = o['pos'] + o['orig'] - o['right'] - use; ca = closer['pos'] + closer['left']
            matches.append(('del' if closer['c'] == '~' else 'strong' if use == 2 else 'em', (oa, oa + use), (ca, ca + use)))
            extents.append((oa, ca + use))
            o['n'] -= use; closer['n'] -= use; o['right'] += use; closer['left'] += use
            del delims[found + 1:k]; k = found + 1
            if not o['n']: del delims[found]; k -= 1
            if not closer['n']: del delims[k]
        del delims[bottom:]

    while i < len(s):
        c = s[i]
        if c == '\\' and i + 1 < len(s) and s[i + 1] in text_rules._ASCII_PUNCTUATION:
            text(s[i + 1], i, i + 2); i += 2; continue
        if c == '\\' and s[i + 1:i + 2] == '\n':   # a hard line break
            text('\n', i, i + 2); i += 2
            while i < len(s) and s[i] in text_rules._MD_SPACE: i += 1
            continue
        if c in 'w:' and not any(b['active'] for b in brackets) and (link := _extended_autolink(s, i, nodes)):   # its text as written, outside a link's text
            del nodes[len(nodes) - (i - link[0]):]
            nodes.append((s[link[0]:link[1]], [(k, k + 1) for k in range(*link)])); extents.append(link); i = link[1]; continue
        if c == '`':
            j = i
            while j < len(s) and s[j] == '`': j += 1
            if span := text_rules._CODE_SPAN.match(s, i):
                a, z = span.start(2), span.end(2)
                if z - a >= 2 and s[a] in ' \n' and s[z - 1] in ' \n' and s[a:z].replace('\n', ' ').strip(' '): a, z = a + 1, z - 1
                nodes.append((s[a:z].replace('\n', ' '), [(k, k + 1) for k in range(a, z)]))
                code.append(span.span()); extents.append(span.span()); i = span.end(); continue
            text(s[i:j], i, j); i = j; continue   # a run with no closing run as long shows as written
        if c == '<' and (link := text_rules._AUTOLINK.match(s, i)):
            nodes.append((link.group()[1:-1], [(k, k + 1) for k in range(i + 1, link.end() - 1)])); extents.append(link.span()); i = link.end(); continue
        if c == '<' and (tag := text_rules._INLINE_HTML.match(s, i)):
            nodes.append(('', [])); extents.append(tag.span()); i = tag.end(); continue   # it shows nothing, and keeps the space before it
        if c == '&' and (ref := text_rules._ENTITY.match(s, i)):
            text(_entity(ref), i, ref.end()); i = ref.end(); continue
        if c in '*_~':
            j = i
            while j < len(s) and s[j] == c: j += 1
            left = not space(j) and (not flanking_punct(j) or space(i - 1) or flanking_punct(i - 1))
            right = not space(i - 1) and (not flanking_punct(i - 1) or space(j) or flanking_punct(j))
            run = {'c': c, 'n': j - i, 'orig': j - i, 'left': 0, 'right': 0, 'pos': i, 'at': len(nodes),
                   'open': left and (c != '_' or not right or punct(i - 1)),
                   'close': right and (c != '_' or not left or punct(j))}
            if c == '~' and run['n'] > 2: run['open'] = run['close'] = False   # strikethrough takes one or two
            nodes.append(run)
            if run['open'] or run['close']: delims.append(run)
            i = j; continue
        if c == '[' or (c == '!' and s[i + 1:i + 2] == '['):
            k = 2 if c == '!' else 1
            if brackets: brackets[-1]['after'] = True   # a bracket opened inside another's text
            brackets.append({'delims': len(delims), 'image': c == '!', 'active': True, 'node': len(nodes), 'pos': i, 'after': False})
            text(s[i:i + k], i, i + k); i += k; continue
        if c == ']' and brackets:
            b = brackets.pop()
            end = _link_end(s, i, b, refs) if b['active'] else None
            if end is not None:   # a link shows its text, an image nothing
                pair(b['delims'])
                if b['image']: nodes[b['node']:] = [('', [])]   # it shows nothing, and keeps the space before it
                else:
                    for x in brackets:
                        if not x['image']: x['active'] = False
                    nodes[b['node']] = ('', [])
                extents.append((b['pos'], end)); i = end; continue
        if c == '\n':   # a line end: spaces either side of it go
            while nodes and isinstance(nodes[-1], tuple) and len(nodes[-1][0]) == 1 and nodes[-1][0] in text_rules._MD_SPACE: nodes.pop()
            text('\n', i, i + 1); i += 1
            while i < len(s) and s[i] in text_rules._MD_SPACE: i += 1
            continue
        text(c, i, i + 1); i += 1
    while nodes and isinstance(nodes[-1], tuple) and len(nodes[-1][0]) == 1 and nodes[-1][0] in text_rules._MD_SPACE: nodes.pop()   # nor at the end
    pair(0)
    out, spans = [], []
    for x in nodes:
        if isinstance(x, tuple): out.append(x[0]); spans.extend(x[1]); continue
        left, right = x['pos'] + x['left'], x['pos'] + x['orig'] - x['right']   # the marks no pair used
        out.append(x['c'] * (right - left)); spans.extend((k, k + 1) for k in range(left, right))
    if origin is not None:
        back = lambda k: origin[k] if k < len(origin) else len(source)
        spans = [(back(a), back(z - 1) + (2 if source.startswith('\\|', back(z - 1)) else 1)) for a, z in spans]
        matches = [(k, (back(a), back(b)), (back(c), back(d))) for k, (a, b), (c, d) in matches]
        code = [(back(a), back(z)) for a, z in code]; extents = [(back(a), back(z)) for a, z in extents]
    return Inline(''.join(out), spans, matches, code, extents)


def _link_end(s, i, bracket, refs):
    """Where the link or image whose text closes with the "]" at s[i] ends, or None: an inline link, or a full,
    collapsed or shortcut reference to one of `refs` (https://github.github.com/gfm/#links)."""
    end = text_rules.inline_link(s, i + 1)
    if end is not None: return end
    label_end = text_rules.link_label(s, i + 1)
    label = s[i + 2:label_end - 1] if label_end is not None else None
    if (label is None or not label.strip(text_rules._CMARK_ISSPACE)) and not bracket['after']:
        label, label_end = s[bracket['pos'] + (2 if bracket['image'] else 1):i], label_end if label is not None else i + 1
    if label is None: return None
    return label_end if text_rules.normal_label(label) in refs and text_rules.normal_label(label) else None


# A word: letters, numbers and "_", with the digits of DIGIT_RUNS whatever Python's Unicode tables hold.
WORD = re.compile(rf"(?:\w|{DIGIT})+(?:'(?:\w|{DIGIT})+)?", re.UNICODE)   # the check reads the folded draft, where an apostrophe is ' (PD-398)
ATX = text_rules._ATX_HEADING
BULLET = re.compile(digits(text_rules._NAME_BULLET.pattern))
TYPOGRAPHIC_BULLET = re.compile(r'[ \t]*[' + text_rules._TYPOGRAPHIC_BULLETS + r'‒–][ \t]+')   # a bullet that is no Markdown: prose, as fitted
BULLET_SIGN = re.compile('[' + text_rules._TYPOGRAPHIC_BULLETS + '][ \t]+')   # a bullet sign typed into running text
SEG = {k: re.compile(digits(v)) for k, v in text_rules._SEGMENT_PATTERNS}   # the segmenter's patterns, written in text_rules.py
TAGGER = PerceptronTagger()


def norm(text):
    return ' '.join(w for w in re.split(f'{SPACE}+', strip(text)) if w).casefold()   # whitespace as SPACE_RUNS reads it


def fitted_headings(raw):
    """A cue for the selector, not block structure: in `raw`, a run of paragraph lines as written, the prose
    lines the selector was fitted on as headings of their own. Before GitHub's reading, a line end GitHub does
    not read (U+2028, U+0085 and the rest of text_rules._PROSE_LINE_BREAKS) ended a line, and a line that then
    opened with "#" marks and a heading's text, inside any quote marks, began a block. Each is (where the line
    starts, where its first "#" is, where its heading text starts, whether quote marks open it)."""
    out = []
    for m in text_rules._PROSE_LINE.finditer(raw):
        k = m.start()
        if not k or raw[k - 1] in text_rules._LINE_BREAKS: continue
        line, at = m.group(), 0
        while line.startswith(text_rules._QUOTE_MARKER, _first(line, at)): at = _first(line, at) + len(text_rules._QUOTE_MARKER)
        h = ATX.match(line[at:].rstrip(text_rules._PROSE_LINE_BREAKS))
        if h and h.group(1) is not None: out.append((k, k + at + line[at:].index('#'), k + at + h.start(1), at > 0))
    return out


class _Fitted:
    """The Markdown facts segment() reads from the scan, in document offsets: the emphasis pairs and code spans
    (`pairs`, each (opening start, opening end, closing start, closing end, kind)), the marks of either around
    a whole range (`wrap`), the characters of their marks (`hidden`), the quote mark or bullet a line opens
    with and the space after it (`lead`), and the first container mark of each line (`first_mark`)."""
    def __init__(self, text):
        read, _, marks, _ = reading(text)
        self.pairs = []
        for b in blocks(text):
            if b.kind != 'paragraph': continue
            for kind, (oa, ob), (ca, cb) in b.shown.matches:
                (x, y), (u, v) = b.place(oa, ob), b.place(ca, cb)
                self.pairs.append((x, y, u, v, kind))
            for x, y in b.shown.code:
                a, z = b.place(x, y)
                n = 0
                while a + n < z and text[a + n] == '`': n += 1
                self.pairs.append((a, a + n, z - n, z, 'code'))
        self.wrap = {(a, d): (b, c) for a, b, c, d, k in self.pairs if k != code_labels.MD_KIND_DEL}
        self.hidden = [(a, b, c, d) for a, b, c, d, k in self.pairs if k != code_labels.MD_KIND_DEL]
        self.code = [(a, d) for a, b, c, d, k in self.pairs if k == code_labels.MD_KIND_CODE]
        self.content = [(b, c) for a, b, c, d, k in self.pairs if k == code_labels.MD_KIND_CODE]
        self.strong = [(a, b, c, d) for a, b, c, d, k in self.pairs if k == code_labels.MD_KIND_STRONG]
        starts = [0]
        for line in text.split('\n'): starts.append(starts[-1] + len(line) + 1)
        self.lead, self.first_mark = {}, {}
        for n, ms in marks.items():
            self.first_mark[starts[n]] = ms[0][0]
            for kind, a, z in ms:
                a, z = starts[n] + a, starts[n] + z
                if kind == 'ordered' or kind == 'bullet' and (z >= len(text) or text[z] not in ' \t'): continue
                while z < len(text) and text[z] in ' \t': z += 1
                self.lead[a] = z
        self.heading = {}

    def shown(self, text, start, end):
        """text[start:end] without the marks of the emphasis and code spans wholly inside it."""
        drop = set()
        for a, b, c, d in self.hidden:
            if start <= a and d <= end: drop.update(range(a, b)); drop.update(range(c, d))
        return ''.join(text[k] for k in range(start, end) if k not in drop) if drop else text[start:end]


def _bounds(text, start, end, fit):
    """A candidate's range without whitespace at its ends and, at its start, the "#" marks of a fitted heading
    cue, then one quote mark or bullet the scan read there or a bullet sign typed there; then without the marks
    of emphasis or a code span around the whole of it, as the scan reads them."""
    while start < end and text[start].isspace(): start += 1
    while end > start and text[end-1].isspace(): end -= 1
    if start in fit.heading: start = fit.heading[start]
    if start in fit.lead: start = min(end, fit.lead[start])
    elif m := BULLET_SIGN.match(text, start, end): start = m.end()
    while (start, end) in fit.wrap: start, end = fit.wrap[start, end]
    while start < end and text[start].isspace(): start += 1
    while end > start and text[end-1].isspace(): end -= 1
    return start, end


def _inside(spans, p):
    return any(a <= p < b for a, b in spans)


def _open_depth(s, a, z, spans):
    """Brackets opened and not closed in s[a:z], outside code."""
    d = 0
    for i in range(a, z):
        if _inside(spans, i): continue
        d += (s[i] in '([') - (s[i] in ')]')
    return d


def _separator(line, local, spans):
    for m in SEG['FIELD_SEPARATOR'].finditer(line[local:]):
        p = local + m.start() + (m.group()[0] != ':')   # the ':' or the '='
        if not _inside(spans, p) and _open_depth(line, local, p, spans) == 0: return m   # neither inside a bracket nor past one it started in
    return None


def lines_of(text):
    """`text`'s lines, each with its line ending, as text_rules._SOURCE_LINE reads them."""
    return [m.group() for m in text_rules._SOURCE_LINE.finditer(text) if m.group()]


def segment(text):
    """Exhaustive free-text alternatives, each with its range in `text`. They are read in the source text of each
    run of paragraph lines, as the selector was fitted on it, and every Markdown fact comes from the scan
    (naming.reading and naming.blocks): which lines are paragraph text; the strong runs ('bold'); the emphasis
    and code spans, whose marks the selector does not read and which no field separator is inside, a code span
    being a 'quoted' alternative and none over a line end being in any alternative; the quote mark or bullet a
    candidate opens with; and the lines that open a list item ('list'). Prose is read as the selector was fitted:
    its lines broken at Python's line ends (text_rules._PROSE_LINE), and a line with a bullet or number typed at
    its start where the scan reads no container mark being a 'list' line."""
    lines = text.split('\n')
    read = scan_text(text)
    fit = _Fitted(text)
    offsets = [0]
    for line in lines: offsets.append(offsets[-1] + len(line) + 1)
    kind_of = lambda i: read[i][3]
    # The blocks the scan reads. Code, tables and HTML are never names; a heading is one block; paragraph text
    # runs over consecutive paragraph lines, as the selector was fitted, and a thematic break is a block of its
    # own read as paragraph text, as when it was fitted.
    blocks_=[]; i=0
    while i<len(lines):
        k=kind_of(i)
        if k in code_labels.MD_BLANK_OR_DEFINITION: i+=1; continue
        begin=i
        if k in CODE_KINDS or k==code_labels.MD_KIND_HTML:
            while i<len(lines) and (kind_of(i) in CODE_KINDS or kind_of(i)==code_labels.MD_KIND_HTML): i+=1
            kind='code'
        elif k in TABLE_KINDS:
            while i<len(lines) and kind_of(i) in TABLE_KINDS: i+=1
            kind='table'
        elif k==code_labels.MD_KIND_HEADING: i+=1; kind='heading'
        elif k in code_labels.MD_SETEXT_OR_UNDERLINE:
            while i<len(lines) and kind_of(i) in code_labels.MD_SETEXT_OR_UNDERLINE and read[i][4]==read[begin][4]: i+=1
            kind='heading'
        elif k==code_labels.MD_KIND_THEMATIC: i+=1; kind='paragraph'
        else:
            while i<len(lines) and kind_of(i)==code_labels.MD_KIND_PARAGRAPH: i+=1
            kind='paragraph'
        end=min(offsets[i],len(text))
        blocks_.append(dict(start=offsets[begin],end=end,text=text[offsets[begin]:end].rstrip(),kind=kind))
    units=[]; seen={}
    # A code span that runs over a line end is code: no name holds any of it, or cuts it.
    spanned=[(a,z) for a,z in fit.code if '\n' in text[a:z]]
    def add(start,end,kind,block,**extra):
        start,end=_bounds(text,start,end,fit)
        if start>=end or any(x<end and start<y for x,y in spanned):return
        key=(start,end)
        if key in seen:
            old=seen[key]
            old.setdefault('forms',[]).append(kind)
            old.update({k:v for k,v in extra.items() if k not in old})
            return old
        u=dict(text=fit.shown(text,start,end),start=start,end=end,kind=kind,block=block,forms=[kind],**extra)
        units.append(u);seen[key]=u;return u
    for bi,b in enumerate(blocks_):
        if b['kind']!='paragraph':continue
        raw=b['text']; a=b['start']; z=a+len(raw)
        cues=fitted_headings(raw)
        for k,h,t,quoted in cues:
            if not quoted: fit.heading[a+h]=a+t
        # The paragraph alternative ends before a fitted heading cue, quoted or not.
        cut=min([z]+[a+k for k,_,_,_ in cues])
        add(a,cut,'paragraph',bi)
        prose=[(m.start(),m.group().rstrip(text_rules._PROSE_LINE_BREAKS)) for m in text_rules._PROSE_LINE.finditer(text,b['start'],b['end']) if m.group()]
        for k,(base,line) in enumerate(prose):   # the block's prose lines, as the selector was fitted
            if not line.strip():continue   # a prose line of whitespace, as Python reads it, as fitted
            mark=fit.first_mark.get(base) if base==0 or text[base-1]=='\n' else None
            listed=mark in code_labels.MD_LIST_MARKS or mark is None and TYPOGRAPHIC_BULLET.match(line) is not None   # a list item as the scan reads it, or a prose bullet
            u=add(base,base+len(line),'list' if listed else 'line',bi,line_position=k,line_count=len(prose))
            if not u:continue
            # Paired decoration is structural; a comma or numeric quantity is not.
            decoration=SEG['DECORATION'].fullmatch(line)
            if decoration:
                add(base+decoration.start(2),base+decoration.end(2),'decorated',bi)
            # A strong run can be an inline field or a paragraph. Neither is proof.
            for x,y,v,w in sorted(fit.strong):
                if base<=x and w<=base+len(line):
                    rest=text[w:base+len(line)].strip()
                    add(y,v,'bold',bi,inline=bool(rest),suffix=rest)
            # Candidate prefixes and complete suffixes preserve internal colons.
            # Segment local fields inside (), semicolon lists, slash lists, wiki syntax.
            fields={u['start']-base}; spans=[(x-base,y-base) for x,y in fit.code]   # the code spans, over line ends too
            for m in SEG['FIELD_START'].finditer(line):
                if not _inside(spans,m.start()): fields.add(m.end())
            for local in sorted(fields):
                colon=_separator(line,local,spans)
                if not colon:continue
                sep=local+colon.start(); after=local+colon.end()
                prefix=line[local:sep]
                if not prefix.strip():continue
                add(base+local,base+sep,'field',bi,separator='=' if '=' in colon.group() else ':',field_value=line[after:].strip(),inline=True)
                if colon.group().startswith(':'):
                    add(base+local,base+sep+1,'field_colon',bi,separator=':',field_value=line[after:].strip(),inline=True)
                add(base+after,u['end'],'field_value',bi,field_label=prefix.strip(),inline=True)
            # A block's complete quoted item remains intact, including periods; a code span on the line is one too.
            found=[m.span(m.lastindex) for m in SEG['QUOTED_IN_LINE'].finditer(line)]
            found+=[(x-base,y-base) for x,y in fit.content if base<=x and y<=base+len(line)]
            for x,y in sorted(found): add(base+x,base+y,'quoted',bi)
            # Ordinary sentence alternatives make punctuation evidence learnable.
            cursor=0
            for m in SEG['SENTENCE_GAP'].finditer(line):
                add(base+cursor,base+m.start(),'sentence',bi);cursor=m.end()
            if cursor: add(base+cursor,base+len(line),'sentence',bi)
        # Quotes pair across physical newlines; a closing quote at a new line
        # must not be reinterpreted as the next opening quote. A code span is one too.
        found=[(a+x,a+y) for x,y in (m.span(m.lastindex) for m in SEG['QUOTED'].finditer(raw))]
        found+=[(x,y) for x,y in fit.content if a<=x and y<=z]
        for x,y in sorted(found):
            add(x,y,'quoted',bi)
            if text[x:y].endswith(('.',',',';')): add(x,y-1,'quoted_punctuation',bi)
        # Capitalised phrase boundaries expose flattened document headings as
        # alternatives, including a title before prose on the same physical line.
        # This is not admission: ordinary sentence starts are negative examples.
        for match in SEG['CAPITAL_PHRASE'].finditer(raw):
            phrase=match.group(1)
            for word in SEG['WORD_RUN'].finditer(phrase):
                add(a+match.start(1),a+match.start(1)+word.end(),'capital_phrase',bi)
        # A field may follow an ordinary sentence or a displayed numeric rating.
        rawcode=[(x-a,y-a) for x,y in fit.code if a<=x and y<=z]
        for match in SEG['EMBEDDED_FIELD'].finditer(raw):
            s0,e0=match.start(1),match.end(1)
            while e0 is not None and (_inside(rawcode,e0) or _open_depth(raw,s0,e0,rawcode)!=0):
                nxt=re.compile(r'[:\n]').search(raw,e0+1)
                e0=nxt.start() if nxt and nxt.group()==':' else None
            if e0 is not None: add(a+s0,a+e0,'embedded_field',bi,inline=True)
        # Adjacent blocks can be a wrapped heading in extracted PDF/plain text.
        if bi+1<len(blocks_) and blocks_[bi+1]['kind']=='paragraph':
            tail=list(SEG['SENTENCE_TAIL'].finditer(raw))
            left=a+tail[-1].end() if tail else a
            nb=blocks_[bi+1]
            add(left,nb['start']+len(nb['text']),'block_pair',bi)
        # Neighbouring physical lines can jointly form one wrapped name.
        for (x,_),(y,nxt) in zip(prose,prose[1:]):
            add(x,y+len(nxt),'line_pair',bi)
    # Reference boundaries distinguish a label's separator from its wording.
    # Preserve both alternatives; the model selects rather than always stripping.
    for u in list(units):
        end=u['end']
        while end>u['start'] and text[end-1]==':':end-=1
        if end<u['end']:add(u['start'],end,'terminal_separator',u['block'])
    repeats=Counter(norm(u['text']) for u in units if u['kind'] in WORDS['REPEATED_KINDS'])
    mean=sum(len(WORD.findall(b['text'])) for b in blocks_)/max(1,len(blocks_))
    for u in units:
        bi=u['block'];b=blocks_[bi]
        u.update(previous=blocks_[bi-1] if bi else None,next=blocks_[bi+1] if bi+1<len(blocks_) else None,
            block_count=len(blocks_),block_words=len(WORD.findall(b['text'])),position=bi/max(1,len(blocks_)-1),mean_block_words=mean,
            repeat_count=repeats[norm(u['text'])],parent_text=b['text'],subunit=(u['start']>b['start'] or u['end']<b['start']+len(b['text'])))
        # Physical relationships must survive a single newline within a paragraph.
        before=text[b['start']:u['start']];after=text[u['end']:b['end']]
        u['before_text']=before;u['after_text']=after
        u['line_before']=before.rstrip(text_rules._LINE_BREAKS).split('\n')[-1] if before else ''
        u['line_after']=after.lstrip(text_rules._LINE_BREAKS).split('\n')[0] if after else ''
    return sorted(units,key=lambda u:(u['start'],u['end']))


@lru_cache(maxsize=30000)
def tags(text):
    return tuple(p for _,p in TAGGER.tag_text(text))


def features(u):
    text=u['text'];low=norm(text);words=WORD.findall(low);pos=tags(text);f={}
    def cat(k,v):f[k+'='+str(v)]=1.0
    def num(k,v):f[k]=math.log1p(max(0,v))
    cat('kind',u['kind'])
    for form in u.get('forms',[u['kind']]):cat('form',form)
    for w in set(words):cat('word',w)
    for x,y in zip(words,words[1:]):cat('bigram',x+' '+y)
    for n in (3,4):
        for i in range(max(0,len(low)-n+1)):cat('char'+str(n),low[i:i+n])
    for p in set(pos):cat('pos',p)
    for x,y in zip(pos,pos[1:]):cat('pos2',x+' '+y)
    cat('first_pos',pos[0] if pos else '');cat('last_pos',pos[-1] if pos else '')
    cat('terminal',text[-1:] if text[-1:] in '.?!:;,' else 'none')
    cat('upper_initial',text[:1].isupper());cat('inline',u.get('inline',False));cat('separator',u.get('separator',''))
    cat('context_missing',u.get('context_missing',False));cat('subunit',u.get('subunit',False))
    num('words',len(words));num('chars',len(text));num('digits',sum(is_digit(c) for c in text))
    for k in WORDS['BLOCK_FEATURES']:
        num(k,u.get(k,0))
    f['position']=u.get('position',0)
    for k in WORDS['NEIGHBOURS']:
        b=u.get(k);cat(k+'_kind',b['kind'] if b else 'absent')
        if b:
            bw=WORD.findall(norm(b['text']));num(k+'_words',len(bw));f[k+'_length_ratio']=len(words)/max(1,len(words)+len(bw))
            f[k+'_word_overlap']=len(set(words)&set(bw))/max(1,len(set(words)|set(bw)))
            cat(k+'_terminal',b['text'].rstrip()[-1:])
            for w in set(bw[:12]):cat(k+'_word',w)
    for k in WORDS['TEXT_FEATURES']:
        v=u.get(k,'');ww=WORD.findall(norm(v));num(k+'_words',len(ww));cat(k+'_present',bool(v))
        cat(k+'_first',v.lstrip()[:1]);cat(k+'_terminal',v.rstrip()[-1:])
        if k in WORDS['LINE_TEXT_FEATURES']:
            for w in set(ww[:12]):cat(k+'_word',w)
        f[k+'_length_ratio']=len(words)/max(1,len(words)+len(ww))
    return f


def select(units,probabilities,threshold=.5):
    """Keep the strongest overlapping boundary; disjoint inline labels may coexist."""
    scored=[dict(u,probability=p) for u,p in zip(units,probabilities)]
    eligible=[u for u in scored if u['probability']>=threshold]
    chosen=[]
    for u in sorted(eligible,key=lambda x:(-x['probability'],x['start'],-(x['end']-x['start']))):
        if not any(max(u['start'],v['start'])<min(u['end'],v['end']) for v in chosen):chosen.append(u)
    return sorted(chosen,key=lambda x:(x['start'],x['end']))
