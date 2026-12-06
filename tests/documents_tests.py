"""
Tests for the extraction from PDF and office documents (optional docling dependency).
"""

import io
import logging
import zipfile
from datetime import datetime, timezone

import pytest
from lxml.etree import tostring

import trafilatura.core
from trafilatura import bare_extraction, extract
from trafilatura.core import _warn_documents_missing
from trafilatura.documents import (
    _convert,
    docling_to_body,
    documents_available,
    extract_document_metadata,
    pdf_to_body,
    sniff_document,
)
from trafilatura.downloads import Response
from trafilatura.settings import Extractor

needs_docling = pytest.mark.skipif(not documents_available(), reason="needs the documents extra")

CONTAINER = (
    '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
    '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>'
)
OPF = (
    '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">'
    '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="id">x</dc:identifier>'
    "<dc:title>A Short Book</dc:title><dc:creator>Ann Author</dc:creator><dc:creator>Bob Writer</dc:creator>"
    "<dc:date>2021-06-01</dc:date><dc:language>de-DE</dc:language><dc:subject>Fiction</dc:subject>"
    "<dc:subject>Village life</dc:subject><dc:publisher>Small Press</dc:publisher></metadata>"
    '<manifest><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/></manifest>'
    '<spine><itemref idref="c1"/></spine></package>'
)
CHAPTER = (
    '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><head><title>Ch 1</title></head>'
    "<body><h1>Chapter one</h1><p>It was a dark and stormy night in the small village.</p></body></html>"
)


def make_zip(members: dict[str, str | bytes], mimetype: str | None = None) -> bytes:
    "A zip archive with an uncompressed mimetype member first, as in ODF and EPUB."
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        if mimetype is not None:
            archive.writestr(zipfile.ZipInfo("mimetype"), mimetype)
        for name, content in members.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def make_epub(opf: str = OPF, container: str = CONTAINER) -> bytes:
    return make_zip(
        {"META-INF/container.xml": container, "OEBPS/content.opf": opf, "OEBPS/ch1.xhtml": CHAPTER},
        "application/epub+zip",
    )


def make_pdf(pages: list[list[tuple[float, float, float, str]]], width: int = 612, height: int = 792) -> bytes:
    "A PDF in Helvetica, per page a list of lines (x, y from the top, font size, text)."
    escape = str.maketrans({"\\": "\\\\", "(": "\\(", ")": "\\)"})
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"", b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for lines in pages:
        content = "".join(
            f"BT /F1 {size} Tf {x} {height - y} Td ({text.translate(escape)}) Tj ET\n" for x, y, size, text in lines
        ).encode("latin-1")
        objects.append(b"<< /Length %d >>\nstream\n%s\nendstream" % (len(content), content))
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] /Resources << /Font << /F1 3 0 R >> >> /Contents %d 0 R >>"
            % (width, height, len(objects))
        )
        kids.append(b"%d 0 R" % len(objects))
    objects[1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (b" ".join(kids), len(kids))
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for num, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (num, obj)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(out)


HEADER = (72, 40, 9, "Annual report 2024")
PDF_PAGES = [
    [
        HEADER,
        (72, 90, 18, "Budget meeting"),
        # hyphenated word
        (72, 130, 11, "The committee met on Monday to discuss the bud-"),
        (72, 144, 11, "get for the coming year and the new (shared) office."),
        # indented after the end of a sentence, compound across lines
        (92, 158, 11, "It agreed on a state-of-the-"),
        (72, 172, 11, "Art approach to planning."),
        # after a short line ending a sentence
        (72, 186, 11, "A new paragraph starts here."),
        (72, 214, 11, "- First item of the list"),
        (72, 228, 11, "2. Second item"),
        # figure text
        (72, 250, 4, "figure label"),
        # two cells on the same line
        (72, 280, 11, "Left cell"),
        (200, 280, 11, "right cell"),
        # sentence continued on the next page
        (72, 320, 11, "The vote was postponed because the"),
        (300, 760, 9, "1"),
    ],
    [HEADER, (72, 120, 11, "results were not ready."), (280, 760, 9, "Page 2 of 2")],
]
PDF_MARKDOWN = (
    "## Budget meeting\n\n"
    "The committee met on Monday to discuss the budget for the coming year and the new (shared) office.\n\n"
    "It agreed on a state-of-the-Art approach to planning.\n\n"
    "A new paragraph starts here.\n\n"
    "\\- First item of the list\n\n"
    "2\\. Second item\n\n"
    "Left cell right cell\n\n"
    "The vote was postponed because the results were not ready."
)


def make_docx(created: datetime = datetime(2024, 3, 5, tzinfo=timezone.utc)) -> bytes:
    docx = pytest.importorskip("docx")
    document = docx.Document()
    props = document.core_properties
    props.title, props.author, props.created = "Quarterly report", "Jane Doe; Intern", created
    props.keywords, props.language = "finance, report; 2024", "en-US"
    document.add_heading("Introduction", level=1)
    paragraph = document.add_paragraph("Revenue grew by ")
    paragraph.add_run("twelve percent").bold = True
    paragraph.add_run(", driven by exports.")
    document.add_paragraph("First point", style="List Bullet")
    document.add_paragraph("Second point", style="List Bullet")
    table = document.add_table(rows=2, cols=2)
    for (row, col), text in {(0, 0): "Region", (0, 1): "Sales", (1, 0): "North", (1, 1): "42"}.items():
        table.cell(row, col).text = text
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (make_zip({"word/document.xml": "<w/>", "[Content_Types].xml": "<t/>"}), "docx"),
        (make_zip({"ppt/presentation.xml": "<p/>", "[Content_Types].xml": "<t/>"}), "pptx"),
        (make_zip({"content.xml": "<c/>"}, "application/vnd.oasis.opendocument.text"), "odt"),
        (make_zip({"content.xml": "<c/>"}, "application/vnd.oasis.opendocument.presentation"), "odp"),
        (make_zip({"content.xml": "<c/>"}, "application/epub+zip"), "epub"),
        # spreadsheets, other zip files and HTML are not documents
        (make_zip({"content.xml": "<c/>"}, "application/vnd.oasis.opendocument.spreadsheet"), None),
        (make_zip({"xl/workbook.xml": "<x/>"}), None),
        (make_zip({"readme.txt": "hello"}), None),
        (b"PK\x03\x04 truncated", None),
        (b"<html><body><p>PK</p></body></html>", None),
        ("<html></html>", None),
        (None, None),
        (b"%PDF-1.4\n%...", "pdf"),
        (b"\r\n  %PDF-1.7", "pdf"),
        (b"<html><body>%PDF-1.4</body></html>", None),
    ],
)
def test_sniff_document(data, expected):
    assert sniff_document(data) == expected


def test_sniff_document_response():
    response = Response(make_zip({"word/document.xml": "<w/>"}), 200, "https://example.org/report.docx")
    assert sniff_document(response) == "docx"


def test_documents_missing(monkeypatch, caplog):
    "Without docling, documents go the HTML way as before, with a hint in the logs."
    monkeypatch.setattr(trafilatura.core, "documents_available", lambda: False)
    _warn_documents_missing.cache_clear()
    with caplog.at_level(logging.WARNING):
        assert extract(make_epub()) is None
        extract(make_epub())
    assert caplog.text.count("epub input needs the documents extra") == 1


def test_epub_metadata():
    "The metadata are read without docling."
    document = extract_document_metadata(make_epub(), "epub", "https://example.org/book.epub", Extractor())
    assert document.title == "A Short Book"
    assert document.author == "Ann Author; Bob Writer"
    assert document.date == "2021-06-01"
    assert document.language == "de"
    assert document.tags == ["Fiction", "Village life"]
    assert document.sitename == "Small Press"
    assert document.hostname == "example.org"

    options = Extractor(author_blacklist={"bob writer"})
    assert extract_document_metadata(make_epub(), "epub", None, options).author == "Ann Author"


@pytest.mark.parametrize(
    "data",
    [
        # no container, a container without package file, an invalid package file
        make_zip({"OEBPS/content.opf": OPF}, "application/epub+zip"),
        make_epub(container='<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"/>'),
        make_epub(opf="<package><unclosed></package>"),
        # oversized metadata part
        make_zip({"docProps/core.xml": " " * (2**20 + 1)}),
        b"PK\x03\x04 truncated",
    ],
)
def test_metadata_missing(data):
    fmt = "docx" if b"docProps" in data or b"truncated" in data else "epub"
    document = extract_document_metadata(data, fmt, None, Extractor())
    assert document.title is None
    assert document.author is None
    assert not document.tags


@pytest.mark.parametrize(
    ("value", "expected"),
    [("2021-06-01T10:00:00Z", "2021-06-01"), ("1601-01-01T00:00:00Z", None), ("2999-01-01", None), ("June 2021", None)],
)
def test_metadata_dates(value, expected):
    opf = OPF.replace("<dc:date>2021-06-01</dc:date>", f"<dc:date>{value}</dc:date>")
    assert extract_document_metadata(make_epub(opf), "epub", None, Extractor()).date == expected


@needs_docling
def test_docx():
    data = make_docx()
    markdown = extract(data, output_format="markdown")
    assert markdown == (
        "## Introduction\n\nRevenue grew by **twelve percent**, driven by exports.\n\n"
        "- First point\n- Second point\n\n| Region | Sales | \n|---|---|\n| North | 42 |"
    )
    text = extract(data, include_tables=False)
    assert "Revenue grew by twelve percent, driven by exports." in text
    assert "Region" not in text

    xml = extract(data, output_format="xml", with_metadata=True)
    assert 'title="Quarterly report"' in xml
    assert 'author="Jane Doe; Intern"' in xml
    assert '<head rend="h2">Introduction</head>' in xml

    document = bare_extraction(data, with_metadata=True, author_blacklist={"intern"}, url="https://example.org/q.docx")
    assert document.title == "Quarterly report"
    assert document.author == "Jane Doe"
    assert document.date == "2024-03-05"
    assert document.tags == ["finance", "report", "2024"]
    assert document.url == "https://example.org/q.docx"


@needs_docling
def test_docx_filters():
    data = make_docx()
    # metadata filters and size checks as for HTML
    assert bare_extraction(data, only_with_metadata=True) is None
    assert (
        bare_extraction(
            data, with_metadata=True, url="https://example.org/q.docx", url_blacklist={"https://example.org/q.docx"}
        )
        is None
    )
    options = Extractor()
    options.max_file_size = 100
    assert extract(data, options=options) is None
    # a Response object, as returned by fetch_response()
    response = Response(data, 200, "https://example.org/q.docx")
    assert "twelve percent" in extract(response)
    # placeholder dates of office templates are dropped
    assert bare_extraction(make_docx(created=datetime(1601, 1, 1, tzinfo=timezone.utc)), with_metadata=True).date is None


@needs_docling
def test_corrupt_document(caplog):
    data = make_zip({"word/document.xml": "<w:document>not a docx", "[Content_Types].xml": "<t/>"})
    with caplog.at_level(logging.WARNING):
        assert extract(data) is None
    assert "document conversion failed" in caplog.text


@needs_docling
def test_epub():
    document = bare_extraction(make_epub(), with_metadata=True)
    assert document.text == "Chapter one\nIt was a dark and stormy night in the small village."
    assert document.title == "A Short Book"


@needs_docling
def test_odt_and_pptx():
    odfdo = pytest.importorskip("odfdo")
    odt = odfdo.Document("text")
    odt.body.append(odfdo.Header(1, "Overview"))
    odt.body.append(odfdo.Paragraph("The committee met on Monday to discuss the budget."))
    odt.meta.title = "Minutes"
    buffer = io.BytesIO()
    odt.save(buffer)
    document = bare_extraction(buffer.getvalue(), with_metadata=True)
    assert document.text == "Overview\nThe committee met on Monday to discuss the budget."
    assert document.title == "Minutes"

    pptx = pytest.importorskip("pptx")
    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[1])
    slide.shapes.title.text = "Roadmap"
    slide.placeholders[1].text = "Ship the documents extra"
    buffer = io.BytesIO()
    presentation.save(buffer)
    document = bare_extraction(buffer.getvalue(), with_metadata=True)
    assert document.text == "Roadmap\n- Ship the documents extra"
    # no title in the properties: first heading
    assert document.title == "Roadmap"


@needs_docling
def test_docling_to_body():
    "Items that the generated documents above do not hold."
    from docling_core.types.doc import (
        CodeLanguageLabel,
        DocItemLabel,
        DoclingDocument,
        Formatting,
        GroupLabel,
        TableCell,
        TableData,
    )

    doc = DoclingDocument(name="test")
    doc.add_title("Main title")
    doc.add_text(DocItemLabel.PAGE_HEADER, "Running header")
    doc.add_code("print('hello')", code_language=CodeLanguageLabel.PYTHON)
    doc.add_code("plain", code_language=CodeLanguageLabel.UNKNOWN)
    numbered = doc.add_list_group()
    numbered.label = GroupLabel.ORDERED_LIST
    doc.add_list_item("first", parent=numbered, enumerated=True)
    doc.add_list_item("second", parent=numbered, enumerated=True)
    # docling-core adds a list group, ordered through its items
    doc.add_list_item("loose", enumerated=True)
    inline = doc.add_inline_group()
    doc.add_text(DocItemLabel.TEXT, "See", parent=inline)
    doc.add_text(
        DocItemLabel.TEXT,
        "the docs",
        parent=inline,
        hyperlink="https://example.org/",
        formatting=Formatting(bold=True, italic=True),
    )
    doc.add_text(DocItemLabel.TEXT, ".", parent=inline)
    doc.add_text(DocItemLabel.TEXT, "linked start", hyperlink="https://example.org/start")
    # adjacent links, a group nested in an inline group
    links = doc.add_inline_group()
    doc.add_text(DocItemLabel.TEXT, "one", parent=links, hyperlink="https://example.org/1")
    doc.add_text(DocItemLabel.TEXT, "two", parent=links, hyperlink="https://example.org/2")
    doc.add_text(DocItemLabel.TEXT, "nested", parent=doc.add_inline_group(parent=links))
    # a caption outside of the table and one inside
    caption = doc.add_text(DocItemLabel.CAPTION, "Table 1: sales")
    cells = [
        TableCell(
            text="Region",
            start_row_offset_idx=0,
            end_row_offset_idx=1,
            start_col_offset_idx=0,
            end_col_offset_idx=2,
            col_span=2,
            column_header=True,
        ),
        TableCell(text="North", start_row_offset_idx=1, end_row_offset_idx=2, start_col_offset_idx=0, end_col_offset_idx=1),
        TableCell(text="42", start_row_offset_idx=1, end_row_offset_idx=2, start_col_offset_idx=1, end_col_offset_idx=2),
    ]
    table = doc.add_table(TableData(num_rows=2, num_cols=2, table_cells=cells), caption=caption)
    table.captions.append(doc.add_text(DocItemLabel.CAPTION, "Source: survey", parent=table).get_ref())
    doc.add_table(TableData(num_rows=0, num_cols=0))
    doc.add_text(DocItemLabel.TEXT, "   ")

    body = tostring(docling_to_body(doc, Extractor(output_format="xml", links=True, formatting=True)), encoding="unicode")
    assert '<head rend="h1">Main title</head>' in body
    assert "Running header" not in body
    assert "<code rend=\"python\">print('hello')</code><code>plain</code>" in body
    assert '<list rend="ol"><item>first</item><item>second</item></list>' in body
    assert '<list rend="ol"><item>loose</item></list>' in body
    assert '<p>See <ref target="https://example.org/"><hi rend="#b"><hi rend="#i">the docs</hi></hi></ref>.</p>' in body
    assert '<p><ref target="https://example.org/start">linked start</ref></p>' in body
    assert '<p><ref target="https://example.org/1">one</ref> <ref target="https://example.org/2">two</ref> nested</p>' in body
    assert "<p>Table 1: sales</p><p>Source: survey</p><table>" in body
    assert body.count("Table 1: sales") == 1
    assert '<row><cell role="head">Region</cell><cell role="head"/></row><row><cell>North</cell><cell>42</cell></row>' in body
    assert body.count("<table>") == 1
    assert "<p/>" not in body

    plain = tostring(docling_to_body(doc, Extractor(output_format="xml", tables=False)), encoding="unicode")
    assert "<p>See the docs.</p>" in plain
    assert "<table>" not in plain


@needs_docling
def test_pdf():
    data = make_pdf(PDF_PAGES)
    assert extract(data, output_format="markdown") == PDF_MARKDOWN
    document = bare_extraction(data, with_metadata=True, url="https://example.org/minutes.pdf")
    # no metadata from the PDF itself, the title is the first heading
    assert document.title == "Budget meeting"
    assert document.author is None
    assert document.hostname == "example.org"
    assert "Annual report" not in document.text


@needs_docling
def test_pdf_without_parsed_pages():
    "Without the parsed pages the native text items are used, their line height stands for the font."
    result = _convert(make_pdf(PDF_PAGES), "pdf", None)
    for page in result.pages:
        page.parsed_page = None
    text = "\n".join(elem.text for elem in pdf_to_body(result))
    assert "The committee met on Monday to discuss the budget for the coming year" in text
    assert "Annual report" not in text


@needs_docling
def test_corrupt_pdf(caplog):
    with caplog.at_level(logging.WARNING):
        assert extract(b"%PDF-1.4\nnot a PDF document") is None
    assert "document conversion failed" in caplog.text
