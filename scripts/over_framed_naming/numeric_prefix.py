"""Research candidate. Only corroborated source outline prefixes are removed."""
import re
from functools import lru_cache

from naming import ATX, TABLE_KINDS, UNNAMED_KINDS, _first, bold_lines, decimal, digits, lines_of, reading, scan_text   # a digit is one of naming.DIGIT_RUNS
import text_rules   # on the path once naming is imported
import code_labels
from _decomp import P   # the patterns, written in text_rules.py
PREFIX, NUMERIC_START, EMPHASIS_MARK = (re.compile(P[k]) for k in ('OUTLINE_PREFIX', 'NUMERIC_START', 'EMPHASIS_MARK'))
@lru_cache(maxsize=1)
def outline(document):
    rows=[];offset=0;lines=lines_of(document);read=scan_text(document);bold=bold_lines(document)
    for i,raw in enumerate(lines):
        line=raw.rstrip(text_rules._LINE_BREAKS)
        kind=read[i][3]
        # Code, HTML, tables and definitions are not outline evidence, as the scan reads them.
        if kind in UNNAMED_KINDS:offset+=len(raw);continue
        heading=ATX.match(line,_first(line,read[i][0])) if kind=='heading' else None   # naming.scan's ATX heading
        heading=heading.group(1) if heading and heading.group(1) is not None else None
        explicit=heading is not None or i in bold   # a heading, or a line that is all bold, as the scan reads it
        separated=(i==0 or read[i-1][3]==code_labels.MD_KIND_BLANK) and (i+1==len(lines) or read[i+1][3]==code_labels.MD_KIND_BLANK)
        plain=(line if heading is None else heading).strip();plain=EMPHASIS_MARK.sub('',plain).strip()
        m=PREFIX.match(plain)
        if m and (explicit or separated):rows.append(dict(start=offset,end=offset+len(line),plain=plain,identifier=m.group(1),parts=tuple(decimal(x) for x in m.group(1).split('.')),explicit=explicit))
        offset+=len(raw)
    for r in rows:
        p=r['parts'];siblings=[q for q in rows if len(q['parts'])==len(p) and q['parts'][:-1]==p[:-1]]
        serial=any(abs(q['parts'][-1]-p[-1])==1 for q in siblings)
        # Repeated x.0 chapter headings are a parallel outline convention.
        zero_series=len(p)==2 and p[-1]==0 and any(len(q['parts'])==2 and q['parts'][-1]==0 and abs(q['parts'][0]-p[0])==1 for q in rows)
        # Require repeated source structure; an isolated decimal-like label stays untouched.
        ancestor=any(q['parts']==p[:-1] or (len(p)==2 and q['parts']==(p[0],0)) for q in rows) if len(p)>1 else False
        deeper=any(len(q['parts'])>len(p) and q['parts'][0]==p[0] for q in rows)
        chapter_children=any(len(q['parts'])>=2 and q['parts'][-1]!=0 for q in rows)
        r['recognised']=(serial and (ancestor or deeper or len(p)==1)) or (zero_series and chapter_children)
    return rows

def evidence(document,start):
    row=next((r for r in outline(document) if r['start']<=start<=r['end']),None)
    if row and row['recognised']:return dict(kind='section',identifier=row['identifier'],basis='corroborated numbered source outline',source_line_start=row['start'])
    n=document.count('\n',0,start);line=document.split('\n')[n]
    if scan_text(document)[n][3] in TABLE_KINDS:return dict(kind='table_cell',basis='body-cell wording; no section boundary')
    ordered=[m for m in reading(document)[2].get(n,()) if m[0]==code_labels.MD_KIND_ORDERED]   # an ordered list item the scan opens on this line
    if ordered:return dict(kind=code_labels.PREFIX_LIST,identifier=line[ordered[-1][1]:ordered[-1][2]-1],basis='ordered list item in the scan')
    return dict(kind='unresolved',basis='no corroborating source outline')

def prepare(text,context=None):
    context=context or {};m=PREFIX.match(text)
    if context.get('kind') in code_labels.PREFIX_EVIDENCE_KINDS and m and m.group(1)==context.get('identifier'):
        end=m.start(2);return dict(original=text,wording=text[end:],removed_prefix=text[:end],wording_start=end,ambiguous=False,status='complete_list_prefix' if context.get('kind')==code_labels.PREFIX_LIST else 'complete_section_prefix',evidence=context)
    ambiguous=bool(NUMERIC_START.match(text)) and context.get('kind') not in code_labels.PREFIX_EXEMPT_KINDS
    return dict(original=text,wording=text,removed_prefix='',wording_start=0,ambiguous=ambiguous,status='preserved_ambiguous' if ambiguous else 'preserved_wording',evidence=context)
