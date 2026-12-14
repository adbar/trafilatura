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
from trafilatura.documents import docling_to_body, documents_available, extract_document_metadata, sniff_document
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
