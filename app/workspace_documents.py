"""Bounded document previews for the private workspace. No macros or formula evaluation."""
from collections import Counter
from io import BytesIO
from itertools import islice
import csv
import re
import zipfile

TEXT = {".txt",".md",".csv"}
DOCS = TEXT | {".pdf",".docx",".xlsx"}
LIMIT = 60_000


class EmptyDocument(ValueError):
    pass


def clean(value):
    return " ".join(str(value).split())


def office_check(raw):
    with zipfile.ZipFile(BytesIO(raw)) as archive:
        entries = archive.infolist()
        if len(entries)>800 or sum(x.file_size for x in entries)>20*1024**2:
            raise ValueError("oversized Office archive")
        for x in entries:
            if x.flag_bits & 1 or x.filename.lower().endswith(("vbaproject.bin",".exe")):
                raise ValueError("encrypted or active content")


def preview(ext,raw):
    lines=[]
    if ext in TEXT:
        data=raw.decode("utf-8-sig")
        if "\x00" in data:
            raise ValueError("not UTF-8 text")
        if ext==".csv":
            rows=csv.reader(data.splitlines())
            lines=[" | ".join(clean(c)[:180] for c in row[:24]) for row in islice(rows,200)]
        else:
            lines=data[:LIMIT].splitlines()
    elif ext==".pdf":
        import pypdfium2 as pdf
        with pdf.PdfDocument(raw) as doc:
            for i in range(min(20,len(doc))):
                page=doc[i]
                try:
                    text=page.get_textpage()
                    try:
                        lines.extend(text.get_text_bounded().splitlines()[:400])
                    finally:
                        text.close()
                finally:
                    page.close()
                if sum(map(len,lines))>=LIMIT:
                    break
        if not any(line.strip() for line in lines):
            # Some PDFs expose text operators but no bounded glyph geometry.
            from PyPDF2 import PdfReader
            fallback=PdfReader(BytesIO(raw))
            if fallback.is_encrypted:
                raise ValueError("protected PDF")
            for page in islice(fallback.pages,20):
                if "/Contents" in page:
                    lines.extend((page.extract_text() or "")[:LIMIT].splitlines()[:400])
                if sum(map(len,lines))>=LIMIT:
                    break
    elif ext==".docx":
        office_check(raw)
        from docx import Document
        doc=Document(BytesIO(raw))
        lines=[p.text for p in doc.paragraphs[:600]]
        for table in doc.tables[:8]:
            for row in table.rows[:60]:
                lines.append(" | ".join(c.text[:180] for c in row.cells[:20]))
    elif ext==".xlsx":
        office_check(raw)
        from openpyxl import load_workbook
        book=load_workbook(BytesIO(raw),read_only=True,data_only=True,keep_links=False)
        try:
            for sheet in book.worksheets[:6]:
                if sheet.sheet_state!="visible":
                    continue
                lines.append("Sheet · "+sheet.title)
                for row in sheet.iter_rows(max_row=100,max_col=24,values_only=True):
                    if any(x is not None for x in row):
                        lines.append(" | ".join("" if x is None else clean(x)[:180] for x in row).rstrip(" |"))
        finally:
            book.close()
    else:
        raise ValueError("unsupported document")
    content="\n".join(clean(x) for x in lines if x.strip())[:LIMIT]
    if not content:
        raise EmptyDocument("no readable text")
    return content


def tokens(value):
    return [t for t in re.split(r"[\s/.,:;()!?|]+",value.casefold())
            if len(t)>2 and t not in {"and","the","for","with","this","from","that","සහ","සඳහා"}]


def summary(content):
    sentences=[x.strip() for x in re.split(r"\n+|(?<=[.!?])\s+",content) if x.strip()][:500]
    freq=Counter(tokens(content))
    def score(i):
        words=set(tokens(sentences[i]))
        return sum(min(freq[w],8) for w in words)/max(1,len(words))**.5
    best={0}
    for i in sorted(range(len(sentences)),key=score,reverse=True):
        if sentences[i] not in (sentences[j] for j in best):
            best.add(i)
        if len(best)>=5:
            break
    return "\n".join("• "+sentences[i][:230] for i in sorted(best))


def compare(records):
    sets=[set(tokens(text)) for _,text in records]
    shared=set.intersection(*sets)
    lines=["Shared terms · "+(", ".join(sorted(shared)[:12]) or "—")]
    for i,(name,text) in enumerate(records):
        others=set.union(*(s for j,s in enumerate(sets) if i!=j))
        unique=[w for w,_ in Counter(tokens(text)).most_common() if w not in others]
        numbers=re.findall(r"(?<!\w)\d+(?:[.,:/-]\d+)*%?",text)
        lines.extend([name+" · "+str(len(text.split()))+" words",
                      "Only here · "+(", ".join(unique[:8]) or "—"),
                      "Numbers · "+(", ".join(numbers[:8]) or "—")])
    return "\n".join(lines)


def report(records):
    from docx import Document
    doc=Document()
    doc.add_heading("Friday workspace report",0)
    doc.add_paragraph("Selected excerpts from bounded document previews. Verify figures against the originals.")
    for name,text in records:
        doc.add_heading(name,1)
        for excerpt in summary(text).splitlines():
            doc.add_paragraph(excerpt[2:],style="List Bullet")
    if len(records)>1:
        doc.add_heading("Comparison",1)
        doc.add_paragraph(compare(records))
    buf=BytesIO()
    doc.save(buf)
    return buf.getvalue()
