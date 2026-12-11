"""
Extraction from document formats other than HTML: PDF, DOCX, PPTX, ODT, ODP and EPUB.

The documents are converted with docling (optional dependency, ``pip install trafilatura[documents]``),
whose structure is mapped onto Trafilatura's internal XML, so that output formats, size checks,
deduplication and language filtering work as for HTML. Metadata are read from the document
properties (OOXML core.xml, ODF meta.xml, EPUB package file).

PDF files go through docling's model-free native pipeline, which yields one item per text line
without reading structure: lines are joined into paragraphs here, running headers and footers
are removed.
"""

import logging
import re
import zipfile
from collections import Counter, defaultdict
from datetime import date
from functools import cache
from importlib.util import find_spec
from io import BytesIO
from itertools import pairwise
from typing import Any, NamedTuple

from courlan import extract_domain
from lxml.etree import Element, SubElement, XMLParser, XMLSyntaxError, _Element, fromstring

from .metadata import check_authors
from .settings import Document, Extractor
from .utils import language_code, trim

LOGGER = logging.getLogger(__name__)

PDF_SIGNATURE = b"%PDF-"
ZIP_SIGNATURE = b"PK\x03\x04"
# a part that only this OOXML format holds
OOXML_PARTS = {"word/document.xml": "docx", "ppt/presentation.xml": "pptx"}
# ODF and EPUB declare their format in an uncompressed "mimetype" member
ZIP_MIMETYPES = {
    "application/vnd.oasis.opendocument.text": "odt",
    "application/vnd.oasis.opendocument.presentation": "odp",
    "application/epub+zip": "epub",
}
# docling InputFormat members
INPUT_FORMATS = {"pdf": "PDF", "docx": "DOCX", "pptx": "PPTX", "odt": "ODT", "odp": "ODP", "epub": "EPUB"}

# metadata parts are small, a larger member is skipped rather than read
MAX_META_SIZE = 2**20
META_PARSER = XMLParser(resolve_entities=False, no_network=True, remove_comments=True, remove_pis=True)
META_NAMESPACES = {
    "cp": "http://schemas.openxmlformats.org/package/2006/metadata/core-properties",
    "dc": "http://purl.org/dc/elements/1.1/",
    "dcterms": "http://purl.org/dc/terms/",
    "meta": "urn:oasis:names:tc:opendocument:xmlns:meta:1.0",
    "container": "urn:oasis:names:tc:opendocument:xmlns:container",
}
# XPath per field, the first one with a value wins
META_FIELDS = {
    "title": ("//dc:title",),
    "author": ("//dc:creator", "//meta:initial-creator"),
    "date": ("//dcterms:created", "//meta:creation-date", "//dc:date", "//dcterms:modified"),
    "description": ("//dc:description",),
    "language": ("//dc:language",),
    "sitename": ("//dc:publisher",),
    # OOXML and ODF keywords, EPUB subjects (an OOXML dc:subject is a subject line, not a tag)
    "tags": ("//cp:keywords", "//meta:keyword", "//opf:metadata/dc:subject"),
}
# office templates carry placeholder dates such as 1601-01-01, htmldate uses the same floor
MIN_DATE = "1995-01-01"
TAG_SEPARATORS = re.compile(r"[,;]")

# docling labels mapped to elements, see _add_item() for the others
SKIPPED_LABELS = {"page_header", "page_footer", "picture", "chart", "document_index", "comment_section"}
LIST_LABELS = {"list", "ordered_list"}
NO_SPACE_BEFORE = tuple(",.;:!?)]}%")


def sniff_document(data: Any) -> str | None:
    """Return the document format of binary input, or None for HTML and other input.

    Args:
        data: Input of bare_extraction(), bytes or a response object.
    """
    if hasattr(data, "data"):
        data = data.data
    if not isinstance(data, bytes):
        return None
    # the PDF header may follow a few bytes of whitespace
    if data[:1024].lstrip().startswith(PDF_SIGNATURE):
        return "pdf"
    if not data.startswith(ZIP_SIGNATURE):
        return None
    try:
        with zipfile.ZipFile(BytesIO(data)) as archive:
            names = set(archive.namelist())
            if "mimetype" in names:
                with archive.open("mimetype") as member:
                    return ZIP_MIMETYPES.get(member.read(100).decode("ascii", "ignore").strip())
            return next((fmt for part, fmt in OOXML_PARTS.items() if part in names), None)
    except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError):
        # truncated or encrypted archives
        return None


@cache
def documents_available() -> bool:
    "Whether the optional docling dependency is installed."
    return find_spec("docling") is not None


@cache
def _converter() -> Any:
    "One docling converter per process, imported lazily: docling takes about half a second to import."
    from docling.datamodel.base_models import InputFormat  # noqa: PLC0415
    from docling.datamodel.pipeline_options import NativePdfPipelineOptions  # noqa: PLC0415
    from docling.document_converter import DocumentConverter, PdfFormatOption  # noqa: PLC0415
    from docling.pipeline.native_pdf_pipeline import NativePdfPipeline  # noqa: PLC0415

    # PDF: text as encoded in the file, no layout, OCR or table models
    pdf_option = PdfFormatOption(pipeline_cls=NativePdfPipeline, pipeline_options=NativePdfPipelineOptions())
    return DocumentConverter(
        allowed_formats=[InputFormat[name] for name in INPUT_FORMATS.values()],
        format_options={InputFormat.PDF: pdf_option},
    )


def _convert(data: bytes, fmt: str, max_file_size: int | None) -> Any:
    "Convert the document with docling, returns the conversion result or None if it failed."
    from docling.datamodel.base_models import ConversionStatus, DocumentStream  # noqa: PLC0415

    result = _converter().convert(
        DocumentStream(name=f"document.{fmt}", stream=BytesIO(data)),
        raises_on_error=False,
        **({"max_file_size": max_file_size} if max_file_size else {}),
    )
    if result.status not in (ConversionStatus.SUCCESS, ConversionStatus.PARTIAL_SUCCESS):
        LOGGER.warning("document conversion failed: %s %s", result.status, [e.error_message for e in result.errors])
        return None
    return result


def _label(item: Any) -> str:
    return str(getattr(item.label, "value", item.label))


def _append(target: _Element, text: str, wrapper: _Element | None = None) -> None:
    "Append text, or a wrapper element holding it, after the content of target, separated by a space."
    sep = "" if text.startswith(NO_SPACE_BEFORE) or not (len(target) or target.text) else " "
    if len(target):
        last = target[-1]
        if wrapper is None:
            last.tail = f"{last.tail or ''}{sep}{text}"
            return
        last.tail = f"{last.tail or ''}{sep}" or None
    elif wrapper is None:
        target.text = f"{target.text or ''}{sep}{text}"
        return
    else:
        target.text = f"{target.text or ''}{sep}" or None
    target.append(wrapper)


def _append_text(target: _Element, item: Any, options: Extractor) -> None:
    "Append the text of a docling item to target, with links and formatting if they are requested."
    text = trim(item.text or "")
    if not text:
        return
    wrappers = []
    hyperlink = getattr(item, "hyperlink", None)
    if options.links and hyperlink:
        wrappers.append(Element("ref", target=str(hyperlink)))
    formatting = getattr(item, "formatting", None)
    if options.formatting and formatting is not None:
        wrappers.extend(
            Element("hi", rend=rend) for flag, rend in (("bold", "#b"), ("italic", "#i")) if getattr(formatting, flag)
        )
    if not wrappers:
        _append(target, text)
        return
    for outer, inner in pairwise(wrappers):
        outer.append(inner)
    wrappers[-1].text = text
    _append(target, text, wrappers[0])


def _add_table(doc: Any, item: Any, parent: _Element) -> None:
    "Convert a docling table, spanned cells are kept as empty cells so that the columns stay aligned."
    data = item.data
    if not data.num_rows or not data.num_cols:
        return
    # captions elsewhere in the document are converted where they stand
    for ref in item.captions:
        caption = ref.resolve(doc)
        if caption.parent is not None and caption.parent.cref == item.self_ref and (text := trim(caption.text)):
            SubElement(parent, "p").text = text
    table = SubElement(parent, "table")
    for row_idx, row in enumerate(data.grid):
        row_elem = SubElement(table, "row")
        for col_idx, cell in enumerate(row):
            cell_elem = SubElement(row_elem, "cell")
            if cell.column_header:
                cell_elem.set("role", "head")
            if cell.start_row_offset_idx == row_idx and cell.start_col_offset_idx == col_idx:
                cell_elem.text = trim(cell.text) or None


def _walk(doc: Any, node: Any, parent: _Element, options: Extractor) -> None:
    for ref in node.children:
        item = ref.resolve(doc)
        if str(getattr(item.content_layer, "value", "body")) == "body":
            _add_item(doc, item, parent, options)


def _add_item(doc: Any, item: Any, parent: _Element, options: Extractor) -> None:
    "Map a docling item onto Trafilatura's XML elements under parent."
    label = _label(item)
    if label in SKIPPED_LABELS:
        return
    if label in LIST_LABELS:
        # docling-core marks numbering on the group or on its items
        ordered = label == "ordered_list" or any(getattr(ref.resolve(doc), "enumerated", False) for ref in item.children[:1])
        list_elem = SubElement(parent, "list", rend="ol" if ordered else "ul")
        _walk(doc, item, list_elem, options)
    elif label == "inline":
        # runs of a paragraph with different formatting or links
        target = parent if parent.tag in ("item", "cell", "p", "head") else SubElement(parent, "p")
        for ref in item.children:
            child = ref.resolve(doc)
            if hasattr(child, "text"):
                _append_text(target, child, options)
            else:
                _add_item(doc, child, target, options)
    elif label == "table":
        if options.tables:
            _add_table(doc, item, parent)
    elif not hasattr(item, "text"):
        # other groups: sections, chapters, slides
        _walk(doc, item, parent, options)
    elif label == "list_item":
        # docling-core puts list items in a list group
        elem = SubElement(parent, "item")
        _append_text(elem, item, options)
        _walk(doc, item, elem, options)
    elif label in ("title", "section_header"):
        level = 1 if label == "title" else min(getattr(item, "level", 1) + 1, 6)
        elem = SubElement(parent, "head", rend=f"h{level}")
        _append_text(elem, item, options)
        # docling nests the content of a section under its header
        _walk(doc, item, parent, options)
    elif label == "code":
        code = SubElement(parent, "code")
        code.text = item.text
        language = str(getattr(item.code_language, "value", "") or "")
        if language and language.lower() != "unknown":
            code.set("rend", language.lower())
    else:
        elem = SubElement(parent, "p")
        _append_text(elem, item, options)
        _walk(doc, item, parent, options)


def _prune_empty(body: _Element) -> None:
    "Remove elements left without text, keeping table cells which hold the grid."
    for elem in reversed(list(body.iter("p", "head", "item", "list", "table", "row"))):
        if elem.tag != "row" and not "".join(elem.itertext()).strip() and (parent := elem.getparent()) is not None:
            parent.remove(elem)


def docling_to_body(doc: Any, options: Extractor) -> _Element:
    """Map a DoclingDocument onto Trafilatura's internal XML body.

    Args:
        doc: A docling_core DoclingDocument.
        options: Extraction options (links, formatting, tables).
    """
    body = Element("body")
    _walk(doc, doc.body, body, options)
    _prune_empty(body)
    return body


# PDF lines: share of the page height holding running headers and footers
PAGE_MARGIN = 0.1
# a running line repeats on at least this share of the pages, below one half
# for the alternating headers of odd and even pages
RUNNING_SHARE = 0.3
PAGE_NUMBER = re.compile(r"^\W*(?:page\s*)?\d+(?:\s*(?:/|of)\s*\d+)?\W*$", re.IGNORECASE)
DIGITS = re.compile(r"\d+")
# bullets and numbered items start a new paragraph
LIST_START = re.compile(r"^(?:[•▪◦‣●○■□–]|-\s|\(?\d{1,3}[.)]\s|\(?[a-z][.)]\s)")
SENTENCE_END = tuple(".!?:;")
# relative to the font size: vertical gap within a paragraph, indentation, short last line
MAX_LINE_GAP = 0.7
INDENT = 1.0
SHORT_LINE = 2.0
# relative to the body font size: smaller text is figure content, larger text a heading
MIN_FONT_RATIO = 0.6
HEADING_RATIO = 1.15
# relative difference in font size within a paragraph
FONT_TOLERANCE = 0.1
# line boxes of one font size differ by their glyphs: smaller without descenders or capitals,
# larger with tall symbols
SMALLER_GLYPHS = 1.3
TALLER_GLYPHS = 1.15
MAX_HEADING_LENGTH = 200
MAX_TOKEN_LENGTH = 30


class Line(NamedTuple):
    "A text line of a PDF page, coordinates in points from the top left corner."

    page: int
    left: float
    top: float
    right: float
    bottom: float
    page_height: float
    text: str
    font: str
    # font size estimate, see _font_sizes()
    size: float = 0.0


def _pdf_lines(result: Any) -> list[Line]:
    "The text lines in the order of the parser: line cells of the parsed pages, else the native text items."
    lines = []
    for page in result.pages:
        if page.parsed_page is None or page.size is None:
            continue
        for cell in page.parsed_page.textline_cells:
            if text := trim(cell.text):
                bbox = cell.rect.to_bounding_box().to_top_left_origin(page.size.height)
                lines.append(Line(page.page_no, bbox.l, bbox.t, bbox.r, bbox.b, page.size.height, text, cell.font_name))
    if lines:
        return lines
    # the native pipeline gives each text item a provenance, without font names: the line height stands for the font
    doc = result.document
    for item in doc.texts:
        prov = item.prov[0]
        page_height = doc.pages[prov.page_no].size.height
        bbox = prov.bbox.to_top_left_origin(page_height)
        text = trim(item.text)
        lines.append(Line(prov.page_no, bbox.l, bbox.t, bbox.r, bbox.b, page_height, text, f"{bbox.b - bbox.t:.1f}"))
    return [line for line in lines if line.text]


def _cluster_sizes(heights: Counter[float]) -> dict[float, float]:
    "Map the line heights of a font to font sizes, anchored at the most frequent heights."
    anchors: list[float] = []
    sizes = {}
    for height, _ in heights.most_common():
        size = next((a for a in anchors if a / SMALLER_GLYPHS <= height <= a * TALLER_GLYPHS), None)
        if size is None:
            anchors.append(height)
            size = height
        sizes[height] = size
    return sizes


def _font_sizes(lines: list[Line]) -> tuple[list[Line], float]:
    """Estimate the font size of the lines: PDF font names do not hold the size, and the box of
    a line also depends on its glyphs (descenders, tall symbols). The line heights of a font are
    grouped, a group stands for one size. Returns the lines with their size and the size of the
    running text, the one with the most characters."""
    heights: defaultdict[str, Counter[float]] = defaultdict(Counter)
    for line in lines:
        heights[line.font][round(line.bottom - line.top, 1)] += len(line.text)
    sizes = {font: _cluster_sizes(counts) for font, counts in heights.items()}
    lines = [line._replace(size=sizes[line.font][round(line.bottom - line.top, 1)]) for line in lines]
    chars: Counter[float] = Counter()
    for line in lines:
        chars[line.size] += len(line.text)
    return lines, chars.most_common(1)[0][0] if chars else 0.0


def _in_margin(line: Line) -> bool:
    return line.bottom < PAGE_MARGIN * line.page_height or line.top > (1 - PAGE_MARGIN) * line.page_height


def _remove_running_lines(lines: list[Line]) -> list[Line]:
    "Drop page numbers and the lines repeated in the top or bottom margin of the pages."
    pages: defaultdict[str, set[int]] = defaultdict(set)
    for line in lines:
        if _in_margin(line):
            pages[DIGITS.sub("0", line.text.lower())].add(line.page)
    num_pages = len({line.page for line in lines})
    threshold = max(2, RUNNING_SHARE * num_pages)
    return [
        line
        for line in lines
        if not (
            _in_margin(line) and (PAGE_NUMBER.match(line.text) or len(pages[DIGITS.sub("0", line.text.lower())]) >= threshold)
        )
    ]


def _continues(paragraph: list[Line], line: Line) -> bool:
    "Whether the line continues the paragraph."
    prev = paragraph[-1]
    # a word hyphenated at the end of the line, the next line may hold taller glyphs
    if prev.text.endswith("-") and line.text[:1].islower():
        return True
    if LIST_START.match(line.text) or abs(line.size - prev.size) > FONT_TOLERANCE * max(line.size, prev.size):
        return False
    height = prev.size
    sentence_end = prev.text.endswith(SENTENCE_END)
    # another cell on the same line
    if line.page == prev.page and abs(line.top - prev.top) < 0.3 * height and line.left >= prev.right:
        return True
    if line.page == prev.page and -0.3 * height <= line.top - prev.bottom <= MAX_LINE_GAP * height:
        if not sentence_end or len(paragraph) == 1:
            return True
        # after a sentence: indentation of the next line, or a short last line
        left = min(item.left for item in paragraph)
        right = max(item.right for item in paragraph)
        return line.left - left <= INDENT * height and prev.right >= right - SHORT_LINE * height
    # column or page break in the middle of a sentence
    return not sentence_end and line.text[:1].islower()


def _join(text: str, line: str) -> str:
    "Join a line to the text of a paragraph, repairing hyphenation."
    if text.endswith("-") and len(text) > 1 and text[-2].isalnum():
        # hyphenated word, else a compound such as "20-Minuten-Fans"
        return text[:-1] + line if line[:1].islower() else text + line
    return f"{text} {line}"


def _is_heading(text: str, size: float, body_size: float) -> bool:
    "Larger text, short, not ending a sentence: no lowercase start (continued sentence) or long token (code)."
    return (
        size >= HEADING_RATIO * body_size
        and len(text) <= MAX_HEADING_LENGTH
        and not text.endswith(SENTENCE_END)
        and not text[0].islower()
        and max(len(token) for token in text.split()) <= MAX_TOKEN_LENGTH
    )


def pdf_to_body(result: Any) -> _Element:
    """Rebuild paragraphs and headings from the text lines of docling's native PDF pipeline.

    Args:
        result: The docling ConversionResult of the NativePdfPipeline.
    """
    lines, body_size = _font_sizes(_pdf_lines(result))
    lines = [line for line in _remove_running_lines(lines) if line.size >= MIN_FONT_RATIO * body_size]
    paragraphs: list[list[Line]] = []
    for line in lines:
        if paragraphs and _continues(paragraphs[-1], line):
            paragraphs[-1].append(line)
        else:
            paragraphs.append([line])
    body = Element("body")
    for paragraph in paragraphs:
        text = paragraph[0].text
        for line in paragraph[1:]:
            text = _join(text, line.text)
        if _is_heading(text, paragraph[0].size, body_size):
            SubElement(body, "head", rend="h2").text = text
        else:
            SubElement(body, "p").text = text
    return body


def _member(archive: zipfile.ZipFile, name: str) -> _Element | None:
    "Parse a small XML member of the archive, None if it is missing, too large or invalid."
    try:
        if archive.getinfo(name).file_size > MAX_META_SIZE:
            return None
        with archive.open(name) as member:
            return fromstring(member.read(MAX_META_SIZE + 1), parser=META_PARSER)
    except (KeyError, XMLSyntaxError, zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError, ValueError):
        return None


def _metadata_part(archive: zipfile.ZipFile, fmt: str) -> _Element | None:
    "The XML part holding the document properties."
    if fmt in ("docx", "pptx"):
        return _member(archive, "docProps/core.xml")
    if fmt in ("odt", "odp"):
        return _member(archive, "meta.xml")
    # EPUB: the container names the package file
    container = _member(archive, "META-INF/container.xml")
    if container is None:
        return None
    paths = container.xpath("//container:rootfile/@full-path", namespaces=META_NAMESPACES)
    return _member(archive, str(paths[0])) if paths else None


def _values(part: _Element, paths: tuple[str, ...]) -> list[str]:
    namespaces = {**META_NAMESPACES, "opf": "http://www.idpf.org/2007/opf"}
    for path in paths:
        values = [text for elem in part.xpath(path, namespaces=namespaces) if (text := trim("".join(elem.itertext())))]
        if values:
            return values
    return []


def _check_date(value: str, options: Extractor) -> str | None:
    "Keep an ISO date within the plausible range."
    try:
        day = date.fromisoformat(value[:10])
    except ValueError:
        return None
    iso = day.isoformat()
    max_date = str(options.date_params.get("max_date") or "9999-12-31")[:10]
    return iso if MIN_DATE <= iso <= max_date else None


def extract_document_metadata(data: bytes, fmt: str, url: str | None, options: Extractor) -> Document:
    """Read title, author, date, description, language, publisher and tags from the document properties.

    Args:
        data: The document as bytes.
        fmt: Format returned by sniff_document().
        url: URL of the document.
        options: Extraction options (author blacklist, max date).
    """
    document = Document(url=url, hostname=extract_domain(url, fast=True) if url else None)
    # PDF metadata (XMP) are not part of docling's output
    if fmt == "pdf":
        return document
    try:
        with zipfile.ZipFile(BytesIO(data)) as archive:
            part = _metadata_part(archive, fmt)
    except (zipfile.BadZipFile, OSError):
        part = None
    if part is None:
        return document
    fields = {name: _values(part, paths) for name, paths in META_FIELDS.items()}
    document.title = fields["title"][0] if fields["title"] else None
    if fields["author"]:
        author = "; ".join(fields["author"])
        document.author = check_authors(author, options.author_blacklist) if options.author_blacklist else author
    if fields["date"]:
        document.date = _check_date(fields["date"][0], options)
    document.description = fields["description"][0] if fields["description"] else None
    document.language = language_code(fields["language"][0]) if fields["language"] else None
    document.sitename = fields["sitename"][0] if fields["sitename"] else None
    tags = [trim(tag) for value in fields["tags"] for tag in TAG_SEPARATORS.split(value)]
    document.tags = list(dict.fromkeys(tag for tag in tags if tag))
    return document


def extract_document(data: Any, fmt: str, url: str | None, options: Extractor) -> tuple[Document, _Element]:
    """Convert a document and map it onto Trafilatura's data structures.

    Args:
        data: The document, as bytes or a response object.
        fmt: Format returned by sniff_document().
        url: URL of the document.
        options: Extraction options.

    Returns:
        The metadata (empty unless options.with_metadata is set) and the body.

    Raises:
        ValueError: The document is too large or could not be converted.
    """
    if hasattr(data, "data"):
        data = data.data
    if options.max_file_size and len(data) > options.max_file_size:
        LOGGER.error("document too large: %s %s", len(data), options.source)
        raise ValueError
    result = _convert(data, fmt, options.max_file_size)
    if result is None:
        raise ValueError
    body = pdf_to_body(result) if fmt == "pdf" else docling_to_body(result.document, options)
    if not options.with_metadata:
        return Document(), body
    document = extract_document_metadata(data, fmt, url, options)
    # title fallback: the first heading
    if not document.title and (head := body.find(".//head")) is not None:
        document.title = trim("".join(head.itertext())) or None
    return document, body
