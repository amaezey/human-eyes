"""Patterns and character lists that grade.py and the over-framed naming finder (over_framed_naming/)
both read, and the fence rules built on them, written once. Standard library only, so the finder can import it without loading grade.py.
grade.py imports each name, and the app build reads them through grade.py."""
import re
import sys
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import code_labels
import word_lists

_word_lists = word_lists.load_word_lists()


def _literal_alternation(items):
    # Keep spaces literal so the pattern strings exported to the app stay the same.
    return "|".join(re.escape(item).replace(r"\ ", " ") for item in items)


# A block quote marker: this character after up to three columns of indentation, and one space after it
# that belongs to the marker. _CODE_QUOTE_PREFIX reads the markers at the start of a line (PD-373);
# over-framed naming's naming.scan reads them one at a time, counting columns.
_QUOTE_MARKER = ">"
_CODE_QUOTE_PREFIX = re.compile(r"^ {0,3}" + re.escape(_QUOTE_MARKER) + r"[ \t]?(?:" + re.escape(_QUOTE_MARKER) + r"[ \t]?)*")
# A fence's marks: three or more backticks or tildes (https://github.github.com/gfm/#fenced-code-blocks).
_FENCE_MARKS = r"(`{3,}|~{3,})"
# A fence line: its marks, then the rest of the line (PD-373).
_CODE_FENCE_LINE = re.compile(r"^[ \t]*" + _FENCE_MARKS + r"([\s\S]*)$")
# A line that can close a fence: its marks and then nothing but spaces or tabs.
_CLOSING_FENCE = re.compile(r"^[ \t]*" + _FENCE_MARKS + r"[ \t]*$")


def fence_opening(rest):
    """The marks of the fence `rest` opens, or None. A backtick fence's info string holds no backtick.
    Where the line sits (its indentation and containers) is the caller's to judge."""
    m = _CODE_FENCE_LINE.match(rest)
    return m.group(1) if m and not (m.group(1)[0] == "`" and "`" in m.group(2)) else None


def fence_closes(rest, marks):
    """Whether `rest` closes the fence opened by `marks`: marks of the same character, no fewer of them."""
    m = _CLOSING_FENCE.match(rest)
    return bool(m) and m.group(1)[0] == marks[0] and len(m.group(1)) >= len(marks)


# Front matter: a document that opens with a line "---" and has a later line "---" before more text opens with
# metadata, which GitHub shows as a table and never as Markdown. Its lines end at \n here.
_FRONT_MATTER = re.compile(r"---(?:\n[\s\S]*?)?\n---\n")


def front_matter_end(text, bom=False):
    """Where the text after its front matter (_FRONT_MATTER) starts, or 0. With bom, a byte order mark may open
    the text before the first "---", as GitHub reads it; over-framed naming reads the text with its line ends as
    \n and passes bom (PD-416)."""
    m = _FRONT_MATTER.match(text, 1 if bom and text.startswith("\ufeff") else 0)
    return m.end() if m else 0


def strip_front_matter(text):
    """Remove YAML front matter (_FRONT_MATTER) from markdown fixtures before prose checks."""
    return text[front_matter_end(text):]
# GitHub's Markdown whitespace (https://github.github.com/gfm/#whitespace-character): a line's indentation,
# a blank line and the space inside block markers are spaces and tabs only. cmark's scanners also count
# vertical tab and form feed as space inside an HTML tag and in a table's cells and delimiter row.
_MD_SPACE = " \t"
_MD_TAG_SPACE = " \t\x0b\x0c"
# Block starts read at a line's first character after its indentation (https://github.github.com/gfm/#atx-headings,
# #thematic-breaks, #setext-headings), as cmark's scanners read them.
_MD_ATX_OPEN = re.compile(r"#{1,6}(?:[ \t]|$)")
_MD_THEMATIC_BREAK = re.compile(r"(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$")
_MD_SETEXT_UNDERLINE = re.compile(r"(?:=+|-+)[ \t]*$")
# What opens an HTML block (https://github.github.com/gfm/#html-blocks) at a line's first character after its
# indentation: for each of the seven kinds, what opens it, what ends it ("" when a blank line does), whether it
# may interrupt a paragraph, and whether its letters are read without regard to ASCII case. A block ends on
# the line that holds its end, the line that opens it included.
_HTML_BLOCK_TAGS = code_labels.HTML_BLOCK_TAGS
_HTML_ATTRIBUTE = r"""[ \t\x0b\x0c]+[A-Za-z_:][A-Za-z0-9_.:-]*(?:[ \t\x0b\x0c]*=[ \t\x0b\x0c]*(?:[^ \t\x0b\x0c\r\n"'=<>`\x00]+|'[^']*'|"[^"]*"))?"""
_HTML_BLOCKS = code_labels.HTML_BLOCKS
_HTML_READ = tuple((re.compile(a), re.compile(b) if b else None, bool(c), bool(f)) for a, b, c, f in _HTML_BLOCKS)
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def html_block(text, after_paragraph):
    """The HTML block that `text`, a line's text from its first character after indentation, opens: (the
    pattern that ends it, or None when a blank line does; whether that pattern ignores ASCII case), or None
    when it opens none. The seventh kind cannot interrupt a paragraph."""
    low = text.translate(_ASCII_LOWER)
    for start, end, interrupts, fold in _HTML_READ:
        if start.match(low if fold else text) and (interrupts or not after_paragraph):
            return end, fold
    return None


def html_block_ends(block, text):
    """Whether `text` holds the end of the HTML block `block`, an html_block result."""
    pattern, fold = block
    return pattern is not None and pattern.search(text.translate(_ASCII_LOWER) if fold else text) is not None


# A table's delimiter row (https://github.github.com/gfm/#tables-extension), from its first character after
# indentation: cells of hyphens with an optional colon either side, split by pipes, a pipe at either end optional.
_TABLE_DELIMITER_ROW = re.compile(r"\|?[ \t\x0b\x0c]*:?-+:?[ \t\x0b\x0c]*(?:\|[ \t\x0b\x0c]*:?-+:?[ \t\x0b\x0c]*)*\|?[ \t\x0b\x0c]*$")
# cmark's isspace: space, tab, line feed and carriage return, not vertical tab or form feed (measured on cmarkgfm
# 2025.10.22). It is what cmark trims from a table cell, what ends a link destination and an extended autolink's
# address, and the whitespace a link label is matched by.
_CMARK_ISSPACE = " \t\n\r"


def table_cells(text):
    """A table row's cells as cmark-gfm reads `text`, a line from its first character after indentation: the
    (start, end) of each cell's text, trimmed, or None when the line is no row. A pipe with a backslash right
    before it is part of a cell; a pipe at either end is a border."""
    n, cells = len(text), []
    def border(k):   # a pipe and the space after it
        if k < n and text[k] == '|':
            k += 1
            while k < n and text[k] in _MD_TAG_SPACE: k += 1
        return k
    at = border(0)
    while at < n:
        m = _TABLE_CELL_BORDER_RE.search(text, at)
        end = m.start() if m else n
        a, b = at, end
        while a < b and text[a] in _CMARK_ISSPACE: a += 1
        while b > a and text[b - 1] in _CMARK_ISSPACE: b -= 1
        cells.append((a, b))
        if not m: break
        at = border(end)
    return cells or None


# A table cell border: a pipe with no backslash before it (PD-354, PD-355), as GitHub's table scanner splits cells.
_TABLE_CELL_BORDER_RE = re.compile(r"(?<!\\)\|")

# What over-framed naming reads as a digit and as whitespace, written out so the skill and the app give
# the same answer whatever Unicode version Python or the browser carries. Each run is a first code point
# and a length. A digit is a decimal digit (Unicode category Nd) as Unicode 17.0 lists them; whitespace
# is what Python's str.isspace() accepts. The app reads them from grade.py.
DIGIT_RUNS = (
    (0x30, 10), (0x660, 10), (0x6f0, 10), (0x7c0, 10), (0x966, 10), (0x9e6, 10), (0xa66, 10),
    (0xae6, 10), (0xb66, 10), (0xbe6, 10), (0xc66, 10), (0xce6, 10), (0xd66, 10), (0xde6, 10),
    (0xe50, 10), (0xed0, 10), (0xf20, 10), (0x1040, 10), (0x1090, 10), (0x17e0, 10), (0x1810, 10),
    (0x1946, 10), (0x19d0, 10), (0x1a80, 10), (0x1a90, 10), (0x1b50, 10), (0x1bb0, 10), (0x1c40, 10),
    (0x1c50, 10), (0xa620, 10), (0xa8d0, 10), (0xa900, 10), (0xa9d0, 10), (0xa9f0, 10), (0xaa50, 10),
    (0xabf0, 10), (0xff10, 10), (0x104a0, 10), (0x10d30, 10), (0x10d40, 10), (0x11066, 10), (0x110f0, 10),
    (0x11136, 10), (0x111d0, 10), (0x112f0, 10), (0x11450, 10), (0x114d0, 10), (0x11650, 10), (0x116c0, 10),
    (0x116d0, 20), (0x11730, 10), (0x118e0, 10), (0x11950, 10), (0x11bf0, 10), (0x11c50, 10), (0x11d50, 10),
    (0x11da0, 10), (0x11de0, 10), (0x11f50, 10), (0x16130, 10), (0x16a60, 10), (0x16ac0, 10), (0x16b50, 10),
    (0x16d70, 10), (0x1ccf0, 10), (0x1d7ce, 50), (0x1e140, 10), (0x1e2f0, 10), (0x1e4f0, 10), (0x1e5f1, 10),
    (0x1e950, 10), (0x1fbf0, 10))
SPACE_RUNS = ((0x9, 5), (0x1c, 5), (0x85, 1), (0xa0, 1), (0x1680, 1), (0x2000, 11), (0x2028, 2), (0x202f, 1), (0x205f, 1), (0x3000, 1))

# Where a line ends (https://github.github.com/gfm/#line-ending): at a line feed, a carriage return, or the
# two together. Every other character, the line and paragraph separators among them, is content.
_LINE_BREAKS = "\r\n"
# One line ending, and a line with its ending (the text's last line may have none; the last match is empty).
_LINE_END = "\r\n|[" + _LINE_BREAKS + "]"
_SOURCE_LINE = re.compile("[^" + _LINE_BREAKS + "]*(?:" + _LINE_END + "|$)")
# An ATX heading (https://github.github.com/gfm/#atx-headings): up to six "#" after up to three spaces, then
# a space and its text, or nothing; a closing run of "#" goes only where a space comes before it.
_ATX_HEADING = re.compile(r" {0,3}#{1,6}(?:[ \t]+(.*?)(?:[ \t]+#+)?)?[ \t]*$")
# A list item's bullet (https://github.github.com/gfm/#list-items), and its marker: a bullet, or up to nine
# digits and "." or ")".
_LIST_BULLET = r"[-+*]"
_LIST_MARKER = re.compile(r"(" + _LIST_BULLET + r"|[0-9]{1,9}[.)])(?=[ \t]|$)")
# A task list item (cmark-gfm's tasklist extension): a list item whose marker opens its line as written, after
# space, tab, vertical tab or form feed alone, with "[ ]", "[x]" or "[X]" after more of them and one of them
# after it. Its three characters from the item's text are a checkbox, which shows no text, and the rest of the
# line is paragraph text: no block opens there. A line inside a block quote never opens one, as the extension
# reads its line from the start, nor a first line after a byte order mark.
_TASK_ITEM = re.compile(r"[ \t\x0b\x0c]*(?:" + _LIST_BULLET + r"|[0-9]{1,9}[.)])[ \t\x0b\x0c]+\[[ xX]\][ \t\x0b\x0c]")
# A bullet, including typographic ones, or a number, then a space, as over-framed naming reads them, and a
# line that opens with one.
_TYPOGRAPHIC_BULLETS = "•‣◦▪"
_NAME_BULLET_MARK = r"(?:" + _LIST_BULLET + "|[" + _TYPOGRAPHIC_BULLETS + r"‒–]|\(?\d+[.)])[ \t]+"
_NAME_BULLET = re.compile(r"^[ \t]*" + _NAME_BULLET_MARK)
# The labels over-framed naming reads in a paragraph line's text as GitHub shows it (a bold lead-in is the
# scan's strong run opening the line): a note-type marker before content (read without regard to case); a
# whole line ending in a colon.
_LABEL_PATTERNS = (
    ("NOTE", r"((?:" + "|".join(word_lists.get_alternatives(_word_lists, "note_markers")) + r"))[ \t]*[:—–-][ \t]*[^ \t]"),
    ("COLON_LINE", r"([^ \t].*?)[ \t]*:"),
)
# The characters Python's str.isdigit() accepts that are not decimal digits (superscripts, circled numbers).
_ISDIGIT_EXTRA = "\xb2\xb3\xb9\u1369\u136a\u136b\u136c\u136d\u136e\u136f\u1370\u1371\u19da\u2070\u2074\u2075\u2076\u2077\u2078\u2079\u2080\u2081\u2082\u2083\u2084\u2085\u2086\u2087\u2088\u2089\u2460\u2461\u2462\u2463\u2464\u2465\u2466\u2467\u2468\u2474\u2475\u2476\u2477\u2478\u2479\u247a\u247b\u247c\u2488\u2489\u248a\u248b\u248c\u248d\u248e\u248f\u2490\u24ea\u24f5\u24f6\u24f7\u24f8\u24f9\u24fa\u24fb\u24fc\u24fd\u24ff\u2776\u2777\u2778\u2779\u277a\u277b\u277c\u277d\u277e\u2780\u2781\u2782\u2783\u2784\u2785\u2786\u2787\u2788\u278a\u278b\u278c\u278d\u278e\u278f\u2790\u2791\u2792\U00010a40\U00010a41\U00010a42\U00010a43\U00010e60\U00010e61\U00010e62\U00010e63\U00010e64\U00010e65\U00010e66\U00010e67\U00010e68\U00011052\U00011053\U00011054\U00011055\U00011056\U00011057\U00011058\U00011059\U0001105a\U0001f100\U0001f101\U0001f102\U0001f103\U0001f104\U0001f105\U0001f106\U0001f107\U0001f108\U0001f109\U0001f10a"
# The ASCII punctuation a backslash escapes (https://github.github.com/gfm/#backslash-escapes).
_ASCII_PUNCTUATION = "!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~"
# What GitHub's renderer reads as punctuation and as whitespace beside a run of "*" or "_", which decides
# whether the run can open or close emphasis (https://github.github.com/gfm/#left-flanking-delimiter-run).
# Measured from the renderer (cmarkgfm 2025.10.22) one character at a time, so the skill and the app read the
# same characters whatever Unicode version Python or the browser carries. Each run is a first code point and
# a length. Whitespace is these characters with space, tab, line feed, form feed and carriage return.
_MARKDOWN_PUNCTUATION_RUNS = (
    (0x21, 15), (0x3a, 7), (0x5b, 6), (0x7b, 4), (0xa1, 1), (0xa7, 1), (0xab, 1), (0xb6, 2), (0xbb, 1),
    (0xbf, 1), (0x37e, 1), (0x387, 1), (0x55a, 6), (0x589, 2), (0x5be, 1), (0x5c0, 1), (0x5c3, 1), (0x5c6, 1),
    (0x5f3, 2), (0x609, 2), (0x60c, 2), (0x61b, 1), (0x61e, 2), (0x66a, 4), (0x6d4, 1), (0x700, 14), (0x7f7, 3),
    (0x830, 15), (0x85e, 1), (0x964, 2), (0x970, 1), (0xaf0, 1), (0xdf4, 1), (0xe4f, 1), (0xe5a, 2),
    (0xf04, 15), (0xf14, 1), (0xf3a, 4), (0xf85, 1), (0xfd0, 5), (0xfd9, 2), (0x104a, 6), (0x10fb, 1),
    (0x1360, 9), (0x1400, 1), (0x166d, 2), (0x169b, 2), (0x16eb, 3), (0x1735, 2), (0x17d4, 3), (0x17d8, 3),
    (0x1800, 11), (0x1944, 2), (0x1a1e, 2), (0x1aa0, 7), (0x1aa8, 6), (0x1b5a, 7), (0x1bfc, 4), (0x1c3b, 5),
    (0x1c7e, 2), (0x1cc0, 8), (0x1cd3, 1), (0x2010, 24), (0x2030, 20), (0x2045, 13), (0x2053, 12), (0x207d, 2),
    (0x208d, 2), (0x2308, 4), (0x2329, 2), (0x2768, 14), (0x27c5, 2), (0x27e6, 10), (0x2983, 22), (0x29d8, 4),
    (0x29fc, 2), (0x2cf9, 4), (0x2cfe, 2), (0x2d70, 1), (0x2e00, 47), (0x2e30, 19), (0x3001, 3), (0x3008, 10),
    (0x3014, 12), (0x3030, 1), (0x303d, 1), (0x30a0, 1), (0x30fb, 1), (0xa4fe, 2), (0xa60d, 3), (0xa673, 1),
    (0xa67e, 1), (0xa6f2, 6), (0xa874, 4), (0xa8ce, 2), (0xa8f8, 3), (0xa92e, 2), (0xa95f, 1), (0xa9c1, 13),
    (0xa9de, 2), (0xaa5c, 4), (0xaade, 2), (0xaaf0, 2), (0xabeb, 1), (0xfd3e, 2), (0xfe10, 10), (0xfe30, 35),
    (0xfe54, 14), (0xfe63, 1), (0xfe68, 1), (0xfe6a, 2), (0xff01, 3), (0xff05, 6), (0xff0c, 4), (0xff1a, 2),
    (0xff1f, 2), (0xff3b, 3), (0xff3f, 1), (0xff5b, 1), (0xff5d, 1), (0xff5f, 7), (0x10100, 3), (0x1039f, 1),
    (0x103d0, 1), (0x1056f, 1), (0x10857, 1), (0x1091f, 1), (0x1093f, 1), (0x10a50, 9), (0x10a7f, 1),
    (0x10af0, 7), (0x10b39, 7), (0x10b99, 4), (0x11047, 7), (0x110bb, 2), (0x110be, 4), (0x11140, 4),
    (0x11174, 2), (0x111c5, 4), (0x111cd, 1), (0x11238, 6), (0x114c6, 1), (0x115c1, 9), (0x11641, 3),
    (0x12470, 5), (0x16a6e, 2), (0x16af5, 1), (0x16b37, 5), (0x16b44, 1), (0x1bc9f, 1))
# The punctuation GitHub's renderer does not count as punctuation when it decides whether a run is left- or
# right-flanking, though it does when it decides whether "_" may open or close beside punctuation. Measured as
# above: "a**~b**" is strong and "x~**\"b**" is not.
_FLANKING_NOT_PUNCTUATION = "~"
_MARKDOWN_SPACE = " \t\n\x0c\r\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u202f\u205f\u3000"
# Links (https://github.github.com/gfm/#links), as cmark-gfm reads them. An inline link may hold, between its "(",
# destination, title and ")", any of space, tab, line feed, vertical tab, form feed and carriage return (cmark's
# scan_spacechars); a reference definition only space, tab and one line end. A destination ends at cmark's
# isspace (_CMARK_ISSPACE) and nests parentheses 32 deep.
_LINK_GAP = " \t\n\x0b\x0c\r"
_LINK_NESTING = 32
_LINK_LABEL_BYTES = 1000


def link_destination(s, i):
    """The end of the link destination at s[i] (https://github.github.com/gfm/#link-destination), or None: in
    angle brackets with no line end or "<" inside, or a run of no whitespace (cmark's isspace) nesting parentheses
    at most 32 deep, which ends at a ")" that closes none or at whitespace, where cmark-gfm takes it whether or not
    its parentheses balance (measured on cmarkgfm 2025.10.22). The run may be empty; a backslash escapes ASCII
    punctuation."""
    if s.startswith("<", i):
        j = i + 1
        while j < len(s):
            if s[j] == ">": return j + 1
            if s[j] == "\\": j += 2; continue
            if s[j] in "\n<": return None
            j += 1
        return None
    j, depth = i, 0
    while j < len(s):
        c = s[j]
        if c == "\\" and j + 1 < len(s) and s[j + 1] in _ASCII_PUNCTUATION: j += 2; continue
        if c == "(":
            depth += 1
            if depth > _LINK_NESTING: return None
        elif c == ")":
            if not depth: break
            depth -= 1
        elif c in _CMARK_ISSPACE:
            break
        j += 1
    return None if j >= len(s) else j


def link_title(s, i):
    """The end of the link title at s[i] (https://github.github.com/gfm/#link-title), or None: in double
    quotes, single quotes or parentheses, over line ends, a backslash escaping ASCII punctuation."""
    if i >= len(s) or s[i] not in "\"'(": return None
    close = ")" if s[i] == "(" else s[i]
    j = i + 1
    while j < len(s):
        c = s[j]
        if c == "\\" and j + 1 < len(s) and s[j + 1] in _ASCII_PUNCTUATION: j += 2; continue
        if c == close: return j + 1
        if close == ")" and c == "(": return None
        j += 1
    return None


def link_label(s, i):
    """The end of the link label at s[i] (https://github.github.com/gfm/#link-label), or None: "[", at most
    999 bytes with no unescaped bracket, "]"."""
    if not s.startswith("[", i): return None
    j, size = i + 1, 0
    while j < len(s) and s[j] not in "[]":
        step = 2 if s[j] == "\\" and j + 1 < len(s) and s[j + 1] in _ASCII_PUNCTUATION else 1
        size += len(s[j:j + step].encode("utf-8")); j += step
        if size > _LINK_LABEL_BYTES - 1: return None
    return j + 1 if j < len(s) and s[j] == "]" else None


def normal_label(label):
    """A link label as references match it: case folded, its whitespace runs one space, trimmed."""
    return " ".join(w for w in "".join(" " if c in _CMARK_ISSPACE else c for c in label).split(" ") if w).casefold()


def inline_link(s, i):
    """The end of an inline link's "(destination title)" at s[i] (https://github.github.com/gfm/#inline-link),
    or None."""
    if not s.startswith("(", i): return None
    j = i + 1
    while j < len(s) and s[j] in _LINK_GAP: j += 1
    end = link_destination(s, j)
    if end is None: return None
    k = end
    while k < len(s) and s[k] in _LINK_GAP: k += 1
    if k > end and (t := link_title(s, k)) is not None:
        k = t
        while k < len(s) and s[k] in _LINK_GAP: k += 1
    return k + 1 if s.startswith(")", k) else None


def reference_definition(s, i):
    """A link reference definition at s[i] (https://github.github.com/gfm/#link-reference-definitions), as
    cmark reads one at the start of a paragraph's text: (its label's text, where it ends, after its line end),
    or None. It ends at a line end, and a title followed by more on its line is not part of it."""
    end = link_label(s, i)
    if end is None or not s[i + 1:end - 1].strip(_CMARK_ISSPACE) or not s.startswith(":", end): return None
    j = _spaces_and_a_line_end(s, end + 1)
    dest = link_destination(s, j)
    if dest is None or (dest == j and not s.startswith("<", j)): return None
    after = _spaces_and_a_line_end(s, dest)
    title = link_title(s, after) if after > dest else None
    for stop in ((title,) if title is not None else ()) + (dest,):
        k = stop
        while k < len(s) and s[k] in " \t": k += 1
        if k == len(s) or s[k] == "\n": return s[i + 1:end - 1], min(len(s), k + 1)
    return None


def _spaces_and_a_line_end(s, j):
    while j < len(s) and s[j] in " \t": j += 1
    if s.startswith("\n", j): j += 1
    while j < len(s) and s[j] in " \t": j += 1
    return j


# The marks taken off the end of an extended autolink's address (https://github.github.com/gfm/#autolinks-extension-),
# which ends at cmark's isspace (_CMARK_ISSPACE).
_AUTOLINK_TRAILING = "?!.,:*_~'\""
# Inline raw HTML (https://github.github.com/gfm/#raw-html): an open or closing tag, a comment, a processing
# instruction, a declaration or a CDATA section. GitHub shows none of it as text.
_INLINE_HTML = re.compile(r"<[A-Za-z][A-Za-z0-9-]*(?:" + _HTML_ATTRIBUTE.replace(r"[ \t\x0b\x0c]", r"[ \t\n\x0b\x0c]") + r")*[ \t\n\x0b\x0c]*/?>"
                          r"|</[A-Za-z][A-Za-z0-9-]*[ \t\n\x0b\x0c]*>|<!---?>|<!--(?:-?[^>-])(?:-?[^-])*-->|<\?[\s\S]*?\?>"
                          r"|<![A-Z]+[ \t\n\x0b\x0c\r][^>]*>|<!\[CDATA\[[\s\S]*?\]\]>")
# An entity or numeric character reference (https://github.github.com/gfm/#entity-and-numeric-character-references),
# and the HTML5 named entities GitHub's renderer knows, each a name and its text, from Python's table.
_ENTITY = re.compile(r"&(?:#[xX]([0-9A-Fa-f]{1,6})|#([0-9]{1,7})|([A-Za-z][A-Za-z0-9]{1,31}));")
# An autolink (https://github.github.com/gfm/#autolinks): a scheme and a URI, or an email address, in angle brackets.
_AUTOLINK = re.compile(r"<(?:[A-Za-z][A-Za-z0-9.+-]{1,31}:[^ <>\x00-\x1f\x7f]*|[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*)>")
# The characters over-framed naming's static-vector tokenizer splits off one by one besides punctuation
# (complete-v1/static_encoder.py): the CJK Unified Ideographs, as a first code point and a length.
_STATIC_SPLIT_RUNS = ((0x4E00, 0x5200),)
# A code span starting at a backtick run: the run, its text, which may run over line ends, and a closing run
# exactly as long (https://github.github.com/gfm/#code-spans).
_CODE_SPAN = re.compile(r"(`+)(?!`)([\s\S]+?)(?<!`)\1(?!`)")


# Over-framed naming's wording features (over_framed_naming/_decomp.py, _fixed.py, wording_pipeline.py and
# p1b.py) and its trailing source references (source_reference.py): each pattern by name, as Python reads it;
# each "\d" in them is read as a digit of DIGIT_RUNS. The app reads them from grade.py.
_REF_LINE = r"[1-9]\d*(?:[-–][1-9]\d*)?"   # a line, or a range of lines
_REF_PATH = r"(?:[A-Za-z0-9_@./\\-]+\.[A-Za-z][A-Za-z0-9]{0,11})"   # a file name: its suffix keeps 12:30 out
_WORDING_PATTERNS = (
    ("WH", r"^(" + _literal_alternation(word_lists.get_list(_word_lists, "question_openers")) + r")\b"),
    ("BACK", r"(" + "|".join(word_lists.get_alternatives(_word_lists, "back_references")) + r")"),
    ("PRON", r"(" + _literal_alternation(word_lists.get_list(_word_lists, "reference_pronouns")) + r")"),
    ("DEIX", r"(" + _literal_alternation(word_lists.get_list(_word_lists, "time_adverbs")) + r")"),
    ("RANK", r"(" + _literal_alternation(word_lists.get_list(_word_lists, "ranking_terms")) + r")"),
    ("STAT", r"(" + _literal_alternation(word_lists.get_list(_word_lists, "status_terms")) + r")"),
    ("ORD", r"({words}|\d+(st|nd|rd|th))".format(
        words=_literal_alternation(word_lists.get_list(_word_lists, "ordinal_words"))
    )),
    ("IDENT", r"([A-Z]{1,3}\d+[a-z]?|#\d+|[A-Z]{2,}-\d+)"),
    ("NEG", r"^(" + _literal_alternation(word_lists.get_list(_word_lists, "negation_terms")) + r")\b"),
    ("COMMA", r",\s+"),
    ("SEMICOLON", r";\s+"),
    ("DASH", r"\s[—–-]\s"),
    ("PAREN", r"\(([^)]{4,})\)"),
    ("TAIL_PREP", r"^(" + _literal_alternation(word_lists.get_list(_word_lists, "tail_prepositions")) + r")\b"),
    ("TAIL_PARTIC", r"^\w+(ed|ing)\b"),
    ("FRACTION", r"\b\d+\s+of\s+\d+\b"),
    ("COUNT_HEAD", r"^(the\s+)?\d+\s+\w+"),
    ("COPULA", r"\b(" + _literal_alternation(word_lists.get_list(_word_lists, "copula_forms")) + r")\b"),
    ("RELATIVE", r"\b({words})\s+\w+(s|ed)?\b".format(
        words=_literal_alternation(word_lists.get_list(_word_lists, "relative_coordination_boundaries"))
    )),
    ("THE_START", r"^the\s+"),
    ("FIRST_PERSON", r"\b(" + _literal_alternation(word_lists.get_list(_word_lists, "first_person_forms")) + r")\b"),
    ("SECOND_PERSON", r"\b(" + _literal_alternation(word_lists.get_list(_word_lists, "second_person_forms")) + r")\b"),
    # _fixed.py's core: a leading enumerator, a thousands comma, and a bracket holding a citation, date or id list
    ("NONNUM", r"^(?:[A-Z]{1,3}\d+[a-z]?|"
     + "|".join(re.escape(word) + r" \d+" for word in word_lists.get_list(_word_lists, "enumerator_prefixes"))
     + r")[.):]\s*"),
    ("NUMCOMMA", r"(?<=\d),(?=\d)"),
    ("BRACKET", r"\(([^()]{2,60})\)"),
    ("YEAR", r"\b(19|20)\d\d\b"),
    ("LIST_SPLIT", r"\s*,\s*"),
    ("ID_TOKEN", r"#?[A-Za-z0-9][\w.\-/]*"),
    ("ID_DIGIT", r"[\d\-]"),
    # source_reference.py: colon shorthand for a named source, (:95, :107), or a file name and line
    ("REF_SHORT", rf":{_REF_LINE}(?:\s*[,;]\s*:{_REF_LINE})*"),
    ("REF_FULL", rf"{_REF_PATH}:{_REF_LINE}(?::[1-9]\d*)?(?:\s*[,;]\s*(?:{_REF_PATH}:|:)?{_REF_LINE}(?::[1-9]\d*)?)*"),
    ("REF_TAIL", r"\s*\(([^()\n]+)\)\s*$"),
    # numeric_prefix.py: a numbered outline label and a number that opens a name
    ("OUTLINE_PREFIX", r"^(\d+(?:\.\d+)*)(?:[.):])?\s+(\S.*)$"),
    ("NUMERIC_START", r"^\d+[.):]"),
)
# Where over-framed naming's segmenter breaks prose into the lines its free-text candidates are read from:
# at the line ends of Python's str.splitlines(), as when its selector was fitted. Block structure is read at
# Markdown's line ends (_LINE_BREAKS) alone.
_PROSE_LINE_BREAKS = "\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"
_PROSE_LINE = re.compile("[^" + _PROSE_LINE_BREAKS + "]*(?:\r\n|[" + _PROSE_LINE_BREAKS + "])|[^" + _PROSE_LINE_BREAKS + "]+$")
# Over-framed naming's segmenter (over_framed_naming/naming.py segment), each pattern by name as Python reads
# it; it reads prose with Python's whitespace, as its selector was fitted, and a field's separator with
# Markdown's space and tab.
_SEGMENT_PATTERNS = (
    ("FIELD_SEPARATOR", r":(?=[ \t]|$)|[ \t]=[ \t]"),
    ("DECORATION", r"\s*([-=_~]{2,})\s*(.*?)\s*\1\s*"),
    ("FIELD_START", r"(?:;|\(|\[|\s/\s|\|)\s*"),
    ("QUOTED_IN_LINE", r'"([^"\n]+)"|“([^”\n]+)”'),
    ("QUOTED", r'"([^"]+)"|“([^”]+)”'),
    ("SENTENCE_GAP", r'(?<=[.!?])\s+(?=[A-Z“"0-9])'),
    ("SENTENCE_TAIL", r"(?<=[.!?])\s+"),
    ("CAPITAL_PHRASE", r"(?:^|(?<=[.!?])\s+)([A-Z][\w’'-]*(?:[ \t]+[A-Z][\w’'-]*)*)"),
    ("WORD_RUN", r"\S+"),
    ("EMBEDDED_FIELD", r"(?:[.!?]\s+|\d+/\d+\s+)([^:\n]+):"),
)
_WORDING_PATTERNS += (
    ("ORDINAL_WORD", r"\b" + dict(_WORDING_PATTERNS)["ORD"] + r"\b"),
    ("RANK_WORD", r"\b" + dict(_WORDING_PATTERNS)["RANK"] + r"\b"),
    ("STATUS_WORD", r"\b" + dict(_WORDING_PATTERNS)["STAT"] + r"\b"),
    ("PRONOUN_WORD", r"\b" + dict(_WORDING_PATTERNS)["PRON"] + r"\b"),
    ("PRONOUN_ONLY", r"(?:" + dict(_WORDING_PATTERNS)["PRON"] + r")"),
    ("BACKREF_WORD", r"\b" + dict(_WORDING_PATTERNS)["BACK"] + r"\b"),
    ("BACKREF_START", r"^\W*" + dict(_WORDING_PATTERNS)["BACK"] + r"\b"),
    ("DEIXIS_WORD", r"\b" + dict(_WORDING_PATTERNS)["DEIX"] + r"\b"),
    ("BARE_START", r"^\W*" + dict(_WORDING_PATTERNS)["PRON"] + r"\b"),
    # The hyphens a written number's tens and units are joined by ("twenty-one").
    ("NUMBER_HYPHEN", "[-‐‑]"),
    # The emphasis and code marks an outline heading is read without.
    ("EMPHASIS_MARK", r"[*_`]"),
)
# The wording features that are one pattern's test of one text: the feature, the text it reads ("core", the
# name with its numbering and citations off; "raw", the name; "tail", the core after its first separator, when
# there is one), whether the pattern is searched for or must match at the start, the pattern, and whether it
# ignores case. _decomp.py and the app's features.ts read the rest from _WORDING_WORDS and _WORDING_LIMITS.
_WORDING_FEATURES = code_labels.WORDING_FEATURES
# The other features' cutoffs and marks, by name.
_WORDING_LIMITS = (
    ("TAIL_SHORT_MAX", 3), ("TAIL_LONG_MIN", 6), ("TWO_TAILS_MIN", 2), ("BIG_NUMBER_MIN", 10), ("TWO_CLAUSES_MIN", 2),
    ("LONG_MIN", 10), ("VERY_LONG_MIN", 14), ("SHORT_MAX", 3), ("CAP_THE", "The "), ("LOWER_THE", "the "),
    ("FULL_STOP", "."), ("COLON", ":"),
)
# The words and part-of-speech tags those features read, each set by name, space-separated.
_WORDING_WORDS = (
    ("FUNC", " ".join(word_lists.get_list(_word_lists, "function_words"))),
    *code_labels.WORDING_POS_GROUPS,
    # Number words the wording pipeline tags CD: two to nineteen, the tens, and a tens-unit pair.
    ("UNITS", " ".join(word_lists.get_list(_word_lists, "unit_numbers"))),
    ("SMALL", " ".join(word_lists.get_list(_word_lists, "small_numbers"))),
    ("TENS", " ".join(word_lists.get_list(_word_lists, "tens_numbers"))),
)
# The selector's patterns (name_selector.py): an emphasis or code run, read as its text, and a colon that
# ends a lead-in.
_SELECTOR_PATTERNS = (
    ("EMPHASIS", r"(\*\*|__|\*|_|`)(.+?)\1"),
    ("COLON", r':(?=[ \t*_`"“])'),
    ("FIELD", r"([^:]{1,60}):(\s|$)"),
)
# The selector's word lists: the lexical feature families it leaves out, and the abbreviations whose period
# ends no sentence.
_SELECTOR_WORDS = (
    ("LEXICAL", "word= bigram= char3= char4= previous_word= next_word= line_before_word= line_after_word= field_label_word="),
    ("ABBREVIATIONS", " ".join(word_lists.get_list(_word_lists, "sentence_abbreviations"))),
    # The tags a clause that is not a main clause opens with, and the relative words' tags.
    ("SUBORDINATE_OPENING_TAGS", "WP WRB WDT IN"),
    ("RELATIVE_TAGS", "WDT WP WP$"),
    # The bracket pairs whose counts in a name must agree.
    ("BRACKET_PAIRS", "() [] {}"),
)
# The scanner's word lists (naming.py), each by name, space-separated: the line kinds it reads, the block kinds a new
# block ends, the link schemes, and the names of the features it writes, in the order it writes them.
_NAMING_WORDS = (
    # The blocks that hold other blocks, and the kinds of line read as code and as a table.
    code_labels.NAMING_CONTAINERS,
    ("CODE_KINDS", "fence indented"),
    ("TABLE_KINDS", "table_header table_delimiter table_row"),
    # The other kinds of line no free-text name is read in.
    ("OTHER_UNNAMED_KINDS", "html definition"),
    # The open blocks a new block ends.
    ("ENDED_BLOCK_KINDS", "paragraph table"),
    # The schemes an extended autolink opens with.
    ("AUTOLINK_SCHEMES", "http https ftp"),
    # The kinds of unit whose repeats are counted.
    ("REPEATED_KINDS", "line paragraph field"),
    # The features read off a unit's block, its neighbours, and the texts around it.
    ("BLOCK_FEATURES", "block_count block_words repeat_count mean_block_words line_position line_count"),
    code_labels.NAMING_NEIGHBOURS,
    ("TEXT_FEATURES", "line_before line_after before_text after_text field_value field_label suffix"),
    ("LINE_TEXT_FEATURES", "line_before line_after field_label"),
)

import html.entities as _entities   # noqa: E402
_HTML_ENTITIES = tuple(sorted((k[:-1], v) for k, v in _entities.html5.items() if k.endswith(";")))
