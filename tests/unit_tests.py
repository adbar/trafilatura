# pylint:disable-msg=I1101,W1401
"""
Unit tests for the trafilatura library.
"""

import importlib
import json
import logging
import pkgutil
import re
import sys
import time
from copy import copy, deepcopy
from datetime import datetime
from functools import _lru_cache_wrapper, partial
from os import path
from unittest.mock import patch

import pytest
from lxml import etree, html

try:
    from cchardet import detect
except ImportError:
    from charset_normalizer import detect

import trafilatura.htmlprocessing
import trafilatura.xpaths as xp
from trafilatura import bare_extraction, baseline, core, external, extract, extract_with_metadata, xml
from trafilatura import main_extractor as me
from trafilatura.baseline import html2txt, page_text
from trafilatura.deduplication import LRU_TEST, LRUCache, _punct_tbl
from trafilatura.external import sanitize_tree, try_readability
from trafilatura.htmlprocessing import convert_tags, tree_cleaning
from trafilatura.main_extractor import (
    _span,
    extract_content,
    handle_formatting,
    handle_image,
    handle_lists,
    handle_paragraphs,
    handle_quotes,
    handle_table,
    handle_textelem,
    handle_titles,
    prune_unwanted_sections,
    recover_wild_text,
)
from trafilatura.meta import reset_caches
from trafilatura.metadata import Document
from trafilatura.readability_lxml import Document as ReadabilityDocument
from trafilatura.readability_lxml import is_probably_readerable
from trafilatura.settings import MANUALLY_CLEANED, TAG_CATALOG, use_config
from trafilatura.utils import (
    INVALID_XML_CHARREFS,
    INVALID_XML_CHARS,
    LANGID_FLAG,
    detect_encoding,
    get_html_parser,
    is_dubious_html,
    is_image_file,
    language_classifier,
    line_processing,
    load_html,
    normalize_unicode,
    remove_control_characters,
    repair_faulty_html,
    sanitize,
    textfilter,
    trim,
)

logging.basicConfig(stream=sys.stdout, level=logging.DEBUG)


TEST_DIR = path.abspath(path.dirname(__file__))
RESOURCES_DIR = path.join(TEST_DIR, "resources")
SAMPLE_META = Document()

ZERO_CONFIG = use_config()  # fresh copy: must not mutate the package-global DEFAULT_CONFIG
ZERO_CONFIG["DEFAULT"]["MIN_OUTPUT_SIZE"] = "0"
ZERO_CONFIG["DEFAULT"]["MIN_EXTRACTED_SIZE"] = "0"

NEW_CONFIG = use_config(filename=path.join(RESOURCES_DIR, "newsettings.cfg"))


_INTRO = "enough intro text here for extraction"


def _extract_doc(body, *, intro=True, **kwargs):
    "Wrap body in an article doc and extract; config defaults to ZERO_CONFIG (min-sizes 0)."
    kwargs.setdefault("config", ZERO_CONFIG)
    inner = f"<p>{_INTRO}</p>{body}" if intro else body
    return extract(f"<html><body><article>{inner}</article></body></html>", **kwargs)


def _table_md(table, **kwargs):
    return _extract_doc(table, output_format="markdown", include_tables=True, **kwargs)


def _table_txt(table):
    return _extract_doc(table, intro=False, output_format="txt", fast=True, include_tables=True)


def _md_inline(body, **kwargs):
    return _extract_doc(body, output_format="markdown", include_formatting=True, **kwargs) or ""


def _md(body, include_formatting=True):
    "Serialize an XML snippet to markdown (or plain text), stripped."
    return xml.xmltotxt(etree.fromstring(body), include_formatting=include_formatting).strip()


def _xpath_hits(xpaths, attrs, tag="div"):
    "Whether any of the expressions selects a <tag attrs> wrapping a paragraph."
    root = etree.fromstring(f"<html><body><{tag} {attrs}><p>content</p></{tag}></body></html>")
    return any(len(x(root)) > 0 for x in xpaths)


def _handle_table(table, recall=False):
    return handle_table(html.fromstring(table), TAG_CATALOG, core.Extractor(recall=recall))


MOCK_PAGES = {
    "http://exotic_tags": "exotic_tags.html",
}


@pytest.fixture
def options():
    "A fresh Extractor per test (never a shared, mutable module global)."
    return core.Extractor()


@pytest.fixture(params=[False, True], ids=["full", "fast"])
def fast(request):
    "With and without the fallback extractors."
    return request.param


def load_mock_page(url, xml_flag=False, langcheck=None, tei_output=False):
    """load mock page from samples"""
    try:
        with open(path.join(TEST_DIR, "resources", MOCK_PAGES[url]), encoding="utf-8") as inputf:
            htmlstring = inputf.read()
    # encoding/windows fix for the tests
    except UnicodeDecodeError:
        # read as binary
        with open(path.join(TEST_DIR, "resources", MOCK_PAGES[url]), "rb") as inputf:
            htmlbinary = inputf.read()
        guessed_encoding = detect(htmlbinary)["encoding"]
        if guessed_encoding is not None:
            try:
                htmlstring = htmlbinary.decode(guessed_encoding)
            except UnicodeDecodeError:
                htmlstring = htmlbinary
        else:
            print("Encoding error")
    if xml_flag:
        output_format = "xml"
    elif tei_output:
        output_format = "xmltei"
    else:
        output_format = "txt"
    return extract(htmlstring, url, record_id="0000", output_format=output_format, target_language=langcheck)


def test_trim():
    """test string trimming"""
    assert trim("	Test  ") == "Test"
    assert trim("\t\tTest  Test\r\n") == "Test Test"
    # input that is not a string gives an empty string
    assert trim(None) == ""  # type: ignore[arg-type]
    my_elem = etree.Element("body")
    my_elem.text = "Test Text"
    assert textfilter(my_elem) is False
    # my_elem.text = 'Tags: Arbeit, Urlaub'
    my_elem.text = "Instagram"
    assert textfilter(my_elem) is True
    my_elem.text = "\t\t"
    assert textfilter(my_elem) is True
    # sanitize logic
    assert sanitize(None) is None
    # non-breaking spaces
    assert sanitize("Test&nbsp;Text") == "Test Text"


def test_reset_caches(monkeypatch):
    "reset_caches() must clear every functools cache found in trafilatura modules (bar the costly _punct_tbl)."
    caches = {
        id(obj): obj
        for info in pkgutil.iter_modules(trafilatura.__path__)
        for obj in vars(importlib.import_module(f"trafilatura.{info.name}")).values()
        if isinstance(obj, _lru_cache_wrapper) and obj is not _punct_tbl and obj.__module__ != "urllib.parse"
    }
    cleared = set()
    for key, fn in caches.items():
        monkeypatch.setattr(fn, "cache_clear", partial(cleared.add, key), raising=False)
    LRU_TEST.put("k", 1)
    reset_caches()
    assert [fn.__qualname__ for key, fn in caches.items() if key not in cleared] == []
    assert not LRU_TEST.cache


def test_remove_control_characters():
    "Printable text and whitespace pass through, other non-printables are dropped."
    for text in ("plain text", "a\nb\tc\u00a0d\u2028e", ""):
        assert remove_control_characters(text) == text
    assert remove_control_characters("a\nb\x07c\u200bd") == "a\nbcd"
    assert remove_control_characters("\x00\x07") == ""
    # zero-width non-joiner and joiner are kept (Persian, Indic scripts, emoji)
    for text in ("نگاه\u200cها", "क्\u200dष", "\U0001f469\u200d\U0001f4bb"):
        assert remove_control_characters(text) == text
    assert remove_control_characters("a\u200cb\x07\u200dc") == "a\u200cb\u200dc"
    # end to end, see issue #1056
    page = "<html><body><article><p>" + "نگاه\u200cها " * 30 + "</p></article></body></html>"
    for fmt in ("txt", "markdown", "xml", "json"):
        assert "نگاه\u200cها" in extract(page, output_format=fmt)
    # drop paragraphs / lines made only of zero-width characters (TXT and XML)
    page = (
        "<html><body><article>"
        "<p>hello world this is a long enough paragraph for extraction to work properly yes</p>"
        "<p>\u200c\u200d</p>"
        "<p>" + "نگاه\u200cها " * 20 + "</p>"
        "</article></body></html>"
    )
    txt = extract(page, output_format="txt")
    assert "\u200c\u200d" not in txt
    assert "نگاه\u200cها" in txt
    xml = extract(page, output_format="xml")
    assert "<p>\u200c\u200d</p>" not in xml
    assert "نگاه\u200cها" in xml


@pytest.mark.parametrize(
    "line,preserve_space,trailing_space,expected",
    [
        ("  Test \t text\n", False, False, "Test text"),
        ("a\nb.\nc", False, False, "a b. c"),
        ("a&nbsp;b&#10;c&#13;d", False, False, "a b c d"),
        ("a\u2028b\u00a0c\u3000d", False, False, "a b c d"),
        ("a\x07b\u200bc", False, False, "abc"),
        (" \t\n\u00a0", False, False, None),
        ("&nbsp;", False, False, None),
        ("\x07", False, False, None),
        ("  keep \n  spacing\x07 ", True, False, "  keep \n  spacing "),
        ("&nbsp;x&#10;", True, False, "\u00a0x\n"),
        (" a  b\n", False, True, " a b "),
        ("a  b", False, True, "a b"),
        ("\ta b", False, True, " a b"),
        (" ", False, True, None),
        # text made only of zero-width joiners is dropped (invisible lines)
        ("\u200c\u200d", False, False, None),
        ("\u200c \u200d", False, False, None),
        ("نگاه\u200cها", False, False, "نگاه\u200cها"),
        ("\u200c\u200d", True, False, None),
        ("  \u200c\u200d  ", True, False, None),
    ],
)
def test_line_processing(line, preserve_space, trailing_space, expected):
    "Space entities are decoded, control characters dropped, spaces collapsed unless preserved, empty lines pruned."
    assert line_processing(line, preserve_space, trailing_space) == expected


def test_input(options):
    """test if loaded strings/trees are handled properly"""
    teststring = "高山云雾出好茶".encode()
    assert detect_encoding(teststring) == ["utf-8"]
    teststring = "高山云雾出好茶".encode("gb18030")
    assert "gb18030" in detect_encoding(teststring)
    assert "gb18030" in detect_encoding(teststring * 1000)

    assert is_dubious_html("This is a string.") is True

    htmlstring = "<!DOCTYPE html PUBLIC />\n<html></html>"
    beginning = htmlstring[:50].lower()
    assert repair_faulty_html(htmlstring, beginning) == "\n<html></html>"

    htmlstring = "<html>\n</html>"
    beginning = htmlstring[:50].lower()
    assert repair_faulty_html(htmlstring, beginning) == htmlstring

    htmlstring = "<html/>\n</html>"
    beginning = htmlstring[:50].lower()
    assert repair_faulty_html(htmlstring, beginning) == "<html>\n</html>"

    htmlstring = '<!DOCTYPE html>\n<html lang="en-US"/>\n<head/>\n<body/>\n</html>'
    beginning = htmlstring[:50].lower()
    assert repair_faulty_html(htmlstring, beginning) == '<!DOCTYPE html>\n<html lang="en-US">\n<head/>\n<body/>\n</html>'

    htmlstring = "<!DOCTYPE html><html><head></head><body>Foo <br/> Bar</body></html>"
    beginning = htmlstring[:50].lower()
    assert repair_faulty_html(htmlstring, beginning) == "<!DOCTYPE html><html><head></head><body>Foo <br/> Bar</body></html>\n"

    # XML-illegal chars are stripped pre-parse (see utils.INVALID_XML_CHARS)
    htmlstring = "<html><body><p>a\x00b\x1dc￾￿d</p>\t<p>keep\tme</p></body></html>"
    assert repair_faulty_html(htmlstring, htmlstring[:50].lower()) == "<html><body><p>abcd</p>\t<p>keep\tme</p></body></html>"
    page = (
        "<html><body><article>"
        + "<p>Long enough article paragraph\x1d for baseline￿ to trigger.</p>" * 3
        + "</article></body></html>"
    )
    assert baseline(page)[2] > 0  # no ValueError, control chars stripped
    assert extract(page, fast=True) is not None

    with pytest.raises(TypeError) as err:
        assert load_html(123) is None
    assert "incompatible" in str(err.value)

    assert load_html("<html><body>ÄÖÜ</body></html>") is not None
    assert load_html('<?xml version="1.0" encoding="utf-8"?><html><body><p>ABC</p></body></html>') is not None
    assert load_html(b"<html><body>\x2f\x2e\x9f</body></html>") is not None
    assert load_html("<html><body>\x2f\x2e\x9f</body></html>".encode("latin-1")) is not None
    # assert load_html(b'0'*int(10e3)) is None
    # old: with pytest.raises(TypeError) as err:
    assert extract(None, "url", "0000", target_language=None) is None
    # GZip
    with open(path.join(RESOURCES_DIR, "webpage.html.gz"), "rb") as gzfile:
        myinput = gzfile.read()
    assert "Long story short," in extract(myinput)

    # responses exposing a .data attribute are unwrapped
    class _RespLike:
        data = b"<html><body><p>response data</p></body></html>"

    assert load_html(_RespLike()) is not None

    # unicode normalization
    assert normalize_unicode("A\u0308ffin") != "A\u0308ffin"
    testresult = extract("<html><body><p>A\u0308ffin</p></body></html>", config=ZERO_CONFIG)
    assert testresult != "A\u0308ffin"
    assert testresult == "Äffin"
    options = core.Extractor(source="test\udcc3this")
    assert options.source == "test?this"

    # output format
    assert "ABC" in extract("<html><body><p>ABC</p></body></html>", output_format="xml")
    with pytest.raises(ValueError):
        assert extract("<html><body><p>ABC</p></body></html>", output_format="xyz") is not None
    assert bare_extraction("<html><body><p>ABC</p></body></html>", output_format="python").text == "ABC"
    with pytest.raises(ValueError):
        assert bare_extraction("<html><body><p>ABC</p></body></html>", output_format="xyz") is not None

    # text elements
    elem = etree.Element("p")
    elem.text = "text"
    assert handle_textelem(elem, [], options).text == "text"
    elem = etree.Element("unexpected")
    elem.text = "text"
    assert handle_textelem(elem, [], options) is None


_HEADBITS = '<meta charset="utf-8"><title>Some title</title>'
_PARA = "<p>Alpha body paragraph with enough plain text to matter here.</p>"

# the HTML5 semantic sectioning elements libxml2 fails to close the
# implied head on (26-tag sweep, see load_html head relocation)
_SEMANTIC_TAGS = ["main", "header", "footer", "nav", "article", "section", "aside", "figure"]


def _implied_head_doc(inner: str) -> str:
    # document with no explicit <head>/<body> tags (danluu.com's shape)
    return f"<!DOCTYPE html><html>{_HEADBITS}{inner}"


@pytest.mark.parametrize("tag", _SEMANTIC_TAGS)
def test_semantic_element_relocated_to_body(tag):
    "flow content mis-nested in an implied <head> is relocated to <body> at parse time"
    tree = load_html(_implied_head_doc(f"<{tag}>{_PARA}</{tag}>"))
    element = tree.find(f".//{tag}")
    assert element is not None
    assert element.getparent().tag == "body"
    # head keeps exactly its head content
    assert [child.tag for child in tree.find("head")] == ["meta", "title"]


@pytest.mark.parametrize("tag", ["main", "header", "article", "section"])
def test_relocated_content_survives_cleaning(tag):
    "relocated content survives tree_cleaning instead of being deleted with <head>"
    # footer/nav/aside/figure are excluded here because tree_cleaning
    # prunes those tags wherever they sit (MANUALLY_CLEANED),
    # independently of this defect
    tree = load_html(_implied_head_doc(f"<{tag}>{_PARA}</{tag}>"))
    cleaned = tree_cleaning(deepcopy(tree), core.Extractor())
    assert "Alpha body paragraph" in cleaned.text_content()


def test_head_content_not_relocated():
    "title/meta/style/link/script stay in <head>; only flow content moves"
    doc = _implied_head_doc(
        f'<style>p{{color:red}}</style><link rel="icon" href="data:,"><main>{_PARA}</main><script>var x = 1;</script>'
    )
    tree = load_html(doc)
    assert [child.tag for child in tree.find("head")] == ["meta", "title", "style", "link", "script"]
    assert tree.find("head").find("title").text == "Some title"
    assert [child.tag for child in tree.find("body")] == ["main"]


def test_explicit_head_document_unchanged():
    "a well-formed document parses to the same structure as its implied-head twin"
    explicit = f"<!DOCTYPE html><html><head>{_HEADBITS}</head><body><main>{_PARA}</main></body></html>"
    for doc in (explicit, _implied_head_doc(f"<main>{_PARA}</main>")):
        tree = load_html(doc)
        assert tree.find(".//main").getparent().tag == "body"
        assert [child.tag for child in tree.find("head")] == ["meta", "title"]
        cleaned = tree_cleaning(deepcopy(tree), core.Extractor())
        assert "Alpha body paragraph" in cleaned.text_content()


def test_explicit_head_with_misnested_content_repaired():
    "flow content written inside an explicit <head> is relocated as well"
    # invalid HTML, which browsers also recover from by closing the head
    doc = (
        f"<!DOCTYPE html><html><head><title>T</title><main>{_PARA}</main></head>"
        "<body><p>Trailing body paragraph.</p></body></html>"
    )
    tree = load_html(doc)
    assert [child.tag for child in tree.find("body")] == ["main", "p"]


def test_relocated_siblings_keep_order():
    "relocated siblings keep document order at the front of an existing body"
    doc = _implied_head_doc(f"<header>Site header</header><main>{_PARA}</main><p>Trailing para.</p>")
    tree = load_html(doc)
    assert [child.tag for child in tree.find("body")] == ["header", "main", "p"]


def test_text_after_relocated_elements_keeps_its_place():
    "text that follows relocated elements in the source stays after them"
    # libxml2 2.14+ closes the head at such text and makes it the body's
    # leading text; older versions (e.g. 2.11.9, bundled in lxml's Windows
    # wheels) wrap it in an implied <p> inside the body
    tree = load_html(_implied_head_doc(f"<header>Site header</header>Middle text<main>{_PARA}</main>"))
    text = tree.find("body").text_content()
    assert text.index("Site header") < text.index("Middle text") < text.index("Alpha body")

    tree = load_html(_implied_head_doc(f"<main>{_PARA}</main>Trailing text"))
    text = tree.find("body").text_content()
    assert text.index("Alpha body") < text.index("Trailing text")


def test_extract_recovers_implied_head_article():
    "end-to-end: article and footnote text are extracted from an implied-head document"
    doc = _implied_head_doc(
        "<main><article><h1>On implied heads</h1>"
        "<p>Documents that omit the head and body tags are valid HTML5, "
        "and hand-written sites in that style are common enough that an "
        "extractor cannot treat the shape as an error.</p>"
        '<div class="footnotes"><ol><li id="fn1"><p>The footnote that '
        "qualifies the claim above and must survive extraction."
        "</p></li></ol></div>"
        "</article></main>"
    )
    out = extract(doc, url="https://example.org/implied") or ""
    assert "extractor cannot treat the shape as an error" in out
    assert "qualifies the claim above" in out


def test_extract_recovers_implied_head_article_before_a_list():
    "end-to-end: an implied-head article followed by a list in <body> is extracted"
    # without the repair, <head> goes with the article in it while the list
    # stays in <body>, and the list is all that gets extracted
    items = "".join(
        f"<li><p>Reader comment {number}: I tried this on my own site and saw the same "
        "behaviour, which surprised me because the page renders fine in every browser.</p></li>"
        for number in range(3)
    )
    doc = _implied_head_doc(
        "<main><article><h1>On implied heads</h1>"
        "<p>Documents that omit the head and body tags are valid HTML5, and hand-written sites "
        "in that style are common enough that an extractor cannot treat the shape as an error.</p>"
        "<p>The second paragraph carries the argument further with more plain prose about parsing, "
        "so that the article is clearly the main content of the page.</p>"
        "<p>A third paragraph closes the article with a remark about libxml2 and its implied head.</p>"
        f"</article></main><ul>{items}</ul>"
    )
    for options in ({}, {"fast": True}, {"favor_recall": True}):
        out = extract(doc, url="https://example.org/implied", **options) or ""
        assert "extractor cannot treat the shape as an error" in out


def test_document_isolation():
    "Documents must not share a mutable Element default (thread-safety / correctness)."
    d1, d2 = Document(), Document()
    assert d1.body is not d2.body
    assert d1.commentsbody is not d2.commentsbody
    assert d1.body.tag == "body"
    assert len(d1.body) == 0


def test_html_parser_per_call():
    "Each call gets its own lxml parser: a shared one crashes concurrent extractions (#925)."
    assert get_html_parser() is not get_html_parser()
    # same configuration as before
    tree = load_html("<html><body><!-- comment --><p id='x'>Text</p></body></html>")
    assert tree is not None
    assert isinstance(tree, html.HtmlElement)
    assert tree.xpath("//comment()") == []


def test_xmltocsv():
    doc = Document()
    doc.body = etree.fromstring("<xml/>")
    doc.commentsbody = etree.fromstring("<xml/>")
    assert (
        xml.xmltocsv(doc, False)
        == "null\tnull\tnull\tnull\tnull\tnull\tnull\tnull\tnull\tnull\tnull\tnull\tnull\tnull\tnull\tnull\tnull\tnull\r\n"
    )

    doc.title = "Test title"
    doc.url = "https://example.org"
    doc.hostname = "example.org"
    doc.id = "1"
    doc.license = "CC BY-SA"
    doc.image = "https://example.org/image.jpg"
    doc.pagetype = "article"
    text = "Test text"
    comments = "Test comment"
    doc.body = etree.fromstring(f"<p>{text}</p>")
    doc.commentsbody = etree.fromstring(f"<p>{comments}</p>")

    target = "https://example.org\t1\tnull\texample.org\tTest title\thttps://example.org/image.jpg\tnull\tTest text\tTest comment\tCC BY-SA\tarticle\tnull\tnull\tnull\tnull\tnull\tnull\tnull\r\n"

    assert xml.xmltocsv(doc, False) == target

    mystring = "<html><body><p>ÄÄÄÄÄÄÄÄÄÄÄÄÄÄ</p></body></html>"
    assert extract(mystring, output_format="csv", config=ZERO_CONFIG) is not None
    csv_result = extract(mystring, output_format="csv", include_comments=False, config=ZERO_CONFIG)
    # columns: url, id, fingerprint, hostname, title, image, date, text,
    # comments, license, pagetype, author, description, sitename,
    # categories, tags, language, filedate
    assert csv_result.split("\t")[8] == "null"


@pytest.mark.parametrize("output_format", ["markdown", "txt", "xml", "html", "xmltei", "csv", "json", "xmltocsv"])
def test_metadata_fields_same_across_formats(output_format):
    """The same metadata fields appear in every output format (issue #1123)."""
    if output_format == "xmltocsv":
        # appended CSV columns carry the metadata values, lists joined with ';'
        doc = Document()
        doc.body = etree.fromstring("<p>Test text</p>")
        doc.commentsbody = etree.fromstring("<xml/>")
        doc.author = "Jane Doe"
        doc.description = "A description"
        doc.sitename = "Example"
        doc.categories = ["news", "tech"]
        doc.tags = ["a", "b"]
        doc.language = "en"
        doc.filedate = "2026-11-11"
        fields = xml.xmltocsv(doc, False).rstrip("\r\n").split("\t")
        assert fields[11:] == ["Jane Doe", "A description", "Example", "news;tech", "a;b", "en", "2026-11-11"]
        return
    html = (
        '<html><head><meta property="og:image" content="https://example.org/a.jpg">'
        '<meta property="og:type" content="article"></head><body><article><p>'
        + "This is a perfectly ordinary English sentence about the weather today. " * 20
        + "</p></article></body></html>"
    )
    today = datetime.now().astimezone().strftime("%Y-%m-%d")
    result = extract(html, output_format=output_format, with_metadata=True)
    if output_format in ("markdown", "txt"):
        assert "image: https://example.org/a.jpg" in result
        assert "pagetype: article" in result
        assert f'filedate: "{today}"' in result
        if LANGID_FLAG:
            assert "language: en" in result
    elif output_format == "xml":
        assert 'image="https://example.org/a.jpg"' in result
        assert 'pagetype="article"' in result
        assert f'filedate="{today}"' in result
        if LANGID_FLAG:
            assert 'language="en"' in result
    elif output_format == "html":
        assert '<meta name="image" content="https://example.org/a.jpg"/>' in result
        assert '<meta name="pagetype" content="article"/>' in result
        assert f'<meta name="filedate" content="{today}"/>' in result
        if LANGID_FLAG:
            assert '<meta name="language" content="en"/>' in result
    elif output_format == "xmltei":
        assert '<note type="image">https://example.org/a.jpg</note>' in result
        assert '<note type="pagetype">article</note>' in result
        if LANGID_FLAG:
            assert '<language ident="en">en</language>' in result
    elif output_format == "csv":
        # the extra metadata columns are appended at the end, in the same order
        fields = result.rstrip("\r\n").split("\t")
        assert len(fields) == 18
        assert fields[5] == "https://example.org/a.jpg"
        assert fields[10] == "article"
        assert fields[16] == ("en" if LANGID_FLAG else "null")
        assert fields[17] == today
    else:  # json
        fields = json.loads(result)
        assert "raw_text" not in fields
        assert fields["image"] == "https://example.org/a.jpg"
        assert fields["pagetype"] == "article"
        assert fields["filedate"] == today
        if LANGID_FLAG:
            assert fields["language"] == "en"


def test_tojson():
    # test json
    mystring = "<html><body><p>ÄÄÄÄÄÄÄÄÄÄÄÄÄÄ</p></body></html>"
    result = extract(mystring, output_format="json", config=ZERO_CONFIG)
    assert "Ä" in result
    assert result.endswith("}")
    result = extract(mystring, output_format="json", config=ZERO_CONFIG, with_metadata=True)
    assert result.endswith("}")
    assert '"fingerprint":' in result
    assert '"language":' in result
    assert extract(mystring, output_format="json", include_comments=False, config=ZERO_CONFIG).endswith("}")


def test_python_output():
    # bare extraction for python
    mystring = "<html><body><p>ÄÄÄÄÄÄÄÄÄÄÄÄÄÄ</p></body></html>"
    result = bare_extraction(mystring, config=ZERO_CONFIG)
    dict_result = result.as_dict()
    assert isinstance(dict_result, dict)
    assert len(dict_result) == 21


def test_exotic_tags():
    options = core.Extractor(config=ZERO_CONFIG)
    # cover some edge cases with a specially crafted file
    result = load_mock_page("http://exotic_tags", xml_flag=False, tei_output=True)
    assert "Teletype text" in result
    assert "My new car is silver." in result
    filepath = path.join(TEST_DIR, "resources", "exotic_tags_tei.html")
    with open(filepath, encoding="utf-8") as f:
        content = etree.fromstring(f.read())
    res = xml.check_tei(content, "http://dummy")
    assert etree.tostring(res).startswith(
        b'<html>\n<text>\n<body>\n<div>\n\n<hi rend="uppercase">Hello</hi>\n<p>Teletype text</p>'
    )
    # misformed HTML declaration
    htmlstring = '<!DOCTYPE HTML PUBLIC "-//W3C//DTD HTML 4.01 Transitional//EN" 2012"http://www.w3.org/TR/html4/loose.dtd"><html><head></head><body><p>ABC</p></body></html>'
    # outputs '012"http://www.w3.org/TR/html4/loose.dtd">\nABC'
    assert "ABC" in extract(htmlstring, config=ZERO_CONFIG)
    # quotes
    assert handle_quotes(etree.Element("quote"), options) is None
    assert handle_table(etree.Element("table"), TAG_CATALOG, options) is None
    # p within p
    element, second = etree.Element("p"), etree.Element("p")
    element.text, second.text = "1st part.", "2nd part."
    element.append(second)
    # delete last <lb>
    element.append(etree.Element("lb"))
    converted = handle_paragraphs(element, ["p"], options)
    assert etree.tostring(converted) == b"<p>1st part. 2nd part.</p>"
    # naked div with <lb>
    assert "1.\n2.\n3." in extract(
        "<html><body><main><div>1.<br/>2.<br/>3.<br/></div></main></body></html>", fast=True, config=ZERO_CONFIG
    )
    # HTML5: <details>
    htmlstring = "<html><body><article><details><summary>Epcot Center</summary><p>Epcot is a theme park at Walt Disney World Resort featuring exciting attractions, international pavilions, award-winning fireworks and seasonal special events.</p></details></article></body></html>"
    my_result = extract(htmlstring, fast=True, config=ZERO_CONFIG)
    assert "Epcot Center" in my_result
    assert "award-winning fireworks" in my_result
    my_result = extract(htmlstring, fast=False, config=ZERO_CONFIG)
    assert "Epcot Center" in my_result
    assert "award-winning fireworks" in my_result

    # edge cases
    htmlstring = """<!DOCTYPE html>
<html>
  <head>
    <meta charset="UTF-8">
    <title>A weird bug</title>
  </head>
  <body>
      <div>
        <h1>Lorem ipsum dolor sit amet, consectetur adipiscing elit.</h1>
        <h2>Sed et interdum lectus.</h2>
        <p>Quisque molestie nunc eu arcu condimentum fringilla.</p>
        <!-- strong can be changed to b, em, i, u, or kbd -->
        <strong><a></a></strong>
        <h2>Aliquam eget interdum elit, id posuere ipsum.</h2>
        <p>Phasellus lectus erat, hendrerit sed tortor ac, dignissim vehicula metus.<br/></p>
      </div>
  </body>
</html>"""
    assert extract(htmlstring, include_formatting=True, include_links=True, include_images=True) is not None

    htmlstring = """<!DOCTYPE html>
<html>
  <head>
    <meta charset="UTF-8">
    <title>A weird bug</title>
  </head>
  <body>
    <div id="content">
      <h1>A header</h1>
      <h2>Very specific bug so odd</h2>
      <h3>Nested header</h3>
      <p>Some "hyphenated-word quote" followed by a bit more text line.</p>
      <em><p>em improperly wrapping p here</p></em>
      <p>Text here<br/></p>
      <h3>More articles</h3>
    </div>
  </body>
</html>"""
    common = {"include_formatting": True, "include_links": True, "include_images": True}
    params = [common, {**common, "favor_precision": True}, {**common, "favor_recall": True}]
    for p in params:
        result = extract(htmlstring, **p)
        assert "em improperly wrapping p here" in result
        assert result.endswith("Text here")

    # comments
    assert extract(
        '<html><body><article><p>text</p><div class="comments"><p>comment</p></div></article></body></html>',
        include_comments=True,
        fast=True,
        config=ZERO_CONFIG,
    ).endswith("\ncomment")


def test_formatting(options):
    """Test HTML formatting conversion and extraction"""

    # trailing <lb>
    my_document = html.fromstring("<html><body><p>This here is the text.<br/></p></body></html>")
    my_result = extract(my_document, output_format="xml", config=ZERO_CONFIG)
    assert "lb" not in my_result
    # simple formatting
    my_document = html.fromstring("<html><body><p><b>This here is in bold font.</b></p></body></html>")
    my_result = extract(my_document, output_format="xml", include_formatting=True, config=ZERO_CONFIG)
    assert '<hi rend="#b">This here is in bold font.</hi>' in my_result
    # titles as markdown
    my_string = (
        "<html><body><article><h3>Title</h3><p><b>This here is in bold font.</b>Non-bold here</p></article></body></html>"
    )
    my_document = html.fromstring(my_string)
    my_result = extract(my_document, output_format="txt", include_formatting=True, config=ZERO_CONFIG)
    assert my_result == "### Title\n\n**This here is in bold font.**Non-bold here"
    assert extract(my_string, output_format="markdown", config=ZERO_CONFIG) == my_result
    assert '<hi rend="#b">' in etree.tostring(
        bare_extraction(my_string, output_format="markdown", config=ZERO_CONFIG).body, encoding="unicode"
    )

    meta_string = "<html><head><title>Test</title></head><body><p>ABC.</p></body></html>"
    meta_result = extract(meta_string, output_format="markdown", config=ZERO_CONFIG, with_metadata=True)
    assert meta_result.startswith("---\ntitle: Test\nfingerprint: ")
    assert meta_result.endswith("---\nABC.")
    # the record ID and fingerprint are in the header, as in the other formats
    json_result = json.loads(
        extract(meta_string, output_format="json", config=ZERO_CONFIG, with_metadata=True, record_id="doc-1")
    )
    for fmt in ("markdown", "txt"):
        meta_result = extract(meta_string, output_format=fmt, config=ZERO_CONFIG, with_metadata=True, record_id="doc-1")
        assert f"\nfingerprint: {json_result['fingerprint']}\nid: doc-1\n" in meta_result

    # space between paragraphs
    my_document = html.fromstring(
        "<html><body><article><h3>Title</h3><p>Paragraph 1</p><p>Paragraph 2</p></article></body></html>"
    )
    my_result = extract(my_document, output_format="txt", include_formatting=True, config=ZERO_CONFIG)
    assert my_result.endswith("Paragraph 1\n\nParagraph 2")

    # code sections
    my_document = html.fromstring(
        "<html><body><article><h3>Title</h3><p>Here is a code sample:</p><code>import trafilatura</code></p></article></body></html>"
    )
    my_result = extract(my_document, output_format="txt", include_formatting=True, config=ZERO_CONFIG)
    assert (
        my_result
        == """### Title

Here is a code sample:

`import trafilatura`"""
    )
    my_document = html.fromstring(
        '<html><body><article><h3>Title</h3><p>Here is a code sample:</p><code><span>import</span> <span>something</span><br/>something.run("somewhere")</code><p>Sometimes code is wrapped using <code>pre</code> and <code>code</code>:</p><pre><code>import trafilatura\ntrafilatura.extract("")</code></pre><p>Less often code is wrapped using just <code>pre</code>:</p><pre>\ntrafilatura.extract("")</pre></article></body></html>'
    )
    my_result = extract(my_document, output_format="txt", include_formatting=True, config=ZERO_CONFIG)
    assert (
        my_result
        == """### Title

Here is a code sample:

```
import something
something.run("somewhere")
```
Sometimes code is wrapped using `pre` and `code`:

```
import trafilatura
trafilatura.extract("")
```
Less often code is wrapped using just `pre`:

```
trafilatura.extract("")
```"""
    )

    # nested
    my_document = html.fromstring("<html><body><p><b>This here is in bold and <i>italic</i> font.</b></p></body></html>")
    my_result = extract(my_document, output_format="xml", include_formatting=True, config=ZERO_CONFIG)
    assert '<hi rend="#b">This here is in bold and <hi rend="#i">italic</hi> font.</hi>' in my_result
    # empty
    my_document = html.fromstring("<html><body><p><b><i></i></b></p></body></html>")
    my_result = extract(my_document, output_format="xml", include_formatting=True, config=ZERO_CONFIG)
    assert "<main/>" in my_result
    # wild div
    my_document = html.fromstring("<html><body><article><div><strong>Wild text</strong></div></article></body></html>")
    my_result = extract(my_document, output_format="xml", include_formatting=True, config=ZERO_CONFIG)
    assert "<p>" in my_result
    assert '<hi rend="#b">Wild text</hi>' in my_result
    my_document = html.fromstring("<html><body><article><div><strong>Wild text</strong></div></article></body></html>")
    my_result = extract(my_document, config=ZERO_CONFIG)
    assert my_result == "Wild text"
    # links
    doc = html.fromstring('<html><body><p><a href="">Link text</a></p></body></html>')
    my_result = extract(doc, config=ZERO_CONFIG)
    assert my_result == "Link text"
    # line-breaks
    doc = html.fromstring("<html><body><p><br/></p></body></html>")
    my_result = extract(doc, config=ZERO_CONFIG)
    assert my_result == ""
    doc = html.fromstring("<html><body><p><br/>Here is the text.</p></body></html>")
    my_result = extract(doc, config=ZERO_CONFIG)
    assert my_result == "Here is the text."
    # handle formatting tails
    element = etree.Element("hi")
    element.text = "Here is the text."
    element.tail = "And a tail."
    options = core.Extractor(config=ZERO_CONFIG)
    converted = handle_formatting(element, options)
    assert etree.tostring(converted) == b"<p><hi>Here is the text.</hi>And a tail.</p>"
    # no wrapper inside a protected parent
    element = etree.SubElement(etree.Element("item"), "hi")
    element.text = "Here is the text."
    assert etree.tostring(handle_formatting(element, options)) == b"<hi>Here is the text.</hi>"
    # empty elements
    my_document = html.fromstring("<html><body><div>\t\n</div><div>There is text here.</div></body></html>")
    my_result = extract(my_document, output_format="xml", config=ZERO_CONFIG)
    assert "<main>\n    <p>There is text here.</p>\n  </main>" in my_result
    # lists with links
    my_document = html.fromstring(
        '<html><body><article><ul><li>Number 1</li><li>Number <a href="test.html">2</a></li><li>Number 3</li><p>Test</p></article></body></html>'
    )
    my_result = extract(my_document, output_format="xml", include_links=True, config=ZERO_CONFIG)
    assert '<item>Number <ref target="test.html">2</ref></item>' in my_result

    my_document = html.fromstring("""<html><body><article>
        <ul>
            <li>Number 0</li>
            <li>Number <a href="test.html">1</a></li>
            <li><a href="test.html">Number 2</a> n2</li>
            <li>Number 3</li>
            <li><p>Number 4</p> n4</li>
        </ul>
        Test</article></body></html>
    """)
    my_result = extract(my_document, output_format="markdown", include_links=True, config=ZERO_CONFIG)
    assert my_result == "- Number 0\n- Number [1](test.html)\n- [Number 2](test.html) n2\n- Number 3\n- Number 4 n4\n\nTest"
    # XML and Markdown formatting within <p>-tag
    my_document = html.fromstring(
        '<html><body><p><b>bold</b>, <i>italics</i>, <tt>tt</tt>, <strike>deleted</strike>, <u>underlined</u>, <a href="test.html">link</a> and additional text to bypass detection.</p></body></html>'
    )
    plain = "bold, italics, tt, deleted, underlined, link and additional text to bypass detection."
    marked = "**bold**, *italics*, `tt`, ~~deleted~~, <u>underlined</u>, link and additional text to bypass detection."
    xml_p = (
        '<p><hi rend="#b">bold</hi>, <hi rend="#i">italics</hi>, <hi rend="#t">tt</hi>, <del rend="overstrike">deleted</del>, '
        '<hi rend="#u">underlined</hi>, {} and additional text to bypass detection.</p>'
    )
    for kwargs, expected in (
        ({"include_formatting": False}, plain),
        ({"include_formatting": True}, marked),
        ({"include_formatting": True, "output_format": "txt"}, marked),
        ({"include_formatting": True, "include_links": True}, marked.replace(" link ", " [link](test.html) ")),
    ):
        assert extract(copy(my_document), fast=True, config=ZERO_CONFIG, **kwargs) == expected
    for links, link in ((False, "link"), (True, '<ref target="test.html">link</ref>')):
        result = extract(
            copy(my_document), output_format="xml", fast=True, include_formatting=True, include_links=links, config=ZERO_CONFIG
        )
        assert xml_p.format(link) in result

    # double <p>-elems
    # could be solved by keeping the elements instead of reconstructing them
    my_document = html.fromstring("<html><body><p>AAA, <p>BBB</p>, CCC.</p></body></html>")
    my_result = extract(
        my_document, output_format="xml", include_formatting=True, include_links=True, fast=True, config=ZERO_CONFIG
    )
    assert "AAA" in my_result
    assert "BBB" in my_result
    assert "CCC" in my_result

    # line-break following formatting
    my_document = html.fromstring(
        "<html><body><article><p><strong>Staff Review of the Financial Situation</strong><br>Domestic financial conditions remained accommodative over the intermeeting period.</p></article></body></html>"
    )
    my_result = extract(my_document, output_format="txt", fast=True, config=ZERO_CONFIG)
    assert (
        my_result
        == "Staff Review of the Financial Situation\nDomestic financial conditions remained accommodative over the intermeeting period."
    )
    # title with formatting
    my_document = html.fromstring(
        '<html><body><article><h4 id="1theinoperator">1) The <code>in</code> Operator</h4><p>The easiest way to check if a Python string contains a substring is to use the <code>in</code> operator. The <code>in</code> operator is used to check data structures for membership in Python. It returns a Boolean (either <code>True</code> or <code>False</code>) and can be used as follows:</p></article></body></html>'
    )
    my_result = extract(my_document, output_format="xml", fast=True, include_formatting=True, config=ZERO_CONFIG)
    assert '<head rend="h4">1) The <code>in</code> Operator</head>' in my_result
    assert (
        "<p>The easiest way to check if a Python string contains a substring is to use the <code>in</code> operator. The <code>in</code> operator is used to check data structures for membership in Python. It returns a Boolean (either <code>True</code> or <code>False</code>) and can be used as follows:</p>"
        in my_result
    )

    my_document = html.fromstring("""
    <html><head><body><article>python code below:
<pre><code>
def test:
    print('hello')
    print('world')
    </code></pre>
    </article></body></html>
    """)
    my_result = extract(my_document, output_format="markdown", include_formatting=True, config=ZERO_CONFIG)
    assert "python code below:\n```\ndef test:\n    print('hello')\n    print('world')\n    \n```" == my_result

    my_result = extract(my_document, output_format="markdown", include_formatting=True, config=ZERO_CONFIG)
    assert (
        """python code below:
```
def test:
    print('hello')
    print('world')
    
```"""
        == my_result
    )

    my_document = html.fromstring("<html><body><table><td><p>Sjätte <nobr>AP-fonden</nobr></p></td></table></body></html>")
    my_result = extract(my_document, output_format="xml", include_tables=True, config=ZERO_CONFIG)
    assert "AP-fonden" in my_result


def test_subelement_text_kept():
    "Text of nested and unexpected subelements stays in place."
    # a container's tail follows its children
    assert "**B** C tail" in _md_inline("<ul><li><div>A <b>B</b> C</div> tail</li></ul>")
    # unexpected tags in a paragraph keep their text and tail
    assert "Hello bar world" in _md_inline("<p>Hello <foo>bar</foo> world</p>")
    # every line break in a flattened hi keeps its space
    assert "A **b c d** e" in _md_inline("<p>A <b>b<br>c<br>d</b> e</p>")
    assert "bar world" in _md_inline("<blockquote><p>Hello <foo>bar</foo> world</p></blockquote>")
    # a list in a cell keeps its tail, dropped or not
    for recall in (False, True):
        table = "<table><tr><td>a<ul><li>x</li></ul>after</td><td>b</td></tr></table>"
        assert "after" in _table_md(table, favor_recall=recall)
    # a whitespace-only item is dropped, numbering stays continuous
    assert "1. a\n2. b" in _md_inline("<ol><li>a</li><li> <b> </b> </li><li>b</li></ol><p>after</p>")


def test_subelement_tails_unit(options):
    "Whitespace-only tails are not moved, consumed children are not merged back."
    item = handle_lists(etree.fromstring("<list><item><div>A <hi>B</hi></div>\n\t </item></list>"), options)
    assert item.find(".//hi").tail is None
    paragraph = handle_paragraphs(etree.fromstring("<p>a <done>old</done> b</p>"), TAG_CATALOG, options)
    assert "old" not in "".join(paragraph.itertext())
    # a teaser heading whose lead was consumed earlier is not emitted again (lanacion)
    assert handle_titles(etree.fromstring("<head><done>Lead. </done>Teaser</head>"), options) is None


def test_markdown_metadata_yaml_safe():
    "Markdown metadata header must stay valid YAML for special values (GH #814)."
    # scalar rendering: plain when safe, double-quoted (json) otherwise
    assert core._yaml_scalar("Indu K Murthy") == "Indu K Murthy"
    assert core._yaml_scalar("https://example.com/a:b") == "https://example.com/a:b"
    assert core._yaml_scalar("élan vital") == "élan vital"
    assert core._yaml_scalar("COP30: a guide") == '"COP30: a guide"'
    assert core._yaml_scalar("#1 ranking") == '"#1 ranking"'
    assert core._yaml_scalar("&launch") == '"&launch"'
    assert core._yaml_scalar("true") == '"true"'
    assert core._yaml_scalar("2024") == '"2024"'
    assert core._yaml_scalar("[draft]") == '"[draft]"'
    assert core._yaml_scalar('say "hi": now') == '"say \\"hi\\": now"'

    # the rendered scalars must round-trip exactly through a real YAML parser
    yaml = pytest.importorskip("yaml")
    for value in (
        "COP30: a beginner’s guide",
        "#1 ranking",
        "&launch",
        "true",
        "[draft] note",
        'a "quoted" word',
        "Indu K Murthy",
    ):
        loaded = yaml.safe_load("title: " + core._yaml_scalar(value))
        assert loaded["title"] == value

    # end-to-end: a title with ": " used to emit invalid YAML, now it is quoted
    my_html = (
        "<html><head><title>COP30: a beginner’s guide</title>"
        '<meta name="author" content="Indu K Murthy"/></head>'
        "<body><article><p>Some body text with enough words to be extracted.</p>"
        "</article></body></html>"
    )
    result = extract(my_html, output_format="markdown", config=ZERO_CONFIG, with_metadata=True)
    header = result.split("---\n", 2)[1]
    meta = yaml.safe_load(header)
    assert meta["title"] == "COP30: a beginner’s guide"
    assert meta["author"] == "Indu K Murthy"
    assert 'title: "COP30: a beginner’s guide"' in result


@pytest.mark.parametrize(
    "content,category",
    [
        ("Women's &quot;health&quot;", 'Women\'s "health"'),
        ("C:\\Temp", "C:\\Temp"),
        ("Editor's picks", "Editor's picks"),
    ],
)
def test_markdown_metadata_yaml_lists(content, category):
    "Categories in the Markdown header form a flow sequence that keeps their values."
    my_html = (
        f'<html><head><title>T</title><meta property="article:section" content="{content}"/></head>'
        "<body><article><p>Some body text with enough words to be extracted.</p></article></body></html>"
    )
    result = extract(my_html, output_format="markdown", config=ZERO_CONFIG, with_metadata=True)
    line = next(line for line in result.splitlines() if line.startswith("categories: "))
    # JSON is valid YAML: the double-quoted scalars parse the same way in both
    assert json.loads(line.removeprefix("categories: ")) == [category]


def test_yoast_faq_block():
    "Yoast FAQ block questions are bold but act as headers and must be kept (issue #471)."
    # a long lead paragraph keeps <div> out of the potential tags, as on the reported page
    lead = (
        "The wrap dress is a dress with a front closure formed by wrapping one side across the other "
        "and knotting the attached ties that wrap around the back at the waist or fastening buttons. "
        "It was popularised in the seventies and has remained a wardrobe staple ever since, flattering "
        "many different body shapes thanks to its adjustable and forgiving cut. " * 2
    )
    htmlstring = (
        "<html><body><article><h1>Wrap dress</h1><p>" + lead + "</p>"
        '<div class="schema-faq wp-block-yoast-faq-block">'
        '<div class="schema-faq-section" id="faq-question-1">'
        '<strong class="schema-faq-question">Who invented the wrap dress?</strong> '
        '<p class="schema-faq-answer">It was popularised by Diane von Furstenberg in 1974.</p>'
        "</div></div></article></body></html>"
    )
    # default (no formatting): the question must not be dropped
    assert "Who invented the wrap dress?" in extract(htmlstring, config=ZERO_CONFIG)
    # with formatting: it is rendered as a header
    assert "### Who invented the wrap dress?" in extract(
        htmlstring, output_format="txt", include_formatting=True, config=ZERO_CONFIG
    )
    assert '<head rend="h3">Who invented the wrap dress?</head>' in extract(
        htmlstring, output_format="xml", config=ZERO_CONFIG
    )


def test_include_formatting_markdown():
    "markdown defaults to formatted, but an explicit include_formatting=False is honored (was ignored for markdown)."
    doc = "<html><body><article><p>plain and <b>bold</b> text here.</p></article></body></html>"
    assert extract(doc, output_format="markdown", config=ZERO_CONFIG) == "plain and **bold** text here."
    assert extract(doc, output_format="markdown", include_formatting=False, config=ZERO_CONFIG) == "plain and bold text here."
    assert extract(doc, output_format="txt", include_formatting=True, config=ZERO_CONFIG) == "plain and **bold** text here."


@pytest.mark.parametrize(
    "body,expected",
    [
        ("<list><item><lb/>one</item></list>", "- one"),
        ("<list><item>\n  <lb/>one</item></list>", "- one"),
        ("<list><item>one<p><lb/>two</p></item></list>", "- one\ntwo"),
        ("<list><item>a<lb/>b<lb/>c</item></list>", "- a\nb\nc"),
        ("<list><item>\n  <hi rend='#b'>x</hi> y</item></list>", "- **x** y"),
        ("<list><item><ref target='s'>s</ref>: who use <ref target='b'>b</ref></item></list>", "- [s](s): who use [b](b)"),
        ("<list><item>use <hi rend='#b'>bots</hi>, to resell.</item></list>", "- use **bots**, to resell."),
        ("<table><row><cell><p>x<lb/>y</p>z</cell></row></table>", "| x y z |"),
        ("<table><row><cell><list><item>a</item><item>b</item></list>z</cell></row></table>", "| a b z |"),
        ("<table><row><cell>use <hi rend='#b'>bots</hi>, x</cell></row></table>", "| use **bots**, x |"),
        ("<table><row><cell><hi rend='#b'>A</hi> <hi rend='#b'>B</hi>, x</cell></row></table>", "| **A B**, x |"),
        ("<table><row><cell>a<ref target='u'/> b</cell></row></table>", "| a b |"),
        ("<table><row><cell>x<p>y</p>z mid<p>w</p></cell></row></table>", "| x y z mid w |"),
        ("<list><item>a<p>b</p>c<p>d</p></item></list>", "- a b c d"),
        ("<list><item><lb/></item><item>b</item></list>", "- b"),
        ('<p><hi rend="#b">a</hi><hi rend="#b">b</hi><hi rend="#b">c</hi> tail</p>', "**abc** tail"),
    ],
    ids=[
        "item-leading-lb",
        "item-leading-lb-after-whitespace",
        "item-nested-lb-after-text",
        "item-lb-no-stray-space",
        "item-whitespace-before-child",
        "item-tail-between-links",
        "item-no-space-before-comma",
        "cell-tail-after-children",
        "cell-tail-after-list",
        "cell-no-space-before-comma",
        "cell-whitespace-between-inline",
        "cell-textless-child-tail",
        "cell-block-after-text",
        "item-block-after-text",
        "item-empty-child-no-marker",
        "adjacent-hi-chain-merged",
    ],
)
def test_serializer_tail_spacing(body, expected):
    "Item and cell tails keep source separators, in order, without stacked spaces."
    assert xml.xmltotxt(etree.fromstring(f"<doc>{body}</doc>"), include_formatting=True).strip() == expected
    plain = xml.xmltotxt(etree.fromstring(f"<doc>{body}</doc>"), include_formatting=False).strip()
    assert plain == expected.replace("**", "")


def test_serializer_nested_lb_in_item_keeps_break():
    "A nested line break after item content keeps its newline."
    tree = etree.fromstring("<doc><list><item><p>para</p><p><lb/>second</p></item></list></doc>")
    assert "\nsecond" in xml.xmltotxt(tree, include_formatting=True)


def test_serializer_nested_list_tail_stays_in_parent_item():
    "Text after a nested list belongs to the parent item, not to the last sub-item."
    tree = etree.fromstring(
        "<doc><list><item>L1<list><item>L2<list><item>L3</item></list> t2</item></list> t1</item><item>n</item></list></doc>"
    )
    assert xml.xmltotxt(tree, include_formatting=True) == "- L1\n  - L2\n    - L3\n\n    t2\n\n  t1\n- n\n"
    assert xml.xmltotxt(tree, include_formatting=False) == "- L1\n  - L2\n    - L3\nt2\nt1\n- n"


@pytest.mark.parametrize(
    "body,kwargs,expected",
    [
        ("<ul><li>\n  <br>tail after break</li><li>x</li></ul>", {"output_format": "markdown"}, "- tail after break\n- x"),
        (
            "<table><tr><td><strong>A</strong><br>\n<strong>B</strong>, x</td></tr></table>",
            {"output_format": "markdown", "include_tables": True},
            "| **A** **B**, x |",
        ),
        ("<p><strong>A</strong><br><strong>B</strong></p>", {"output_format": "markdown"}, "**A**\n\n**B**"),
        # underline has no markdown syntax (__ is bold), adjacent runs still merge
        ("<p><u>a</u><u>b</u> c</p>", {"output_format": "markdown"}, "<u>ab</u> c"),
        # the parser nests the rest of the paragraph inside <wbr>
        ("<p>long<wbr>word and more</p>", {"output_format": "txt"}, "longword and more"),
    ],
    ids=["item-leading-br", "cell-br-between-bold", "p-br-between-bold", "underline-as-html", "wbr-keeps-text"],
)
def test_extract_snippet(body, kwargs, expected):
    "Line breaks before inline content, underline and <wbr> on intro-less snippets."
    assert _extract_doc(body, intro=False, **kwargs) == expected


@pytest.mark.parametrize("fmt", ["xml", "xmltei"])
def test_linebreak_before_inline_kept_in_xml(fmt):
    "XML/TEI keep a tail-less <lb/> before inline content."
    out = _extract_doc(
        "<p>Rutgers University<br>\n<strong>Linda</strong></p>", intro=False, output_format=fmt, include_formatting=True
    )
    assert '<p>Rutgers University<lb/><hi rend="#b">Linda</hi></p>' in out


@pytest.mark.parametrize(
    "fmt, body, kwargs, expected",
    [
        (
            "xml",
            "<pre><code>def f():<br>    return 1<br>print(f())</code></pre>",
            {},
            ["def f():<lb/>    return 1<lb/>print(f())</code>"],
        ),
        (
            "xmltei",
            "<pre><code>def f():<br>    return 1<br>print(f())</code></pre>",
            {},
            ["def f():<lb/>    return 1<lb/>print(f())</code>"],
        ),
        (
            "xmltei",
            "<figure>Caption words<table><tr><td>cell one</td><td>cell two</td></tr></table></figure>",
            {"include_tables": True, "intro": False, "fast": True, "favor_recall": True, "config": use_config()},
            ["cell one", "cell two"],
        ),
    ],
    ids=["xml-pre-code", "tei-pre-code", "tei-invalid-elements-keep-text"],
)
def test_merge_with_parent_keeps_children(fmt, body, kwargs, expected):
    "Merged elements hand their children and tails to the parent (issue #966)."
    out = _extract_doc(body + "<p>text after the block</p>", output_format=fmt, include_formatting=True, **kwargs)
    for fragment in expected:
        assert fragment in out
    assert "text after the block" in out


@pytest.mark.parametrize(
    "body, text",
    [
        ("<p>Skip to content <header><list><item>Contact Us</item></list></header></p>", "Skip to content Contact Us"),
        ("<p>A <header>head <lb/>x</header> tail</p>", "A head x tail"),
    ],
    ids=["blocks-flattened", "inline-child-kept"],
)
def test_check_tei_merged_element_in_paragraph(body, text):
    "A merged element inside a paragraph leaves no blocks in it (issue #966)."
    tei = etree.fromstring(f"<TEI><text><body><div>{body}</div></body></text></TEI>")
    para = xml.check_tei(tei, None).find(".//body//p")
    assert not para.xpath(".//list | .//item | .//header")
    assert " ".join("".join(para.itertext()).split()) == text
    if "lb" in body:
        assert para.find("lb") is not None


def test_markdown_sup_sub_keep_boundary():
    """sup/sub must keep a boundary, else 100<sup>2</sup> reads as 1002 (issue #889)"""
    sup = "<html><body><article><p>The layer has 100<sup>2</sup>=10000 nodes.</p></article></body></html>"
    sub = "<html><body><article><p>Written 2011<sub>15ya</sub> in winter.</p></article></body></html>"
    assert extract(sup, output_format="markdown", config=ZERO_CONFIG) == "The layer has 100<sup>2</sup>=10000 nodes."
    assert extract(sub, output_format="markdown", config=ZERO_CONFIG) == "Written 2011<sub>15ya</sub> in winter."
    # flanking whitespace stays outside the tags, exactly as for the symmetric markers
    spaced = "<html><body><article><p>x <sup> 2 </sup> y</p></article></body></html>"
    bold = "<html><body><article><p>x <b> 2 </b> y</p></article></body></html>"
    assert extract(spaced, output_format="markdown", config=ZERO_CONFIG) == "x  <sup>2</sup>  y"
    assert extract(bold, output_format="markdown", config=ZERO_CONFIG) == "x  **2**  y"


@pytest.mark.parametrize(
    "body,expected",
    [
        (
            "<blockquote>lead <ul><li>one</li></ul> after</blockquote>",
            '<quote>lead <list rend="ul"><item>one</item></list> after</quote>',
        ),
        (
            "<ul><li>First<ul><li>sub</li></ul>tail text</li><li>second</li></ul>",
            '<item>First<list rend="ul"><item>sub</item></list>tail text</item>',
        ),
        ("<ul><li><p>para <b>x</b></p> trailing</li></ul>", '<item><p>para <hi rend="#b">x</hi></p> trailing</item>'),
        ("<blockquote><p>para <b>x</b></p> trailing</blockquote>", '<quote><p>para <hi rend="#b">x</hi></p> trailing</quote>'),
        ("<ul><li><img alt='x'> caption</li></ul>", "<item> caption</item>"),
        ("<blockquote><img alt='x'> caption</blockquote>", "<quote> caption</quote>"),
        # quote children go through handle_textnode: br becomes lb, empty paragraphs vanish
        ("<blockquote>text<br><b>Author</b>, Site</blockquote>", '<quote>text<lb/><hi rend="#b">Author</hi>, Site</quote>'),
        ("<blockquote><p></p>embed caption</blockquote>", "<quote>embed caption</quote>"),
    ],
    ids=[
        "list-in-quote",
        "nested-list-tail",
        "p-in-item",
        "p-in-quote",
        "srcless-img-in-item",
        "srcless-img-in-quote",
        "br-in-quote",
        "empty-p-in-quote",
    ],
)
def test_nested_element_tail_kept(body, expected):
    "Nested lists, formatted paragraphs and dropped src-less images inside an item or a quote keep their structure and tail."
    assert expected in _extract_doc(body, output_format="xml", include_formatting=True, include_images=True)


@pytest.mark.parametrize(
    "body,expected",
    [
        ("<p>He said <q>hello there</q> loudly.</p>", "He said hello there loudly."),
        ("<p>See <q>a <b>bold</b> claim</q> here.</p>", "See a **bold** claim here."),
        ("<p>She wrote <q>he said <q>no</q> twice</q> today.</p>", "She wrote he said no twice today."),
        ("<p>He said \u201c<q>hello there</q>\u201d loudly.</p>", "He said \u201chello there\u201d loudly."),
    ],
    ids=["plain", "formatted", "nested", "site-marks-kept"],
)
def test_inline_quotation_stays_in_its_paragraph(body, expected):
    "An inline <q> is unwrapped, so its sentence stays in one paragraph in every output format."
    assert expected in _md_inline(body).splitlines()
    assert expected.replace("**", "") in _extract_doc(body, output_format="txt").splitlines()


@pytest.mark.parametrize(
    "body,unwrapped",
    [
        ("<ul><li>x <o:p>y</o:p> z</li></ul>", "<ul><li>x y z</li></ul>"),
        ("<blockquote>x <o:p>y</o:p> z</blockquote>", "<blockquote>x y z</blockquote>"),
        ("<pre>x <fb:like>y</fb:like> z</pre>", "<pre>x y z</pre>"),
    ],
    ids=["item", "quote", "code"],
)
@pytest.mark.parametrize("fmt", ["txt", "xml", "markdown"])
def test_prefixed_tag_unwrapped(body, unwrapped, fmt):
    "A prefixed tag such as Word's <o:p> is unwrapped and its text kept instead of losing the document (#1010)."
    result = _extract_doc(body, output_format=fmt)
    assert result is not None
    assert result == _extract_doc(unwrapped, output_format=fmt)


def test_prefixed_tag_in_paragraph_xml_output():
    "A prefixed tag kept in a paragraph made the XML output check fail on its undeclared namespace."
    text = "Some article text. " * 30
    result = extract(
        f"<html><body><article><p>{text}</p><div>x <o:p>y</o:p> z</div></article></body></html>", output_format="xml"
    )
    assert "<p>x y z</p>" in result


def test_srcless_graphic_dropped_text_kept():
    "A src-less image is dropped from a quote, the text around it in a paragraph is kept."
    quote = handle_quotes(etree.fromstring("<quote>a<graphic/></quote>"), core.Extractor())
    assert etree.tostring(quote) == b"<quote>a</quote>"
    para = handle_paragraphs(etree.fromstring("<p>a<graphic/>b</p>"), {*TAG_CATALOG, "graphic"}, core.Extractor())
    assert "".join(para.itertext()) == "ab"


@pytest.mark.parametrize(
    "block,expected",
    [
        ("<quote>a<list><item/></list> b</quote>", "<quote>a b</quote>"),
        ("<quote>a<p><hi/></p> b</quote>", "<quote>a b</quote>"),
        ("<quote>a<list><item/></list> </quote>", "<quote>a</quote>"),
        ("<quote>a<list><item/></list>b</quote>", "<quote>a b</quote>"),
        ("<quote>a <list><item/></list>b</quote>", "<quote>a b</quote>"),
        ("<quote>a<graphic/>b</quote>", "<quote>ab</quote>"),
        ("<table><tr><td>x<list><item/></list> b</td></tr></table>", "<table><row><cell>x b</cell></row></table>"),
        ("<table><tr><td>x<list><item/></list> </td></tr></table>", "<table><row><cell>x</cell></row></table>"),
        (
            "<table><tr><td>x<list><item>i</item></list> b</td></tr></table>",
            "<table><row><cell>x<list><item>i</item></list> b</cell></row></table>",
        ),
    ],
    ids=[
        "dropped-list-in-quote",
        "dropped-p-in-quote",
        "blank-tail-in-quote",
        "unspaced-tail-in-quote",
        "spaced-text-in-quote",
        "srcless-img-in-quote-no-space",
        "dropped-list-in-cell",
        "blank-tail-in-cell",
        "kept-list-in-cell",
    ],
)
def test_nested_block_tail_kept(block, expected):
    "The tail of a nested list or paragraph is kept, whether the block itself is kept or dropped."
    element = etree.fromstring(block)
    if element.tag == "quote":
        result = handle_quotes(element, core.Extractor())
    else:
        result = handle_table(element, {*TAG_CATALOG, "table"}, core.Extractor(recall=True))
    assert etree.tostring(result).decode() == expected


@pytest.mark.parametrize(
    "cell,links,expected",
    [
        ("<b><div>Block in bold</div></b>", False, "| Block in bold | y |"),
        ('<a href="/x"><p>Block in link</p></a>', True, "| Block in link | y |"),
        ('<a href="/x"><b>bold</b><p>after</p></a>', True, "| [**bold**](/x) after | y |"),
    ],
    ids=["bold", "link", "link-with-inline"],
)
def test_block_in_inline_wrapper_in_cell(cell, links, expected):
    "A block wrapped in a link or bold inside a cell is kept."
    output = _table_md(f"<table><tr><td>{cell}</td><td>y</td></tr></table>", include_links=links)
    assert output.splitlines()[-1] == expected


def test_markdown_empty_sup_sub_are_dropped():
    """An empty sup/sub must be removed without taking the text after it (issue #889)"""
    # process_node() hands a textless element its tail as text, so without the removal in
    # convert_tags() the new marker would wrap the *following* words: a<sup>b</sup>
    for tag in ("sup", "sub"):
        doc = f"<html><body><article><p>a<{tag}></{tag}>b</p></article></body></html>"
        assert extract(doc, output_format="markdown", config=ZERO_CONFIG) == "ab"
    # a footnote marker whose only child is dropped must still not swallow the sentence
    footnote = '<html><body><article><p>Fact<sup><img src="x.png"/></sup> follows here.</p></article></body></html>'
    assert extract(footnote, output_format="markdown", config=ZERO_CONFIG) == "Fact follows here."
    # the tail survives in precision mode too, where CUT_EMPTY_ELEMS pruning would drop it
    tailed = "<html><body><article><p>alpha<sup></sup>beta gamma.</p></article></body></html>"
    assert extract(tailed, output_format="markdown", config=ZERO_CONFIG) == "alphabeta gamma."
    assert extract(tailed, output_format="markdown", favor_precision=True, config=ZERO_CONFIG) == "alphabeta gamma."


def test_extract_with_metadata():
    """Test extract_with_metadata method"""
    url = "http://aa.bb/cc.html"
    my_document = html.fromstring("""<html>
        <head></head>
        <body>
        <article>
        <p>AAA, <p>BBB</p>, CCC.</p>
        </article>
        </body>
        </html>
    """)
    parsed_doc = extract_with_metadata(my_document, output_format="txt", include_formatting=True, fast=True, url=url)
    content = parsed_doc.text
    assert "AAA" in content
    assert "BBB" in content
    assert "CCC" in content
    assert url == parsed_doc.url
    assert parsed_doc.date is None
    assert parsed_doc.title is None

    my_document = html.fromstring("""<html>
        <head><title>title</title></head>
        <body>
        <article>
        <div>May 24, 2021</div>
        <p>AAA, <p>BBB</p>, CCC.</p>
        </article>
        </body>
        </html>
    """)
    parsed_doc = extract_with_metadata(my_document, output_format="txt", include_formatting=True, fast=True, url=url)
    content = parsed_doc.text
    assert "AAA" in content
    assert "BBB" in content
    assert "CCC" in content
    assert url == parsed_doc.url
    assert "2021-05-24" == parsed_doc.date
    assert "title" == parsed_doc.title

    parsed_doc = extract_with_metadata(my_document, output_format="xml", config=ZERO_CONFIG)
    assert "AAA, BBB , CCC." == parsed_doc.raw_text
    assert "ee7d2fb6fcf2837d" == parsed_doc.fingerprint
    content = parsed_doc.text
    assert "AAA" in content
    assert "BBB" in content
    assert "CCC" in content

    my_document = html.fromstring("""<html>
        <head><meta http-equiv="content-language" content="es"></head>
        <body>
        <article>
        <p>AAA, <p>BBB</p>, CCC.</p>
        </article>
        </body>
        </html>
    """)
    parsed_doc = extract_with_metadata(my_document, target_language="en", fast=True)
    assert parsed_doc is None

    with pytest.raises(ValueError):
        extract_with_metadata(my_document, output_format="python")


def test_sanitize_tree_normalizes_images(options):
    "Fallback images get handle_image: src from data-src, stray attributes dropped, src-less images removed."
    options.images = True
    mydoc = html.fromstring(
        '<html><body><p>a<img data-src="x.jpg" class="c" alt="Arm, 8" Dynamic Links, 12" Post">b<img alt="y">c</p></body></html>'
    )
    mytree, _ = sanitize_tree(mydoc, options)
    graphics = mytree.findall(".//graphic")
    assert [dict(g.attrib) for g in graphics] == [{"src": "x.jpg", "alt": "Arm, 8"}]
    assert "".join(mytree.itertext()) == "abc"


def test_external(options):
    """Test external components"""
    options.tables = True
    # remove unwanted elements
    mydoc = html.fromstring("<html><body><footer>Test text</footer></body></html>")
    _, text = sanitize_tree(mydoc, options)
    mylen = len(text)
    assert mylen == 0
    mydoc = html.fromstring("<html><body><table><th>Test text</th><tr><td>Test</td></tr></table></body></html>")
    _, text = sanitize_tree(mydoc, options)
    mylen = len(text)
    assert mylen > 0
    # strip fancy tags while including links and images
    mydoc = html.fromstring(
        '<html><body><p>Text here <fancy>Test text</fancy><a href="">with a link</a>.</p><img src="test.jpg"/></body></html>'
    )
    mytree, _ = sanitize_tree(mydoc, options)
    assert len(mytree) == 1
    mydoc = html.fromstring(
        '<html><body><p>Text here <fancy>Test text</fancy><a href="">with a link</a>.</p><img src="test.jpg"/></body></html>'
    )
    options.links, options.images = True, True
    mytree, _ = sanitize_tree(mydoc, options)
    myelems = {element.tag for element in set(mytree.iter())}
    assert "graphic" in myelems
    assert "ref" in myelems
    # test langid
    if LANGID_FLAG is True:
        doc = html.fromstring("<html><body>" + "<p>Non è inglese.</p>" * 20 + "</body></html>")
        assert extract(doc, fast=False, target_language="en", deduplicate=False) is None
    # no tables
    with open(path.join(RESOURCES_DIR, "apache.html"), encoding="utf-8") as f:
        teststring = f.read()
    assert "localhost:80" in extract(teststring, fast=False, include_tables=True)
    assert "localhost:80" not in extract(teststring, fast=False, include_tables=False)
    with open(path.join(RESOURCES_DIR, "scam.html"), encoding="utf-8") as f:
        teststring = f.read()
    # no table cell leaks (#136), the region frame keeps the page's own prose in fast mode
    result = extract(teststring, fast=True, include_tables=False, config=ZERO_CONFIG)
    assert "Here is the list of all the scam" in result
    assert "EU BENZOS" not in result
    assert ".onion" not in result
    assert extract(teststring, fast=False, include_tables=False, config=ZERO_CONFIG) == ""
    # invalid XML attributes: namespace colon in attribute key (issue #375). Those attributes should be stripped
    bad_xml = '<p>Testing</p><ul style="" padding:1px; margin:15px""><b>Features:</b> <li>Saves the cost of two dedicated phone lines.</li> al station using Internet or cellular technology.</li> <li>Requires no change to the existing Fire Alarm Control Panel configuration. The IPGSM-4G connects directly to the primary and secondary telephone ports.</li>'
    res = extract(bad_xml, output_format="xml")
    assert "Features" in res


@pytest.mark.skipif(not LANGID_FLAG, reason="py3langid not installed")
def test_wrong_language_discarded():
    "content whose detected language differs from target_language is discarded (the filter raises, caught -> None)."
    doc = "<html><body>" + "<p>Questo testo non è affatto in lingua inglese.</p>" * 20 + "</body></html>"
    assert extract(doc, target_language="en", config=ZERO_CONFIG) is None


@pytest.mark.skipif(not LANGID_FLAG, reason="py3langid not installed")
def test_language_in_metadata():
    "the detected language is passed along even without a target language."
    doc = (
        "<html><body>"
        + "<p>This is a perfectly ordinary English sentence about the weather today.</p>" * 20
        + "</body></html>"
    )
    assert extract_with_metadata(doc, config=ZERO_CONFIG).language == "en"
    assert '"language": "en"' in extract(doc, output_format="json", with_metadata=True, config=ZERO_CONFIG)


def test_sanitize_tree_absolutizes_links():
    "Regression: sanitize_tree must absolutize relative links when url is set (convert_tags fix)."
    doc = html.fromstring('<html><body><p><a href="/path/page">link</a> ' + "padding " * 10 + "</p></body></html>")
    options = core.Extractor(url="https://www.example.org", links=True)
    tree, _ = sanitize_tree(doc, options)
    targets = [elem.get("target") for elem in tree.iter("ref")]
    assert "https://www.example.org/path/page" in targets


def test_images(options):
    """Test image extraction function"""
    # file type
    assert is_image_file(None) is False
    assert is_image_file("") is False
    assert is_image_file("test.jpg") is True
    # Extensions are case-insensitive by convention (e.g. camera output IMG_1234.JPG).
    assert is_image_file("test.JPG") is True
    assert is_image_file("PIC.PNG") is True
    assert is_image_file("photo.JPEG") is True
    assert is_image_file("test.txt") is False
    assert is_image_file("test.TXT") is False
    assert is_image_file("test.jpg" * 2000) is False  # length threshold
    # long data URI below the threshold: no extension
    assert is_image_file("data:image/png;base64," + "A" * 8000) is False
    assert is_image_file("A" * 8000 + ".png") is True
    # tag with attributes
    assert handle_image(html.fromstring('<img src="test.jpg"/>')) is not None
    assert handle_image(html.fromstring('<img data-src="test.jpg" alt="text" title="a title"/>')) is not None
    assert handle_image(html.fromstring('<img other="test.jpg"/>')) is None
    # HTML conversion
    assert handle_textelem(etree.Element("graphic"), [], options) is None
    with open(path.join(RESOURCES_DIR, "http_sample.html"), encoding="utf-8") as f:
        teststring = f.read()
    assert "![Example image](test.jpg)" not in extract(teststring)
    assert "![Example image](test.jpg)" in extract(teststring, include_images=True, fast=True)
    assert '<graphic src="test.jpg" title="Example image"/>' in extract(
        teststring, include_images=True, fast=True, output_format="xml", config=ZERO_CONFIG
    )

    def img(body, **kw):
        return _extract_doc(body, intro=False, include_images=True, fast=True, **kw)

    assert img('<img data-src="test.jpg" alt="text" title="a title"/>') == "![a title text](test.jpg)"
    assert img('<p><img data-src="test.jpg" alt="text" title="a title"/></p>') == "![a title text](test.jpg)"
    assert img('<p><img other="test.jpg" alt="text" title="a title"/></p>') == ""
    assert img('<div><p><img data-src="test.jpg" alt="text" title="a title"/></p></div>') == "![a title text](test.jpg)"
    assert img('<div><p><img data-src-small="test.jpg" alt="text" title="a title"/></p></div>') == "![a title text](test.jpg)"
    assert (
        img('<div><p><img src="https://a.b/test.jpg" alt="text" title="a title"/></p></div>')
        == "![a title text](https://a.b/test.jpg)"
    )

    url = "http://a.b/c/d.html"
    assert (
        img('<div><p><img src="//a.b/test.jpg" alt="text" title="a title"/></p></div>', url=url)
        == "![a title text](http://a.b/test.jpg)"
    )
    assert (
        img('<div><p><img src="/a.b/test.jpg" alt="text" title="a title"/></p></div>', url=url)
        == "![a title text](http://a.b/a.b/test.jpg)"
    )
    assert (
        img('<div><p><img src="./a.b/test.jpg" alt="text" title="a title"/></p></div>', url=url)
        == "![a title text](http://a.b/c/a.b/test.jpg)"
    )
    assert (
        img('<div><p><img src="../a.b/test.jpg" alt="text" title="a title"/></p></div>', url=url)
        == "![a title text](http://a.b/a.b/test.jpg)"
    )

    assert (
        handle_image(
            html.fromstring(
                '<img src="data:image/jpeg;base64,iVBORw0KGgoAAAANSUhEUgAAAAUAAAAFCAYAAACNbyblAAAAHElEQVQI12P4//8/w38GIAXDIBKE0DHxgljNBAAO9TXL0Y4OHwAAAABJRU5ErkJggg==" alt="text"></img>'
            )
        )
        is None
    )

    # CNN example
    mydoc = html.fromstring(
        '<img class="media__image media__image--responsive" alt="Harry and Meghan last March, in their final royal engagement." data-src-mini="//cdn.cnn.com/cnnnext/dam/assets/210307091919-harry-meghan-commonwealth-day-small-169.jpg" data-src-xsmall="//cdn.cnn.com/cnnnext/dam/assets/210307091919-harry-meghan-commonwealth-day-medium-plus-169.jpg" data-src-small="//cdn.cnn.com/cnnnext/dam/assets/210307091919-harry-meghan-commonwealth-day-large-169.jpg" data-src-medium="//cdn.cnn.com/cnnnext/dam/assets/210307091919-harry-meghan-commonwealth-day-exlarge-169.jpg" data-src-large="//cdn.cnn.com/cnnnext/dam/assets/210307091919-harry-meghan-commonwealth-day-super-169.jpg" data-src-full16x9="//cdn.cnn.com/cnnnext/dam/assets/210307091919-harry-meghan-commonwealth-day-full-169.jpg" data-src-mini1x1="//cdn.cnn.com/cnnnext/dam/assets/210307091919-harry-meghan-commonwealth-day-small-11.jpg" data-demand-load="loaded" data-eq-pts="mini: 0, xsmall: 221, small: 308, medium: 461, large: 781" src="//cdn.cnn.com/cnnnext/dam/assets/210307091919-harry-meghan-commonwealth-day-exlarge-169.jpg" data-eq-state="mini xsmall small medium" data-src="//cdn.cnn.com/cnnnext/dam/assets/210307091919-harry-meghan-commonwealth-day-exlarge-169.jpg">'
    )
    myimage = handle_image(mydoc)
    assert myimage is not None
    assert "alt" in myimage.attrib
    assert "src" in myimage.attrib
    # modified CNN example
    mydoc = html.fromstring(
        '<img class="media__image media__image--responsive" alt="Harry and Meghan last March, in their final royal engagement." data-src-mini="//cdn.cnn.com/cnnnext/dam/assets/210307091919-harry-meghan-commonwealth-day-small-169.jpg" data-src-xsmall="//cdn.cnn.com/cnnnext/dam/assets/210307091919-harry-meghan-commonwealth-day-medium-plus-169.jpg" data-src-small="//cdn.cnn.com/cnnnext/dam/assets/210307091919-harry-meghan-commonwealth-day-large-169.jpg" data-src-medium="//cdn.cnn.com/cnnnext/dam/assets/210307091919-harry-meghan-commonwealth-day-exlarge-169.jpg" data-src-large="//cdn.cnn.com/cnnnext/dam/assets/210307091919-harry-meghan-commonwealth-day-super-169.jpg" data-src-full16x9="//cdn.cnn.com/cnnnext/dam/assets/210307091919-harry-meghan-commonwealth-day-full-169.jpg" data-src-mini1x1="//cdn.cnn.com/cnnnext/dam/assets/210307091919-harry-meghan-commonwealth-day-small-11.jpg" data-demand-load="loaded" data-eq-pts="mini: 0, xsmall: 221, small: 308, medium: 461, large: 781">'
    )
    myimage = handle_image(mydoc)
    assert myimage is not None
    assert "alt" in myimage.attrib
    assert "src" in myimage.attrib
    assert myimage.get("src").startswith("http")


@pytest.mark.parametrize(
    "img,expected",
    [
        ('<img src="/blank.gif" data-lazy-src="/pic.jpg">', "https://a.b/pic.jpg"),
        ('<img src="/blank.gif" data-original="/pic.jpg">', "https://a.b/pic.jpg"),
        ('<img src="/blank.gif" data-lazy-src=" /pic.jpg ">', "https://a.b/pic.jpg"),
        ('<img data-srcset="/pic.jpg 800w, /pic-2x.jpg 1600w">', "https://a.b/pic.jpg"),
        ('<img srcset="/pic.jpg 800w, /pic-2x.jpg 1600w">', "https://a.b/pic.jpg"),
        ('<img srcset="/pic.jpg, /pic-2x.jpg 2x">', "https://a.b/pic.jpg"),
        ('<img srcset="/w_115,h_115/pic.jpg 115w, /w_230,h_230/pic.jpg 230w">', "https://a.b/w_115,h_115/pic.jpg"),
        # a real src wins over srcset candidates
        ('<img src="/main.jpg" srcset="/pic.jpg 800w, /pic-2x.jpg 1600w">', "https://a.b/main.jpg"),
    ],
)
def test_images_lazy_loading(img, expected):
    "Lazy-loading attributes and srcsets give the image URL instead of the placeholder or nothing (#1167)."
    result = _extract_doc(f"<p>{img}</p>", intro=False, include_images=True, fast=True, url="https://a.b/c.html")
    assert result == f"![]({expected})"


@pytest.mark.parametrize(
    "img,expected",
    [
        ('<picture><source srcset="/pic.webp"><img></picture>', "![](https://a.b/pic.webp)"),
        # a closed <source /> makes the <img> its sibling, not its child
        ('<picture><source srcset="/pic.webp" /><img></picture>', "![](https://a.b/pic.webp)"),
        ('<img class="lazy"><noscript><img src="/pic.jpg"></noscript>', "![](https://a.b/pic.jpg)"),
        ('<img src="/blank.gif" srcset="/pic.jpg 800w">', "![](https://a.b/pic.jpg)"),
        ('<img data-srcset-webp="/pic.webp 1x, /pic-2x.webp 2x">', "![](https://a.b/pic.webp)"),
        # a lazy-loaded image is not repeated by its <noscript> copy
        ('<img data-src="/pic.jpg"><noscript><img src="/pic.jpg"></noscript>', "![](https://a.b/pic.jpg)"),
        # also when the lazy-loaded image is wrapped in another element
        ('<span><img data-src="/pic.jpg"></span><noscript><img src="/pic.jpg"></noscript>', "![](https://a.b/pic.jpg)"),
        # a tracking pixel stays out
        ('<noscript><img src="/track.gif" width="1" height="1"></noscript>', ""),
        # a <picture> with a real src keeps it
        ('<picture><source srcset="/pic.webp"><img src="/main.jpg"></picture>', "![](https://a.b/main.jpg)"),
        # only file names starting with a placeholder word count, and they stay a last resort
        ('<img src="/track-spacer.jpg">', "![](https://a.b/track-spacer.jpg)"),
        ('<img src="/blank.gif">', "![](https://a.b/blank.gif)"),
    ],
)
def test_images_picture_noscript_placeholders(img, expected):
    "Images in <picture> and <noscript> and behind placeholder sources give the real image URL (#1174)."
    result = _extract_doc(f"<p>{img}</p>", intro=False, include_images=True, fast=True, url="https://a.b/c.html")
    assert result == expected


def test_links():
    """Test link extraction function"""
    options = core.Extractor(config=ZERO_CONFIG)
    assert handle_textelem(etree.Element("ref"), [], options) is None
    assert handle_formatting(html.fromstring('<a href="testlink.html">Test link text.</a>'), options) is not None
    # empty link
    mydoc = html.fromstring("<html><body><p><a></a><b>Some text.</b></p></body></html>")
    assert extract(mydoc) is not None
    # link with target
    mydoc = html.fromstring(
        '<html><body><p><a href="testlink.html">Test link text.</a> This part of the text has to be long enough.</p></body></html>'
    )
    assert "testlink.html" not in extract(copy(mydoc))
    assert "[Test link text.](testlink.html) This part of the text has to be long enough." in extract(
        copy(mydoc), include_links=True, fast=True, config=ZERO_CONFIG
    )
    # relative link conversion
    assert "[Test link text.](https://www.example.com/testlink.html) This part of the text has to be long enough." in extract(
        copy(mydoc), url="https://www.example.com/", include_links=True, fast=True, config=ZERO_CONFIG
    )
    # malformed target or page URL, target kept as is
    mydoc = html.fromstring(
        '<html><body><p><a href="http://[::1">Test link text.</a> This part of the text has to be long enough.</p></body></html>'
    )
    for url in ("https://www.example.com/", "https://ex]ample.org/"):
        assert "[Test link text.](http://[::1) This part of the text has to be long enough." in extract(
            copy(mydoc), url=url, include_links=True, fast=True, config=ZERO_CONFIG
        )
    # link without target
    mydoc = html.fromstring(
        "<html><body><p><a>Test link text.</a> This part of the text has to be long enough.</p></body></html>"
    )
    assert "[Test link text.] This part of the text has to be long enough." in extract(
        copy(mydoc), include_links=True, fast=True, config=ZERO_CONFIG
    )
    mydoc = html.fromstring(
        "<html><body><article><a>Segment 1</a><h1><a>Segment 2</a></h1><p>Segment 3</p></article></body></html>"
    )
    result = extract(copy(mydoc), output_format="xml", include_links=True, fast=True, config=ZERO_CONFIG)
    assert "1" in result
    assert "2" in result
    assert "3" in result
    with open(path.join(RESOURCES_DIR, "http_sample.html"), encoding="utf-8") as f:
        teststring = f.read()
    assert "testlink.html" not in extract(teststring, config=ZERO_CONFIG)
    assert "[link](testlink.html)" in extract(teststring, include_links=True, fast=True, config=ZERO_CONFIG)
    assert '<ref target="testlink.html">link</ref>' in extract(
        teststring, include_links=True, fast=True, output_format="xml", config=ZERO_CONFIG
    )
    # test license link
    mydoc = html.fromstring('<html><body><p>Test text under <a rel="license" href="">CC BY-SA license</a>.</p></body></html>')
    assert 'license="CC BY-SA license"' in extract(
        mydoc, include_links=True, fast=True, output_format="xml", config=ZERO_CONFIG, with_metadata=True
    )

    # link in p, length threshold
    mydoc = html.fromstring(f"<html><body><article><p><a>f{'abcd' * 20}</a></p></article></body></html>")
    assert "abc" in extract(copy(mydoc), fast=True, config=ZERO_CONFIG, favor_precision=False)
    assert extract(mydoc, fast=True, config=ZERO_CONFIG, favor_precision=True) == ""


@pytest.mark.parametrize(
    "head,href,expected",
    [
        # relative to the page, not to the host
        ("", "sibling.html", "https://example.org/a/b/sibling.html"),
        ("", "../up.html", "https://example.org/a/up.html"),
        ("", "#part", "https://example.org/a/b/page.html#part"),
        ("", "/root.html", "https://example.org/root.html"),
        ('<base target="_blank">', "sibling.html", "https://example.org/a/b/sibling.html"),
        # <base href>, absolute or relative to the page
        ('<base href="https://cdn.example.net/docs/">', "file.html", "https://cdn.example.net/docs/file.html"),
        ('<base href="/docs/">', "file.html", "https://example.org/docs/file.html"),
        ('<base href="../">', "file.html", "https://example.org/a/file.html"),
        # unusable <base href>: the page URL is used
        ('<base href="javascript:void(0)">', "file.html", "https://example.org/a/b/file.html"),
        ('<base href="ftp://x.org/">', "file.html", "https://example.org/a/b/file.html"),
    ],
)
def test_links_relative_to_page(head, href, expected):
    "Relative links are resolved against <base href> joined with the page URL, else the page URL (#382)."
    htmlstring = (
        f'<html><head>{head}</head><body><p><a href="{href}">Test link text.</a> '
        "This part of the text has to be long enough.</p></body></html>"
    )
    result = extract(htmlstring, url="https://example.org/a/b/page.html", include_links=True, fast=True, config=ZERO_CONFIG)
    assert f"[Test link text.]({expected}) This part of the text has to be long enough." in result


@pytest.mark.parametrize(
    "head,body,expected",
    [
        ('<base href="https://cdn.example.net/docs/">', '<p><img src="pic.jpg"/></p>', "https://cdn.example.net/docs/pic.jpg"),
        ('<base href="/docs/">', '<p><img src="pic.jpg"/></p>', "https://example.org/docs/pic.jpg"),
        # images in headings
        ("", '<h2><img src="icon.png"/>Heading</h2>', "https://example.org/a/b/icon.png"),
        ('<base href="/docs/">', '<h2><img src="icon.png"/>Heading</h2>', "https://example.org/docs/icon.png"),
    ],
)
def test_images_relative_to_page(head, body, expected):
    "Relative image sources are resolved against <base href> joined with the page URL, else the page URL (#382)."
    htmlstring = (
        f"<html><head>{head}</head><body><article>{body}"
        "<p>This part of the text has to be long enough.</p></article></body></html>"
    )
    result = extract(htmlstring, url="https://example.org/a/b/page.html", include_images=True, fast=True, config=ZERO_CONFIG)
    assert f"![]({expected})" in result


@pytest.mark.parametrize(
    "head,expected",
    [
        ('<base href="https://cdn.example.net/docs/">', "https://cdn.example.net/docs/file.html"),
        ('<base href="/docs/">', "file.html"),
        ("", "file.html"),
    ],
)
def test_links_relative_to_base_without_page_url(head, expected):
    "Without a page URL, links are resolved against an absolute <base href> only (#382)."
    htmlstring = (
        f'<html><head>{head}</head><body><p><a href="file.html">Test link text.</a> '
        "This part of the text has to be long enough.</p></body></html>"
    )
    result = extract(htmlstring, include_links=True, fast=True, with_metadata=False, config=ZERO_CONFIG)
    assert f"[Test link text.]({expected}) This part of the text has to be long enough." in result


@pytest.mark.parametrize(
    "href,expected",
    [
        ("javascript:void(0)", "Click [this] now."),
        ("javascript:;", "Click [this] now."),
        (" JavaScript:openWindow('x')", "Click [this] now."),
        ("/page", "Click [this](https://example.org/page) now."),
        ("mailto:info@example.org", "Click [this](mailto:info@example.org) now."),
        ("https://example.org/javascript:x", "Click [this](https://example.org/javascript:x) now."),
    ],
)
def test_links_javascript_target(href, expected):
    "javascript: targets are dropped, the link text stays (#1203)."
    text = "Some text for the article body. " * 10
    htmlstring = f'<html><body><article><p>{text}</p><p>Click <a href="{href}">this</a> now.</p></article></body></html>'
    result = extract(htmlstring, url="https://example.org/a", output_format="markdown", include_links=True)
    assert result.splitlines()[-1] == expected
    for fmt in ("xml", "html"):
        result = extract(htmlstring, url="https://example.org/a", output_format=fmt, include_links=True)
        assert ("javascript:" in result.lower()) == ("javascript:x" in href)


@pytest.mark.parametrize("output_format", ["markdown", "txt"])
def test_links_reference_format(output_format):
    "include_links='reference' emits [text][n] references and appends deduplicated definitions."
    doc = (
        '<html><body><article><p>See <a href="https://a.org/x">one</a>, '
        '<a href="https://b.org/y z">two</a>, <a>plain</a> and '
        '<a href="https://a.org/x">one again</a>.</p></article></body></html>'
    )
    expected = "See [one][1], [two][2], plain and [one again][1].\n\n[1]: https://a.org/x\n[2]: <https://b.org/y z>"
    assert extract(doc, output_format=output_format, include_links="reference", config=ZERO_CONFIG) == expected


def test_links_reference_preserves_inline_and_validates():
    "include_links=True stays inline and invalid link values raise ValueError."
    doc = '<html><body><article><p>Read <a href="https://a.org/x">one</a>.</p></article></body></html>'
    assert extract(doc, output_format="markdown", include_links=True, config=ZERO_CONFIG) == "Read [one](https://a.org/x)."
    for bad in ("invalid", 1):
        with pytest.raises(ValueError):
            extract(doc, include_links=bad, config=ZERO_CONFIG)


def test_links_reference_block_wrapper():
    "Block-wrapping links that do not render are skipped without consuming reference numbers."
    doc = (
        "<html><body><article>"
        '<p>Read the <a href="https://a.org/">first link</a> here.</p>'
        '<a href="https://b.org/"><p><b>Book a demo</b> to see the platform.</p></a>'
        '<p>Read the <a href="https://c.org/">third link</a> here.</p>'
        "</article></body></html>"
    )
    result = extract(doc, output_format="markdown", include_links="reference", config=ZERO_CONFIG)
    assert result == (
        "Read the [first link][1] here.\n\n\nRead the [third link][2] here.\n\n[1]: https://a.org/\n[2]: https://c.org/"
    )


def test_empty_anchor_keeps_heading_text():
    """An empty permalink anchor must not drop the heading text after it (#1024)."""
    paragraph = "Lorem ipsum dolor sit amet consectetur adipiscing elit. " * 5
    htmlstring = f'<html><body><article><h2><a href="#install"></a>Installation</h2><p>{paragraph}</p></article></body></html>'
    assert extract(htmlstring, output_format="markdown", include_links=True).startswith("## Installation")
    assert extract(htmlstring, output_format="txt", include_links=True).startswith("Installation")
    assert '"text": "Installation' in extract(htmlstring, output_format="json", include_links=True)


@pytest.mark.parametrize("links", [False, True])
@pytest.mark.parametrize(
    "heading",
    [
        'Install<a class="headerlink" href="#install">¶</a>ation',
        '<a class="doc-anchor" href="#installation">§</a>Installation',
        'Install<a class="extra headerlink extra" href="#install"> ¶ </a>ation',
        'Install<span><a class="headerlink" href="#install">¶</a></span>ation',
        '<span><a class="doc-anchor" href="#installation">§</a>Install</span>ation',
        'Install<em><a class="extra headerlink" href="#install"> ¶ </a></em>ation',
        'Install<em><span><a class="headerlink" href="#install">¶</a></span></em>ation',
    ],
)
def test_heading_permalink_symbols(links, heading):
    "Decorative documentation permalinks carry no heading content, but their tails do."
    paragraph = "Some text. " * 30
    document = f"<html><body><article><h2>{heading}</h2><p>{paragraph}</p></article></body></html>"
    for output_format in ("markdown", "txt", "xml"):
        result = extract(document, output_format=output_format, include_links=links)
        if output_format == "markdown":
            assert result.startswith("## Installation\n")
        elif output_format == "txt":
            assert result.startswith("Installation\n")
        else:
            assert '<head rend="h2">Installation</head>' in result


@pytest.mark.parametrize("links", [False, True])
@pytest.mark.parametrize(
    "content",
    [
        '<h2>Read<a class="headerlink" href="https://example.org/#section">§</a></h2>',
        '<h2>Read<a class="not-headerlink" href="#section">¶</a></h2>',
        '<h2>Read<a href="#section">§</a></h2>',
        '<h2>Read<a class="headerlink" href="">¶</a></h2>',
        '<h2>Read<a class="headerlink" href="#">§</a></h2>',
        "<h2>Literal ¶ and §</h2>",
        '<p>Prose<a class="headerlink" href="#section">¶</a> and §</p>',
        '<h2>Read<span><a class="headerlink" href="https://example.org/#section">§</a></span></h2>',
        '<h2>Read<span><a class="not-headerlink" href="#section">¶</a></span></h2>',
        '<p>Prose<span><a class="headerlink" href="#section">¶</a></span> and §</p>',
    ],
)
def test_heading_permalink_symbols_preserve_content(links, content):
    "Meaningful links, ordinary symbols and non-heading links must survive."
    paragraph = "Some text. " * 30
    document = f"<html><body><article>{content}<p>{paragraph}</p></article></body></html>"
    result = extract(document, output_format="xml", include_links=links)
    assert html.fromstring(content).text_content() in "".join(etree.fromstring(result.encode()).itertext())


@pytest.mark.parametrize("links", [False, True])
def test_heading_permalink_symbols_preserve_wrapper_whitespace(links):
    "Removing an empty wrapper must preserve its whitespace and following text."
    paragraph = "Some text. " * 30
    document = (
        '<html><body><article><h2>Install<em> <a class="headerlink" href="#install">¶</a></em>ation</h2>'
        f"<p>{paragraph}</p></article></body></html>"
    )
    result = extract(document, output_format="markdown", include_links=links)
    assert result.startswith("## Install ation\n")


def test_empty_element_whitespace_tail():
    """A whitespace-only tail outside a cell must not leak into the next block (#1024)."""
    body = "<doc><p>alpha beta gamma delta</p><span></span>\n   <p>epsilon zeta eta theta</p></doc>"
    assert _md(body, include_formatting=False) == "alpha beta gamma delta\nepsilon zeta eta theta"
    assert "\n   " not in _md(body)
    # inside a cell the same whitespace still separates the cell content
    cell = "<doc><table><row><cell>alpha<span></span> <b>beta</b></cell><cell>gamma</cell></row></table></doc>"
    assert "| alpha beta | gamma |" in _md(cell)


def test_tei():
    """test TEI-related functions"""
    # open local resources to avoid redownloading at each run
    with open(path.join(RESOURCES_DIR, "httpbin_sample.html"), encoding="utf-8") as f:
        teststring = f.read()
    # download, parse and validate simple html file
    result1 = extract(teststring, "mocked", fast=True, output_format="xmltei", tei_validation=False)
    result2 = extract(teststring, "mocked", fast=True, output_format="xmltei", tei_validation=True)
    assert result1 is not None
    assert result1 == result2
    assert xml.validate_tei(etree.fromstring(result1)) is True
    assert xml.validate_tei(etree.fromstring(teststring)) is False
    # test with another file
    with open(path.join(RESOURCES_DIR, "http_sample.html"), encoding="utf-8") as f:
        teststring = f.read()
    # download, parse and validate simple html file
    result = extract(teststring, "mocked", fast=True, include_comments=True, output_format="xmltei", tei_validation=False)
    assert result is not None  # and '<p>license</p>' in result
    assert xml.validate_tei(etree.fromstring(result)) is True
    result = extract(teststring, "mocked", fast=True, include_comments=False, output_format="xmltei", tei_validation=False)
    assert result is not None  # and '<p>license</p>' in result
    assert xml.validate_tei(etree.fromstring(result)) is True
    # include ID in metadata
    result = extract(teststring, "mocked", fast=True, output_format="xmltei", tei_validation=False, record_id="0001")
    assert result is not None
    assert xml.validate_tei(etree.fromstring(result)) is True
    # test header + metadata
    tei = etree.Element("TEI", xmlns="http://www.tei-c.org/ns/1.0")
    header = etree.SubElement(tei, "teiHeader")
    docmeta = Document()
    docmeta.categories, docmeta.tags = [], []
    docmeta.title = "Title"
    assert xml.write_fullheader(header, docmeta) is not None
    docmeta.sitename = "Site Name"
    docmeta.date = "2021-01-01"
    assert xml.write_fullheader(header, docmeta) is not None
    docmeta.date = None
    assert xml.write_fullheader(header, docmeta) is not None
    docmeta.hostname = "hostname"
    assert xml.write_fullheader(header, docmeta) is not None
    docmeta.sitename = None
    docmeta.license = "CC BY-SA"
    docmeta.url = "https://test.org/"
    docmeta.categories = ["cat1", "cat2"]
    assert xml.write_fullheader(header, docmeta) is not None
    docmeta.date = "2021-01-01"
    assert xml.write_fullheader(header, docmeta) is not None
    docmeta.title, docmeta.sitename = None, None
    assert xml.write_fullheader(header, docmeta) is not None
    htmlstring = html.fromstring("<html><head/><body><div><h2><p>text</p></h2></div></body></html>")
    extracted = extract(htmlstring, url="mocked", fast=True, output_format="xmltei", config=ZERO_CONFIG)
    assert xml.validate_tei(etree.fromstring(extracted)) is True
    htmlstring = html.fromstring("<html><body><article><h1>title</h1><h2>subtitle</h2><p>text</p></article></body></html>")
    extracted = extract(htmlstring, url="mocked", fast=True, output_format="xmltei", config=ZERO_CONFIG)
    assert '<ab rend="h1" type="header">title</ab>' in extracted
    assert '<ab rend="h2" type="header">subtitle</ab>' in extracted
    htmlstring = html.fromstring(
        """<html>
        <body><article>
            <h2><div>
              <p>content</p>
              <ul>
                <li>text1</li>
                <li>text2</li>
              </ul>
            </div></h2>
            <p>Following paragraph.</p>
        </article></body>
        </html>"""
    )
    extracted = extract(htmlstring, url="mocked", fast=True, output_format="xmltei", config=ZERO_CONFIG)
    assert '<ab rend="h2" type="header">content<list rend="ul"><item>text1' in extracted.replace("\n", "")
    # merge double elements
    tree = html.fromstring(
        """<html>
        <body>
            <p><p>
              <span><p>content</p></span>
            </p></p>
        </body>
        </html>"""
    )
    tree = xml.remove_empty_elements(xml.strip_double_tags(tree))
    result = sanitize(etree.tostring(tree, encoding="unicode")).replace("\n", "")
    assert result == "<html><body><p><span>content</span></p></body></html>"
    tree = html.fromstring(
        """
    <html>
        <body>
            <div>
                <div>
                    <p>
                        <p>text</p>
                    <p>
                </div>
            </div>
        </body>
    </html>
    """
    )
    xml.strip_double_tags(tree)
    assert tree.find(".//div/div") is not None
    assert tree.find(".//p/p") is None
    tree = etree.XML(
        """
    <html><body>
        <div>
            <p>text1<lb/>text2<p>text3</p><lb/>text4</p>
            <p>text5<p>text6</p></p>
        </div>
    </body></html>
    """
    )
    xml.strip_double_tags(tree)
    assert tree.find(".//p/p") is None
    tree = etree.XML(
        """
    <html><body>
        <div>
            <p>text1<lb/>text2<p>text3</p><lb/>text4</p>
            <p>text5<p>text6<p>text7</p></p></p>
        </div>
    </body></html>
    """
    )
    xml.strip_double_tags(tree)
    assert tree.find(".//p/p") is None
    assert "text7" in etree.tostring(tree, encoding="unicode")
    # nested elements with same tag not merged
    tree = html.fromstring(
        """<html>
        <body>
            <div>
                <p>
                  <list>
                    <item>
                        <p>text</p>
                    </item>
                  </list>
                </p>
                <p>
                    <table>
                      <row>
                        <cell>
                          <p>text1</p>
                         </cell>
                      </row>
                    </table>
                </p>
                <p>
                    <note>
                      <p>text2</p>
                    </note>
                </p>
                <p>
                    <quote>
                        <p>text3</p>
                    </quote>
                </p>
                <p>
                    <figure>
                        <p>text4</p>
                    </figure>
                </p>
            </div>
        </body>
    </html>"""
    )
    xml.strip_double_tags(tree)
    for parent_tag in ["item", "cell", "quote", "note", "figure"]:
        assert tree.find(f".//{parent_tag}/p") is not None


@pytest.mark.parametrize(
    "div,expected",
    [
        ("text", "<p>text</p>"),
        ("<div>text1<p>text2</p></div>", "<div><p>text1 text2</p></div>"),
        ("<div>text1<head>text2</head></div>", '<div><p>text1</p><ab type="header">text2</ab></div>'),
        ("<div>text1<p>text2</p></div>has to be there", "<div><p>text1 text2 has to be there</p></div>"),
        (
            "<div>text1<quote>text2</quote></div>has to be there",
            "<div><p>text1</p><quote>text2</quote><p>has to be there</p></div>",
        ),
        ("<div>text1<p>text2</p>has to be there</div>", "<div><p>text1 text2 has to be there</p></div>"),
    ],
)
def test_check_tei_loose_text(div, expected):
    "check_tei wraps loose text and merges it into the neighbouring paragraph."
    cleaned = xml.check_tei(etree.fromstring(f"<TEI><text><body><div>{div}</div></body></text></TEI>"), "fake_url")
    assert etree.tostring(cleaned.find(".//body/div"), encoding="unicode") == f"<div>{expected}</div>"


def test_htmlprocessing(options):
    """test html-related functions"""
    assert xml.xmltotxt(None, include_formatting=False) == ""

    options.tables = True
    assert tree_cleaning(etree.Element("html"), options) is not None
    assert trafilatura.htmlprocessing.prune_html(etree.Element("unwanted")) is not None
    mydoc = html.fromstring(
        '<html><body><table><a href="">Link</a></table><img src="test.jpg"/><u>Underlined</u><tt>True Type</tt><sub>Text</sub><sup>Text</sup></body></html>'
    )
    options.formatting, options.images, options.links = True, True, True
    myconverted = convert_tags(mydoc, options)
    assert myconverted.xpath(".//ref")
    assert myconverted.xpath(".//graphic")
    assert myconverted.xpath('.//hi[@rend="#t"]')
    assert myconverted.xpath(".//table")

    # multiple images inside a link must keep their original order after being
    # lifted out of the <ref> (addnext reverses order if iterated forward)
    multi_img = html.fromstring(
        '<html><body><a href="/x"><img src="a.jpg"/><img src="b.jpg"/><img src="c.jpg"/></a></body></html>'
    )
    options.images, options.links = True, True
    multi_converted = convert_tags(multi_img, options)
    srcs = [g.get("src") for g in multi_converted.iter("graphic")]
    assert srcs == ["a.jpg", "b.jpg", "c.jpg"]

    options.images, options.tables = True, False
    myconverted = tree_cleaning(mydoc, options)
    assert myconverted.xpath(".//graphic")
    assert not myconverted.xpath(".//table")
    mydoc = html.fromstring("<html><body><article><h1>Test headline</h1><p>Test</p></article></body></html>")
    assert '<head rend="h1">Test headline</head>' in extract(copy(mydoc), output_format="xml", config=ZERO_CONFIG, fast=True)
    assert '<ab rend="h1" type="header">Test headline</ab>' in extract(
        copy(mydoc), output_format="xmltei", config=ZERO_CONFIG, fast=True
    )

    # merge with parent function
    element = etree.Element("test")
    xml.delete_element(element)
    assert etree.tostring(element) == b"<test/>"
    element = etree.Element("test")
    xml.merge_with_parent(element)
    assert etree.tostring(element) == b"<test/>"

    mydoc = html.fromstring("<html><body><p><span>A</span><span>B</span><span>C</span></p></body></html>")
    for element in mydoc.iter("span"):
        xml.merge_with_parent(element)
    assert b"<p>A B C</p>" in etree.tostring(mydoc)
    mydoc = html.fromstring("<html><body><p><span>A</span><span>B</span> tail<span>C</span></p></body></html>")
    for element in mydoc.iter("span"):
        xml.merge_with_parent(element)
    assert b"<p>A B tail C</p>" in etree.tostring(mydoc)

    # paywalls
    my_html = '<html><body><main><p>1</p><p id="premium">2</p><p>3</p></main></body></html>'
    assert extract(my_html, config=ZERO_CONFIG, fast=True) == "1\n3"
    assert extract(my_html, config=ZERO_CONFIG, fast=False) == "1\n3"
    # fencedframe
    fenced_html = "<html><body><article><p>real</p><fencedframe><p>ad</p></fencedframe><p>more</p></article></body></html>"
    assert "ad" not in extract(fenced_html, config=ZERO_CONFIG, fast=True)
    assert "ad" not in extract(fenced_html, config=ZERO_CONFIG, fast=False)
    fenced_outer = "<html><body><fencedframe><article><h1>ad</h1><p>buy now buy now buy now buy now</p></article></fencedframe></body></html>"
    assert "ad" not in extract(fenced_outer, config=ZERO_CONFIG, fast=False)
    assert extract(fenced_outer) is None
    # test tail of node deleted if set as text
    node = etree.fromstring("<div><p></p>tail</div>")[0]
    trafilatura.htmlprocessing.process_node(node, options)
    assert node.text == "tail"
    assert node.tail is None
    node = etree.fromstring("<list><item></item>text in tail</list>")[0]
    trafilatura.htmlprocessing.process_node(node, options)
    assert node.text == "text in tail"
    assert node.tail is None
    line_break = etree.fromstring("<p><lb/>tail</p>")[0]
    trafilatura.htmlprocessing.process_node(line_break, options)
    assert line_break.text is None
    assert line_break.tail == "tail"
    node = etree.fromstring("<div><p>some text</p>tail</div>")[0]
    trafilatura.htmlprocessing.process_node(node, options)
    assert node.text == "some text"
    assert node.tail == "tail"
    node = etree.fromstring("<p><ref target='url'><hi rend='#b'>bold</hi>inner</ref>outer</p>")[0]
    processed = trafilatura.htmlprocessing.handle_textnode(node, options)
    assert processed.tail == "outer"
    node = etree.fromstring("<p><ref target='url'>text</ref>tail</p>")[0]
    processed = trafilatura.htmlprocessing.handle_textnode(node, options)
    assert processed.tail == "tail"
    assert processed.text == "text"
    node = etree.fromstring("<p><ref target='url'></ref>tail</p>")[0]
    processed = trafilatura.htmlprocessing.handle_textnode(node, options)
    assert processed.tail == ""
    assert processed.text == "tail"
    node = etree.fromstring("<p><ref target='url'>text<hi rend='#b'>bold</hi></ref>tail</p>")[0]
    processed = trafilatura.htmlprocessing.handle_textnode(node, options)
    assert processed.tail == "tail"
    assert processed.text == "text"

    # fix for bug 807
    node = html.fragment_fromstring("<div><p><span>span</span> span tail</p> p tail </div>")
    assert node.text_content() == "span span tail p tail "
    prune = etree.XPath(".//span")
    processed = trafilatura.htmlprocessing.prune_unwanted_nodes(node, [prune])
    assert node.text_content() == " span tail p tail "

    # link_density_test_tables: a text-rich table whose only <ref> links carry no text
    # (e.g. icon/flag links wrapping images) has zero link text -> not boilerplate, kept
    linkless_table = html.fromstring("<table><cell>" + "word " * 50 + '<ref target="/x"></ref></cell></table>')
    assert trafilatura.htmlprocessing.link_density_test_tables(linkless_table) is False
    # short table (elemlen < 200) is never removed regardless of link ratio
    assert (
        trafilatura.htmlprocessing.link_density_test_tables(
            html.fromstring("<table><cell>short " + '<ref target="/x">link</ref> ' * 5 + "</cell></table>")
        )
        is False
    )
    # replace_element_text: an empty <ref> (no text) yields an empty string
    assert xml.replace_element_text(etree.Element("ref"), include_formatting=False) == ""

    # regression #797: a code block with a tailless <lb> must not emit a literal "None"
    code = etree.fromstring("<code>print(1)<lb/></code>")
    code_md = xml.replace_element_text(code, include_formatting=True)
    assert "None" not in code_md
    assert "print(1)" in code_md

    # handle_paragraphs: a trailing <lb> with no tail is stripped from the output
    para = etree.fromstring("<p>text<lb>x</lb></p>")
    processed = handle_paragraphs(para, {"p", "lb"}, options)
    assert processed is not None
    assert not processed.findall(".//lb")

    # handle_paragraphs: non-INLINE_CARRIED children of <hi> are stripped with a leading space
    fmt_opts = core.Extractor(formatting=True)
    para = etree.fromstring('<p><hi rend="#b">pre<quote>mid</quote>end</hi></p>')
    hi = handle_paragraphs(para, set(TAG_CATALOG), fmt_opts).find("hi")
    assert hi is not None
    assert "pre" in hi.text
    assert " mid" in hi.text

    para = etree.fromstring('<p><hi rend="#b">start<lb/>tail</hi></p>')
    hi = handle_paragraphs(para, set(TAG_CATALOG) | {"lb"}, fmt_opts).find("hi")
    assert hi is not None
    assert " tail" in hi.text


@pytest.mark.parametrize("widget_words,pruned", [(300, False), (3, True)])
def test_prune_unwanted_nodes_guard(widget_words, pruned):
    "An over-pruning trip leaves the same subtree in place, recovery matches elements by identity."
    doc = html.fromstring(
        "<html><body><div><p>real text</p><div class='widget'>" + "x " * widget_words + "</div></div></body></html>"
    )
    node = doc.find(".//div")
    before = doc.text_content()
    result = trafilatura.htmlprocessing.prune_unwanted_nodes(node, [etree.XPath(".//div[@class='widget']")], with_backup=True)
    assert result is node
    assert result.getparent() is doc.find(".//body")
    assert (doc.text_content() != before) is pruned


# pages of the frame tests: ~ stands for the filler text, _check_frame reads the Kept and Dropped marks
_FILLER = "This sentence carries real article content for the frame test. " * 8
_NAV = "<div>" + "".join(f"<a href='/s{i}'>Section {i}</a> " for i in range(12)) + "</div>"
_LEAD = "Kept lead of a div, long enough to be taken as a paragraph."
_ONE, _TWO, _OTHER = (f"<div class='article-body'><p>{mark}. ~</p></div>" for mark in ("Kept one", "Kept two", "Dropped part"))
_BOX = "<div class='box'><p>Dropped box. ~</p></div>"
_TABLE = "<table><tr><th>Kept service</th><th>Tip</th></tr><tr><td>Kept coffee</td><td>2 dollars</td></tr></table>"
_LINK = "<a href='https://example.org/x'>more</a>"


def _check_frame(body, **kwargs):
    "What the page marks as Kept comes out once and in page order, what it marks as Dropped not at all."
    page = f"<html><body>{body.replace('~', _FILLER)}</body></html>"
    result = extract(page, **{"fast": True, "config": ZERO_CONFIG, **kwargs}) or ""
    marks = re.findall(r"(?:Kept|Dropped) \w+", body)
    assert re.findall(r"(?:Kept|Dropped) \w+", result) == [m for m in dict.fromkeys(marks) if m.startswith("Kept")]


def _posts(*marks, attrs="class='post'", link=""):
    return "".join(f"<article {attrs.format(i)}><p>{mark}. ~~</p><p>Next.</p>{link}</article>" for i, mark in enumerate(marks))


@pytest.mark.parametrize(
    "body",
    [
        # #488, #780: an article split over sibling elements sharing the frame's class is extracted whole
        f"<div>{_ONE}{_TWO}</div>",
        *(f"<div>{_ONE}{_TWO}</div>".replace("article-body", c) for c in ("text", "FulltextWrapper")),
        # headings and paragraphs between sibling peers stay in the merged frame, in order
        f"<div>{_ONE}<h2>Kept heading</h2><p>Kept between.</p>{_TWO}</div>",
        # but not those around them
        f"<div><p>Dropped intro.</p>{_ONE}{_TWO}<p>Dropped outro.</p></div>",
        # a same-tag block sharing a class with them stays, also before the first peer
        f"<div>{_ONE}<div class='article-body intro'><p>Kept between.</p></div>{_TWO}</div>",
        f"<div><div class='article-body intro'><p>Kept intro.</p></div><h2>Kept heading</h2>{_ONE}{_TWO}</div>".replace(
            "article-body", "text"
        ),
        # the merged frame holds the peers, not same-tag boxes around them, other-tag boxes between are pruned
        f"{_BOX}<div>{_ONE}{_BOX}{_TWO}</div>",
        f"<div>{_ONE}<aside><p>Dropped box. ~</p></aside>{_TWO}</div>",
        f"<div>{_ONE}<ul class='related'><li><a href='/a'>Dropped a</a></li><li><a href='/b'>Dropped b</a></li></ul>{_TWO}</div>",
        # linked peers merge if a full-size peer sits among more text outside the peers (accordion)
        (
            f"<div><p>Kept intro. ~~~</p><div class='article-body'><p>Kept one. ~</p>{_LINK}</div>"
            f"<div class='article-body'><p>Kept two. ~~~~</p>{_LINK}</div><p>Kept outro. ~~~</p></div>"
        ),
        # teaser cards linking out stay apart, links within the site do not count
        f"<div>{_ONE}{_OTHER}</div>".replace("</div>", f"{_LINK}</div>", 2),
        f"<div>{_ONE}{_TWO}</div>".replace("</div>", "<a href='/x'>more</a></div>", 2),
        # sibling articles all linking out or with ids are separate items, whatever their size
        f"<div>{_posts('Kept one', 'Dropped two', link=_LINK)}</div>",
        "<div>{}</div>".format(_posts("Kept one", "Dropped two", attrs="class='post' id='p{}'")),
        # #432: peers in different containers merge inside one article, as the whole article
        f"<article><div>{_ONE}</div><section><h3>Kept heading</h3><p>Kept between. ~</p>{_TWO}</section></article>",
        f"<article>{_ONE}<div>{_TWO}</div></article>",
        # #780: elsewhere only twins of the frame merge, without the rest of their container
        f"<div><div>{_ONE}</div><div>{_TWO}</div>{_BOX}</div>",
        # sentences between the twins come along, short texts do not
        f"<div><div>{_ONE}</div><p>Kept between. ~</p><p>Dropped caption</p><div>{_TWO}</div></div>",
        # also at another depth, or with a fifth of the frame's text
        f"<div><div>{_ONE}</div><div><section>{_TWO}</section></div></div>",
        "<div><div>{}</div><div>{}</div></div>".format(_ONE.replace("~", "~" * 8), _TWO.replace("~", "~~")),
        # no twins: article items, or parts holding less than a fifth of their container (a quarter merges, a sixth not)
        "<div><div>{}</div><div>{}</div></div>".format(_posts("Kept one"), _posts("Dropped two")),
        f"<div><div>{_ONE}</div><div>{_TWO}</div><p>Dropped rest. ~~~~~~</p></div>",
        f"<div><div>{_ONE}</div><div>{_OTHER}</div><p>Dropped rest. ~~~~~~~~~~</p></div>",
        # tiny peers stay apart, so does a whole document in front (preloaded next article), so do generic layout columns
        f"<div>{_ONE}{_OTHER}</div>".replace("<p>", "<p>Short.</p><p>").replace("~", "Short text of the block."),
        f"<div>{_ONE}{_OTHER}</div>".replace("~", "~" * 12, 1),
        f"<div>{_ONE}{_OTHER}</div>".replace("article-body", "content"),
        # each peer's own lead text stays first in it after a merge, also without a sentence end
        f"<div>{_ONE}{_TWO}</div>".replace("<p>", "Kept first<p>", 1).replace("'><p>", "'>Kept second<p>"),
        # small matches in or between merged peers are pruned
        f"<div>{_ONE}<p class='message'>Dropped note.</p>{_TWO}</div>".replace(
            "</div>", "<p class='message'>Dropped a.</p></div>", 1
        ),
        # #21, #585: the lead text of a div holding blocks is kept, a byline without sentence ending is not
        (
            f"<div class='article-body'><div>{_LEAD}<p>~</p></div>"
            "<div>Dropped byline of the newspaper's staff writer on Tuesday at 10 am<p>~</p></div></div>"
        ),
        # the start of a code block is no lead, the block is copied as a whole
        f"<article><div class='w3-code'>{_LEAD}<p>Kept child. ~</p></div></article>",
        # a heading followed only by a div lead is not a trailing title
        f"<div class='article-body'><p>Kept one. ~</p><p>Kept two. ~</p><h2>Kept heading</h2><div>{_LEAD}<ul><li></li></ul></div></div>",
        # a lead repeated further down, or by a twin div, is emitted once, before its block
        f"<div class='article-body'><div>{_LEAD}<p>~</p><p>{_LEAD}</p></div></div>",
        f"<div class='article-body'><div>{_LEAD}<p>Kept one. ~</p></div><div>{_LEAD}<p>~</p></div></div>",
        # a rejected frame gives the lead back to its div, a later frame extracts it once, in place
        f"<article><p>Kept intro. ~</p><div class='article-body'><div>{_LEAD}<ul><li></li></ul></div></div><p>Kept outro. ~</p></article>",
        # a lead kept by a rejected frame survives, before its blocks, when no frame or a later one is accepted
        f"<article><div class='article-body'><div>{_LEAD}<p>Kept child.</p></div></div></article>",
        f"<article><div class='article-body'><div>{_LEAD}<p>Kept child.</p></div></div><p>Kept one. ~</p><p>Kept two. ~</p></article>",
        # a rejected frame that took the lead's blocks keeps the lead before them
        (
            f"<div id='content'><article><div>{_LEAD}<p>Kept child. ~</p><ul><li></li></ul></div></article>"
            "<p>Kept a. ~</p><p>Kept b. ~</p></div>"
        ),
        # a kept lead does not count as content: a later frame without text is not accepted because of it
        (
            f"<div class='post-content'><div>{_LEAD}<p>Kept child.</p></div></div><article><ul><li></li></ul></article>"
            "<div id='content'><p>Kept one. ~</p><p>Kept two. ~</p></div>"
        ),
        # without a match the best text region is the frame, not if most of its text is hidden: the whole page goes through the usual path
        (
            f"{_NAV}<div><p>Kept intro of the panels with enough words to count.</p>"
            "<div style='display:none'><p>Dropped panel. ~~~~~~~~</p></div></div><div><p>Kept one. ~</p><p>Kept two. ~</p></div>"
        ),
        # nor if the main pass keeps too little of it (a layout table), the recovery searches the whole page
        f"{_NAV}<table><tr><td><p>Kept cell. ~</p></td></tr><tr><td>Kept row. ~~~</td></tr></table><p>Kept loose. ~</p>",
        # a link-rich paragraph goes once the one after it is gone
        (
            "<div class='article-body'><p>Kept one. ~</p><p>Kept two. ~</p>"
            "<p><a href='/a'>Dropped text of a longer link</a> more</p><p><a href='/b'>Dropped link</a></p></div>"
        ),
        # in an article frame what follows the best region goes, also after an ancestor of the region
        f"<article><p>Kept opening.</p><div><p>Kept a. ~</p><p>Kept b. ~</p></div>{_NAV}<div><p>Dropped note.</p></div></article>",
        (
            f"<article><p>Kept opening.</p><section><div><p>Kept a. ~</p><p>Kept b. ~</p></div>{_NAV}</section>"
            "<div><p>Dropped note.</p></div></article>"
        ),
        # not in a merged frame: the region can be the first peer
        f"<div>{_ONE}<ul><li>{_NAV}</li></ul>{_TWO}</div>".replace("</p>", "</p><p>Kept more. ~~~</p>", 1),
        f"<article><section>{_ONE}</section>{_NAV}<section>{_TWO}</section></article>".replace(
            "</p>", "</p><p>Kept more. ~~~</p>", 1
        ),
        # not if the region holds too little of the frame, or if the frame is a generic one
        f"<article><p>Kept opening.</p><div><p>Kept a. ~</p><p>Kept b. ~</p></div>{_NAV * 9}<div><p>Kept note.</p></div></article>",
        f"<div id='content'><p>Kept opening.</p><div><p>Kept a. ~</p><p>Kept b. ~</p></div>{_NAV}<div><p>Kept note.</p></div></div>",
    ],
)
def test_frames(body):
    "Frame selection with the default options in fast mode."
    _check_frame(body)


@pytest.mark.parametrize(
    ("body", "kwargs"),
    [
        (f"<div>{_ONE}{_TWO}</div>", {"favor_precision": True}),
        (f"<div>{_ONE}{_TWO}</div>", {"favor_recall": True}),
        # with precision the posts of a thread merge, the later ones have no other way in
        ("<div>{}</div>".format(_posts("Kept one", "Kept two", attrs="class='post' id='p{}'")), {"favor_precision": True}),
        # include_links moves href to target
        (f"<div>{_ONE}{_OTHER}</div>".replace("</div>", f"{_LINK}</div>", 2), {"include_links": True}),
        # a div holding only inline elements is no lead, also with formatting on
        (
            (
                "<div class='article-body'><p>Kept one. ~</p><div>Dropped teaser text that is long enough for the lead rule to apply. "
                "<strong>Read more</strong></div></div>"
            ),
            {"include_formatting": True},
        ),
        (f"<div class='article-body'><div>{_LEAD}<p>~</p><p>{_LEAD}</p></div></div>", {"deduplicate": True}),
        # a frame holding little more than a div lead still gets the recovery pass
        (
            "<div class='article-body'><div>Kept lead. ~<p>Kept a.</p><p>Kept b.</p></div></div><p>Kept outside. ~~</p>",
            {"config": use_config()},
        ),
        # without a match the best text region is the frame, after the paragraph leading into it
        (
            (
                f"{_NAV}<div><p>Kept paragraph introducing the content below, a full sentence.</p>"
                f"<div><div><span>Kept a.</span> ~</div><div><span>Kept b.</span> ~</div></div><div><p>Dropped note.</p>{_NAV * 3}</div></div>"
            ),
            {"config": use_config()},
        ),
        # the text right after that paragraph and the region's own text stay, in page order
        *(
            (
                f"{_NAV}<p>Kept paragraph introducing the content{end}<div>Kept own text.<p>Kept a. ~</p><p>Kept b. ~</p></div>{_NAV * 3}",
                {"config": use_config()},
            )
            for end in (" below, a full sentence.</p>Kept stray text.", " below,<br>a full sentence.</p>")
        ),
        # that paragraph is not pruned as a teaser, and its length does not count against a short region
        *(
            (
                (
                    f"{_NAV}<p class='teaser'>Kept paragraph introducing the content below, a full sentence.{more}</p>"
                    "<div><h2>Kept heading</h2><p>Kept a. This sentence carries real article content, with enough words to count as a text.</p>"
                    "<p>Kept b. This sentence carries real article content, with enough words to count as a text.</p>"
                    "<ul><li>Kept point</li></ul></div>"
                ),
                {"config": use_config()},
            )
            for more in ("", " It goes on with more details." * 6)
        ),
        # the text right after a custom element stays, in a region or a named frame
        *(
            (
                f"{_NAV}<div{attrs}><x-emoji><i>E</i></x-emoji>Kept opening <a href='/a'>link</a> words. ~<br>Kept second. ~</div>",
                {"config": use_config()},
            )
            for attrs in ("", " class='article-body'")
        ),
        # that paragraph does not make up for a region the main pass keeps too little of (a layout table)
        (
            (
                f"{_NAV}<p>Kept paragraph introducing the content below, a full sentence. ~~ End.</p>"
                f"<table><tr><td><p>Kept cell. ~</p></td></tr><tr><td>Kept row. ~~~</td></tr></table>{_NAV}"
            ),
            {"config": use_config()},
        ),
        # the div of an accepted lead is consumed, the recall recovery does not emit it again
        (
            f"<div class='article-body'><div>{_LEAD}<p>Kept a.</p><p>Kept b.</p></div></div><p>Kept outside. ~~</p>",
            {"config": use_config(), "favor_recall": True, "fast": False},
        ),
    ],
)
def test_frames_options(body, kwargs):
    "Frame selection depending on the options."
    _check_frame(body, **kwargs)


def test_region_lead_inline():
    "A paragraph before the region does not split the region's own text at inline elements."
    lead = "A paragraph introducing the content below, a full sentence."
    body = f"{_NAV}<p>{lead}</p><div>Own text with a <b>bold</b> word and a <a href='/z'>linked</a> one. {_FILLER}<br>Second line. {_FILLER}</div>"
    result = extract(
        f"<html><body>{body}</body></html>", output_format="markdown", include_links=True, fast=True, config=use_config()
    )
    assert lead in result
    assert "Own text with a **bold** word and a [linked](/z) one." in result


@pytest.mark.parametrize(
    "block",
    [
        # Webflow puts custom HTML such as article tables into w-embed blocks, other embeds are discarded
        *(f"<div class='{c}'>{_TABLE}</div>" for c in ("w-embed", "rich-text w-embed")),
        *(f"<div class='{c}'>{_TABLE}</div>".replace("Kept", "Dropped") for c in ("embed", "arrow-embed")),
        # blocks pairing an icon with text and expanded texts are content, not page chrome
        *(f"<div class='{c}'>{_TABLE}</div>" for c in ("feature-with-icon", "section-icon-with-details", "text-expanded")),
        # text-to-speech player widgets
        *(
            f"<div class='{c}'><h3>Dropped title</h3><p>Dropped note</p><div><span>0:00</span> / <span>3:12</span></div></div>"
            for c in ("AudioPlayer wp-block-ee-audio-player", "audio-player")
        ),
    ],
)
def test_article_blocks(block, fast):
    "Blocks of an article kept or discarded by their class."
    _check_frame(f"<article><p>Kept one. ~</p>{block}<p>Kept two. ~</p></article>", fast=fast, config=use_config())


@pytest.mark.parametrize("recall", [False, True])
@pytest.mark.parametrize(("images", "mark"), [(False, "Dropped"), (True, "Kept")])
def test_captions_only_with_images(fast, recall, images, mark):
    "Image captions are left out unless images are included."
    body = f"<article><p>Kept one. ~</p><p class='wp-caption-text'>{mark} view of the harbor.</p></article>"
    _check_frame(body, fast=fast, favor_recall=recall, include_images=images, config=use_config())


@pytest.mark.parametrize("style", ["DISPLAY: none", "display:  none ;", "display : none", "Visibility : Hidden"])
def test_hidden_style_spelling(style):
    "CSS ignores case and spaces around the colon, in the article and in the comments."
    hidden = f"<div style='{style}'><p>Dropped panel.</p></div>"
    article = f"<article><p>Kept one. ~</p>{hidden}<p>Kept two. ~</p></article>"
    _check_frame(
        f"{article}<div id='comments'><p>Kept comment of a reader.</p>{hidden}</div>", fast=False, config=use_config()
    )


def test_frame_leads_duplicate_test():
    "A lead tried in rejected frames counts once toward the duplicate test, a paragraph leading into a region is subject to it."
    lead = "The lead text of the story is long enough to count here and for the duplicate test, which looks at 100 characters or more."
    frame = f"<div class='article-body'><article><div class='post'><div>{lead}<div>x</div></div></div></article>{'<p>~</p>' * 2}</div>"
    region = f"{_NAV}<div><p>{lead}</p><div><p>Kept a. ~</p><p>Kept b. ~</p></div>{_NAV}</div>"
    LRU_TEST.clear()
    assert lead in extract(f"<html><body>{frame.replace('~', _FILLER)}</body></html>", fast=True, deduplicate=True)
    assert LRU_TEST.get(lead) == 1
    LRU_TEST.put(lead, 10)
    result = extract(
        f"<html><body>{region.replace('~', _FILLER)}</body></html>", fast=True, deduplicate=True, config=ZERO_CONFIG
    )
    LRU_TEST.clear()
    assert "Kept b" in result
    assert lead not in result


def test_frame_lead_repeated_in_later_frame():
    "A lead kept from a rejected frame and repeated in the accepted one is emitted once, at its later place."
    body = (
        f"<div class='post-content'><div>{_LEAD}<p>Kept child.</p></div></div>"
        f"<div id='content'><p>{_LEAD}</p><p>Kept one. {_FILLER}</p><p>Kept two. {_FILLER}</p></div>"
    )
    result = extract(f"<html><body>{body}</body></html>", fast=True, config=ZERO_CONFIG)
    assert re.findall(r"Kept \w+", result) == ["Kept child", "Kept lead", "Kept one", "Kept two"]


def test_region_lead_in_text():
    "The text returned with the body includes the paragraph leading into the region."
    blocks = f"<div><p>Kept a. {_FILLER}</p><p>Kept b. {_FILLER}</p></div>"
    page = f"<html><body>{_NAV}<div><p>{_LEAD}</p>{blocks}<div>{_NAV * 3}</div></div></body></html>"
    options = core.Extractor()
    body, text = extract_content(convert_tags(html.fromstring(page), options), options)
    assert text.startswith(_LEAD)
    assert text == trim(" ".join(body.itertext()))


_LONG_P = f"<p>{'Long text. ' * 100}</p>"
_LEAD_ITEM = "<div>Sentence number {0} is long enough to be taken as the lead of its div."


def _main_pass(tree):
    options = core.Extractor()
    me._extract(convert_tags(tree, options), options)


@pytest.mark.parametrize(
    "start,item,number,run",
    [
        pytest.param(f"<article>{_LONG_P}", f"{_LEAD_ITEM}<p>Short {{0}}.</p></div>", 16000, _main_pass, id="leads"),
        pytest.param(f"{_LONG_P}<article>", f"{_LEAD_ITEM}<table></table></div>", 24000, _main_pass, id="rejected-leads"),
        pytest.param(
            "<main>",
            f"<div class='text'><p>{{0}} {'Long text. ' * 30}</p></div>",
            40000,
            lambda tree: me._merge_peers(tree.find(".//div"), tree),
            id="peers",
        ),
        pytest.param(
            "<div>",
            "Line {0} of a plain text page.<br>",
            20000,
            lambda tree: external.try_justext(tree, None),
            id="justext-lines",
        ),
        # without h1 only the first h2 is looked up, not the h2s preceding each shell
        pytest.param(
            "", "<div class='infinite-scroll'><h2>Title {0}</h2></div>", 3000, xp.RAW_TREE_PRUNE_XPATH[0], id="scroll-shells"
        ),
    ],
)
def test_large_pages_linear(start, item, number, run):
    "Many blocks of a kind do not take quadratic time."
    tree = html.fromstring(f"<html><body>{start}{''.join(map(item.format, range(number)))}</body></html>")
    begin = time.perf_counter()
    run(tree)
    assert time.perf_counter() - begin < 3


def test_extract_restored_subtree_not_extracted_twice():
    "A later BODY_XPATH pass sees the restored subtree with its consumed paragraph marked done."
    hidden = "<div style='display:none'>" + "Hidden block sentence. " * 30 + "</div>"
    page = (
        "<html><body><main id='content'><article><p>Lead paragraph of the story.</p>"
        f"{hidden}</article><p>Outside paragraph one.</p></main></body></html>"
    )
    result = extract(page, fast=True, config=ZERO_CONFIG)
    assert result.count("Lead paragraph of the story.") == 1
    assert "Outside paragraph one." in result


@pytest.mark.parametrize(
    "link",
    ['<a href="https://example.org/plots">three plots</a>', '<a href="https://example.org/plots"><b>three plots</b></a>'],
)
def test_readability_div_keeps_inline_link(link):
    "An inline anchor must not split a div's sentence into separate paragraphs (#585)."
    sentence = f"The garden team measured {link} before planting the seeds."
    tree = html.fromstring(f"<html><body><div>{sentence}</div></body></html>")
    ReadabilityDocument(tree).transform_misused_divs_into_paragraphs()
    paragraph = tree.find(".//body/p")
    assert paragraph is not None
    assert paragraph.text_content() == "The garden team measured three plots before planting the seeds."
    assert paragraph.find("a").get("href") == "https://example.org/plots"
    assert paragraph.find("p") is None


@pytest.mark.parametrize("block", ["div", "p", "blockquote", "article", "aside", "address"])
def test_readability_div_keeps_linked_blocks(block):
    "A link wrapping a block still prevents conversion of its containing div to a paragraph."
    tree = html.fromstring(
        f'<html><body><div><a href="https://example.org/plots"><{block}>Plot measurements</{block}></a></div></body></html>'
    )
    ReadabilityDocument(tree).transform_misused_divs_into_paragraphs()
    assert tree.find(".//body/div/a") is not None


@pytest.mark.parametrize(
    "content",
    [
        '<a href="https://example.org/plots">Plot measurements</a>',
        '<span>Garden plan</span><span><a href="https://example.org/plots">Plot measurements</a></span>',
        "<span><img src='a.jpg'/></span> caption",
        "<span><picture></picture></span> caption",
    ],
    ids=["link-only", "link-in-span", "nested-img", "nested-picture"],
)
def test_readability_div_keeps_link_wrappers(content):
    "Containers without loose text, or with a block below an inline child, retain their role in Readability's scoring."
    tree = html.fromstring(f"<html><body><div>{content}</div></body></html>")
    ReadabilityDocument(tree).transform_misused_divs_into_paragraphs()
    assert tree.find(".//body/div") is not None


def test_readability_div_tails_keep_order():
    "Tails wrapped into paragraphs stay in document order."
    tree = html.fromstring("<html><body><div><p>one</p>two<p>three</p>four</div></body></html>")
    ReadabilityDocument(tree).transform_misused_divs_into_paragraphs()
    assert [p.text for p in tree.find(".//body/div")] == ["one", "two", "three", "four"]


def test_readability_sanitize_drops_all_matches():
    "Dropping an element does not stop the iteration over the remaining ones."
    tree = html.fromstring(
        '<div><h2 class="comment"><span><h3 class="comment">a</h3></span></h2><h3 class="comment">b</h3>'
        "<form>c</form><textarea>d</textarea><form>e</form>text</div>"
    )
    assert ReadabilityDocument(tree).sanitize(tree) == "<div>text</div>"


def test_readability_unlikely_candidates():
    "Unlikely classes are removed case-insensitively, content containers are kept."
    tree = html.fromstring(
        '<html><body><div class="Sidebar">a</div><div class="sidebar">b</div>'
        '<div class="sidebar-content">c</div></body></html>'
    )
    ReadabilityDocument(tree).remove_unlikely_candidates()
    assert [div.text for div in tree.iter("div")] == ["c"]


def test_readability_scoring_edge_cases():
    "Parentless paragraphs are not scored."
    paragraph = html.Element("p")
    paragraph.text = "Some long enough paragraph text. " * 3
    assert not ReadabilityDocument(paragraph).score_paragraphs()


def test_readability_sanitize_keeps_image_block():
    "A textless block holding an image stays."
    tree = html.fromstring('<article><div><img src="a.png"/></div></article>')
    assert "a.png" in ReadabilityDocument(tree).sanitize(tree)


def test_extract_div_keeps_inline_link():
    "Exercise the Readability fallback with default size thresholds and self-created HTML."
    following = (
        " before planting the seeds. They recorded the width of each plot, checked the soil, "
        "and marked every corner with a wooden stake. The measurements will help the volunteers "
        "leave enough space between rows when they return to plant beans next week."
    )
    document = (
        '<html><body><div>The garden team measured <a href="https://example.org/plots">three plots</a>'
        f"{following}</div></body></html>"
    )
    assert extract(document, output_format="markdown", include_links=True) == (
        f"The garden team measured [three plots](https://example.org/plots){following}"
    )
    result = etree.fromstring(extract(document, output_format="xml", include_links=True))
    link = result.find(".//ref")
    assert link is not None
    assert link.getparent().tag == "p"
    assert link.getparent().text == "The garden team measured "
    assert link.tail == following


def test_extraction_options():
    """Test the different parameters available in extract() and bare_extraction()"""
    my_html = '<html><head><meta http-equiv="content-language" content="EN"/></head><body><div="article-body"><p>Text.<!-- comment --><?php echo "This is a PHP processing instruction"; ?></p></div></body></html>'

    with pytest.raises(ValueError):
        extract(my_html, output_format="python")
    assert extract(my_html, config=NEW_CONFIG) is None
    assert extract(my_html, config=ZERO_CONFIG) is not None
    assert extract(my_html, only_with_metadata=False, output_format="xml", config=ZERO_CONFIG) is not None
    assert extract(my_html, only_with_metadata=True, output_format="xml", config=ZERO_CONFIG) is None
    assert extract(my_html, target_language="de", config=ZERO_CONFIG) is None
    assert extract(my_html, target_language="de", fast=True, config=ZERO_CONFIG) is None
    # assert extract(my_html) is None

    # readability
    my_html = "<html><body><p>" + "Text. " * 10 + "</p></body></html>"
    result = etree.tostring(try_readability(html.fromstring(my_html)))
    assert len(result) > 10
    assert b"Text" in result
    my_html = (
        "<html><body><div><p>" + "Text. " * 10 + "</p>"
        "<div><p>A caption that is long enough to count.</p><embed>Test</embed></div></div></body></html>"
    )
    result = etree.tostring(try_readability(html.fromstring(my_html)))
    assert b"Text" in result
    assert b"Test" not in result

    my_html = "<html><head/><body>" + "<p>ABC def ghi jkl.</p>" * 1000 + "<p>Posted on 1st Dec 2019<.</p></body></html>"
    assert bare_extraction(my_html, config=ZERO_CONFIG, with_metadata=True).date is not None
    assert bare_extraction(my_html, config=NEW_CONFIG, with_metadata=True).date is None
    assert bare_extraction(my_html, config=NEW_CONFIG, with_metadata=False).date is None


@pytest.mark.parametrize(
    "case",
    [
        {
            "favor_precision": True,
            "config": ZERO_CONFIG,
            "only_with_metadata": True,
            "url_blacklist": {"https://example.org/blocked"},
            "author_blacklist": {"Jane Doe"},
        },
        # no blacklists here: they would mask a dropped with_metadata
        {"favor_recall": True, "settingsfile": path.join(RESOURCES_DIR, "newsettings.cfg"), "with_metadata": True},
    ],
    ids=["blacklists", "settingsfile"],
)
def test_extractor_parity(monkeypatch, case):
    "extract(), extract_with_metadata() and bare_extraction() must translate the same arguments into the same Extractor."
    built = []

    class SpyExtractor(core.Extractor):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            built.append(self)

    monkeypatch.setattr(core, "Extractor", SpyExtractor)
    # non-default values everywhere, so a dropped argument shows up as a mismatch
    kwargs = {
        "url": "https://example.org/page",
        "fast": True,
        "include_comments": False,
        "output_format": "xml",
        "target_language": "en",
        "include_tables": False,
        "include_images": True,
        "include_formatting": True,
        "include_links": True,
        "deduplicate": LRUCache(maxsize=2),
        "date_extraction_params": {"extensive_search": False},
        **case,
    }
    bare_kwargs = dict(kwargs)
    if "settingsfile" in bare_kwargs:
        bare_kwargs["config"] = use_config(bare_kwargs.pop("settingsfile"))
    my_html = "<html><body><article><p>Some text.</p></article></body></html>"
    extract(my_html, **kwargs)
    bare_extraction(my_html, **bare_kwargs)
    if "only_with_metadata" not in kwargs:
        extract_with_metadata(my_html, **{k: v for k, v in kwargs.items() if k != "with_metadata"})
    assert len(built) == (2 if "only_with_metadata" in kwargs else 3)
    # config objects differ with settingsfile, the values read from them are slots
    for other in built[1:]:
        for slot in core.Extractor.__slots__:
            if slot != "config":
                assert getattr(built[0], slot) == getattr(other, slot), slot


def test_precision_recall():
    """test precision- and recall-oriented settings"""
    # the test cases could be better
    my_document = html.fromstring("<html><body><p>This here is the text.</p></body></html>")
    assert extract(copy(my_document), favor_precision=True, config=ZERO_CONFIG, fast=True) is not None
    assert extract(copy(my_document), favor_recall=True, config=ZERO_CONFIG, fast=True) is not None

    my_document = html.fromstring(
        '<html><body><div class="article-body"><div class="teaser-content"><p>This here is a teaser text.</p></div><div><p>This here is the text.</p></div></body></html>'
    )
    assert "teaser text" in extract(copy(my_document), favor_recall=True, config=ZERO_CONFIG, fast=True)
    assert "teaser text" not in extract(copy(my_document), config=ZERO_CONFIG, fast=True)
    assert "teaser text" not in extract(copy(my_document), favor_precision=True, config=ZERO_CONFIG, fast=True)

    my_document = html.fromstring(
        '<html><body><article><div><p><a href="test.html">1.</a><br/><a href="test2.html">2.</a></p></div></article></body></html>'
    )
    result = extract(copy(my_document), favor_recall=True, config=ZERO_CONFIG, fast=True)
    assert "1" not in result
    result = extract(copy(my_document), favor_precision=True, config=ZERO_CONFIG, fast=True)
    assert "1" not in result

    my_document = html.fromstring(
        '<html><body><div class="article-body"><p>content</p><p class="link">Test</p></div></body></html>'
    )
    result = extract(copy(my_document), favor_precision=False, config=ZERO_CONFIG, fast=True)
    assert "content" in result
    assert "Test" in result
    result = extract(copy(my_document), favor_precision=True, config=ZERO_CONFIG, fast=True)
    assert "content" in result
    assert "Test" not in result

    my_document = html.fromstring("<html><body><article><aside><p>Here is the text.</p></aside></article></body></html>")
    # the cleaning would remove every paragraph and leave no text: undone in every mode
    result = extract(copy(my_document), favor_recall=False, config=ZERO_CONFIG, fast=True)
    assert result == "Here is the text."
    result = extract(copy(my_document), favor_recall=True, config=ZERO_CONFIG, fast=True)
    assert result == "Here is the text."

    my_document = html.fromstring("<html><body><div><h2>Title</h2><small>Text.</small></div></body></html>")
    result = extract(copy(my_document), favor_recall=True, config=ZERO_CONFIG, fast=False)
    assert len(result) > 0

    my_document = html.fromstring("<html><body><div><span>Text.</span></div></body></html>")
    assert extract(copy(my_document), favor_precision=True, fast=True, config=ZERO_CONFIG) == ""
    assert extract(copy(my_document), favor_recall=True, fast=True, config=ZERO_CONFIG) == "Text."


def test_url_blacklist():
    "A document whose canonical URL is blacklisted is rejected."
    doc = '<html><head><link rel="canonical" href="https://example.org/page"/></head><body><article><p>Some real article body text here.</p></article></body></html>'
    assert extract(doc, config=ZERO_CONFIG) is not None
    assert extract(doc, url_blacklist={"https://example.org/page"}, config=ZERO_CONFIG) is None
    # the given URL counts too, not only the canonical one
    assert (
        extract(doc, url="https://example.org/given", url_blacklist={"https://example.org/given"}, config=ZERO_CONFIG) is None
    )


def test_url_with_options():
    "The url argument is not dropped when options are passed."
    doc = '<html><body><article><p>Some real article body text here with a <a href="/x">link</a>.</p></article></body></html>'
    options = core.Extractor(output_format="xml", links=True, with_metadata=True, config=ZERO_CONFIG)
    result = extract(doc, url="https://example.org/page", options=options)
    assert 'url="https://example.org/page"' in result
    assert 'target="https://example.org/x"' in result
    # also for images
    images = core.Extractor(output_format="xml", images=True, config=ZERO_CONFIG)
    result = extract(doc.replace("</p>", '<img src="/a.png"/></p>'), url="https://example.org/page", options=images)
    assert 'src="https://example.org/a.png"' in result
    assert images.url is None
    assert bare_extraction(doc, url="https://example.org/page", options=options).url == "https://example.org/page"
    assert options.url is None
    # the url argument takes precedence over options.url
    options.url = "https://example.org/options"
    assert bare_extraction(doc, options=options).url == "https://example.org/options"
    assert bare_extraction(doc, url="https://example.org/page", options=options).url == "https://example.org/page"
    # the source follows the url unless set by the caller, and is sanitized
    custom = core.Extractor(source="batch-42", config=ZERO_CONFIG)
    derived = core.Extractor(url="https://example.org/old", config=ZERO_CONFIG)
    with patch.object(core, "trafilatura_sequence", wraps=core.trafilatura_sequence) as sequence:
        bare_extraction(doc, url="https://example.org/\udcff", options=custom)
        bare_extraction(doc, url="https://example.org/\udcff", options=options)
        bare_extraction(doc, url="https://example.org/new", options=derived)
    sources = [c.args[1].source for c in sequence.call_args_list]
    assert sources == ["batch-42", "https://example.org/?", "https://example.org/new"]
    assert custom.source == "batch-42"
    # log messages name the given URL
    short = core.Extractor()
    short.min_output_size = 100
    with patch.object(core.LOGGER, "warning") as warning:
        assert extract("<html><body><p>x</p></body></html>", url="https://example.org/short", options=short) is None
    assert warning.call_args.args[1:] == ("https://example.org/short",)


@pytest.mark.parametrize(
    "block",
    [
        "~<blockquote>{}~</blockquote>".format("".join(f"~<p>~Line {k} of the frame text, short.~</p>" for k in range(4))),
        "<div>{}</div>".format("~<br/>".join(f"Line {k} of the frame text, short." for k in range(4))),
    ],
    ids=["quote", "line_breaks"],
)
def test_source_indentation_same_text(block, fast):
    "the indentation of the source does not count as text when the cascade compares lengths"
    outside = "Text outside of the frame that only the recovery can find on this page. " * 6
    page = (
        "<html><body><article><p>This sentence belongs to the short story of the frame.</p>"
        f"{block}<p>So does this other sentence at the end of the frame.</p></article><div><p>{outside}</p></div></body></html>"
    )
    minified, indented = (extract(page.replace("~", pad), fast=fast) for pad in ("", "\n" + " " * 40))
    assert "Line 3" in minified
    assert "Text outside of the frame" in minified
    assert indented.split() == minified.split()


def test_recover_wild_text_default_tags():
    "recover_wild_text with default tags in recall mode must not crash (frozenset .update())"
    options = core.Extractor(recall=True)
    tree = html.fromstring("<body><div>some wild text outside the main frame, long enough to be recovered</div></body>")
    result = recover_wild_text(tree, etree.Element("body"), options)
    assert result is not None


def test_recover_wild_text_list_after_colon():
    "regression #431: a list introduced by a paragraph ending in a colon is recovered in the default mode"
    intro = "The personal information we collect about you may be used to:"
    items = "".join(f"<item><span>{t}</span></item>" for t in ("provide services as requested", "conduct data analysis"))
    other = "<list><item>Home</item><item>Contact</item></list>"
    # a short frame: the rest of the page goes through the wild recovery
    frame = "<article><p>Short frame.</p><p>Second line.</p></article>"
    htmlstring = f"<body>{frame}<div><p>{intro}</p><list>{items}</list><p>Unrelated closing paragraph.</p>{other}</div></body>"

    def recovered(options):
        result = recover_wild_text(html.fromstring(htmlstring), etree.Element("body"), options)
        return "".join(result.itertext())

    text = recovered(core.Extractor())
    assert intro in text
    assert "conduct data analysis" in text
    # a list without such an introduction is still left out
    assert "Contact" not in text
    # precision mode is unchanged
    assert "conduct data analysis" not in recovered(core.Extractor(precision=True))

    # the recovered list counts toward the text, whatever the length of the rest
    closing = "Unrelated closing paragraph. " + "Some more words here. " * 12
    for doc in (htmlstring, htmlstring.replace("Unrelated closing paragraph.", closing)):
        _, text = extract_content(html.fromstring(doc), core.Extractor())
        assert intro in text
        assert "conduct data analysis" in text
        assert "conduct data analysis" in extract(doc, output_format="xml", config=ZERO_CONFIG)


_MED_REF = '<ref target="/x">' + "x" * 250 + "</ref>"
_BIG_REF = '<ref target="/x">' + "x" * 600 + "</ref>"
# 60% link density at ~600 chars: kept by the 0.8 (medium) threshold, removed by the 0.5 (large) threshold
_STRADDLE_REF = '<ref target="/x">' + "x" * 360 + "</ref>"


@pytest.mark.parametrize(
    "html_str,expected",
    [
        # medium table (<1000 chars): 80% link threshold
        (f"<table><cell>{'y' * 50}{_MED_REF}</cell></table>", True),  # 83% links → removed
        (f"<table><cell>{'y' * 200}{_MED_REF}</cell></table>", False),  # 56% links → kept
        # straddle table (500-999 chars): 60% links — kept by 0.8 threshold, removed by 0.5 (guards the 1000-char boundary)
        (f"<table><cell>{'y' * 240}{_STRADDLE_REF}</cell></table>", False),  # 60% links, ~600 chars → kept
        # large table (>=1000 chars): 50% link threshold
        (f"<table><cell>{'y' * 400}{_BIG_REF}</cell></table>", True),  # 60% links → removed
        (f"<table><cell>{'y' * 600}{_BIG_REF}</cell></table>", False),  # 40% links → kept
    ],
)
def test_link_density_tables_threshold(html_str: str, expected: bool) -> None:
    assert trafilatura.htmlprocessing.link_density_test_tables(html.fromstring(html_str)) is expected


def test_link_density_tables_textless_links_kept() -> None:
    "A text-rich table whose only own-depth ref is a textless icon link is not boilerplate (#lineups)."
    # 250 chars of real text + one image-wrapping link with no text -> elemnum 0, must be kept
    icon_table = html.fromstring(
        "<table><cell>" + "data " * 50 + '<ref target="/x"><graphic src="/i.png"/></ref></cell></table>'
    )
    assert trafilatura.htmlprocessing.link_density_test_tables(icon_table) is False


_HEADLINES = "".join(f'<ref target="/n{i}">Latest news headline number {i} about some topic today</ref> ' for i in range(20))
_LISTING = "".join(f'<p><ref target="/d{i}.pdf">Instruktionsbok MC 258 part {i}</ref></p>' for i in range(14))
_CARD = "Align: a widget that aligns its child within itself and optionally sizes itself based on the child's given size"


@pytest.mark.parametrize(
    "items,short,expected",
    [
        # 100 to 150 chars of recommendation links (mixed.de): the length limit stays at 100
        pytest.param(
            "".join(f'<ref target="/p{i}">Recommended product number {i}: a nice gadget</ref> ' for i in range(3)),
            True,
            False,
            id="short-link-list-kept",
        ),
        # a big "latest news" sidebar, above limitlen
        pytest.param(_HEADLINES, False, True, id="584-large-link-farm-pruned"),
        # one long link per catalog card (avg link text >= 100 chars) is content
        pytest.param(
            "".join(f'<ref target="/w{i}">{_CARD}</ref> ' for i in range(8)), False, False, id="584-whole-card-links-kept"
        ),
        # a document listing, one short link per paragraph
        pytest.param(_LISTING, False, False, id="900-paragraph-listing-kept"),
        # the address is in href without include_links
        pytest.param(_LISTING.replace("target", "href"), False, False, id="900-paragraph-listing-href-kept"),
        # next to the HTML target attribute
        pytest.param(
            _LISTING.replace("target", 'target="_blank" href'), False, False, id="900-paragraph-listing-new-window-kept"
        ),
        # headlines, one per paragraph: no links to files
        pytest.param(
            "".join(f'<p><ref target="/n{i}">Latest news headline number {i} about some topic</ref></p>' for i in range(20)),
            False,
            True,
            id="headline-list-pruned",
        ),
        # a farm wrapped in a single paragraph buys no exemption
        pytest.param(f"<p>{_HEADLINES}</p>", False, True, id="900-links-sharing-a-paragraph-pruned"),
        # the exemption is all-or-nothing: one paragraph with two links makes it a farm again
        pytest.param(
            _LISTING + '<p><ref target="/a">Also see this page</ref> <ref target="/b">and this other one</ref></p>',
            False,
            True,
            id="900-listing-with-one-shared-paragraph-pruned",
        ),
    ],
)
def test_link_density_test(items, short, expected):
    "Link-density verdict on a div followed by a content sibling (#584, #900)."
    element = html.fromstring(f"<body><div>{items}</div><p>real article sibling here</p></body>")[0]
    length = len(trim(element.text_content()))
    assert 100 < length < 150 if short else length > 300
    assert trafilatura.htmlprocessing.link_density_test(element) is expected


@pytest.mark.parametrize(
    ("children", "length", "precision", "kept"),
    [(3, 60, False, False), (2, 60, False, True), (3, 150, False, True), (1, 150, True, False), (1, 250, True, True)],
)
def test_delete_by_link_density_short_div(children, length, precision, kept):
    "A short div with some link text goes although it is not dense, depending on its children and length."
    blocks = "<ref>A link text</ref>" + "<p>word</p>" * (children - 1)
    tree = html.fromstring(f"<html><body><div>{'x' * (length - 15)}{blocks}</div></body></html>")
    delete = trafilatura.htmlprocessing.delete_by_link_density
    assert (delete(tree, "div", favor_precision=precision).find(".//div") is not None) is kept


@pytest.mark.parametrize(("tag", "kept"), [("item", True), ("td", True), ("th", True), ("div", False)])
def test_delete_by_link_density_paragraph_parent(tag, kept):
    "A linked paragraph stays if it is the content of a list item or a cell (#788)."
    tree = etree.fromstring(f"<body><{tag}><p><ref>A link text</ref></p></{tag}></body>")
    assert (trafilatura.htmlprocessing.delete_by_link_density(tree, "p").find(".//p") is not None) is kept


def test_delete_by_link_density_second_round():
    "a paragraph that a deletion makes the last one goes in the second round"
    tree = html.fromstring(
        f"<html><body><div><p>{'Plain words. ' * 10}</p>"
        "<p><ref>A link text of thirty-five characters</ref> more</p><p><ref>Short link</ref></p></div></body></html>"
    )
    delete = trafilatura.htmlprocessing.delete_by_link_density
    assert [len(delete(tree, "p").findall(".//p")) for _ in range(2)] == [2, 1]


# Converted-tree shape of a pandoc footnotes section: a <list> of
# sentence-length items, each ending in a short <ref> backlink.
_FOOTNOTE_LIST = (
    "<list>"
    "<item><p>The corpus used here excludes paywalled pages, so the results "
    'say nothing about extraction behind login walls.<ref target="#fnref1">↩</ref></p></item>'
    "<item><p>In one case the footnote contained the only statement of the "
    'sample size, which the headline result depended on.<ref target="#fnref2">↩</ref></p></item>'
    "</list>"
)

# Same shape, but the items are nothing but short links: a navigation menu.
_MENU_LIST = (
    "<list>"
    '<item><ref target="/">Home</ref></item>'
    '<item><ref target="/archive">Archive</ref></item>'
    '<item><ref target="/about">About</ref></item>'
    '<item><ref target="/rss">RSS feed</ref></item>'
    "</list>"
)


def test_link_density_footnote_list_kept():
    "a footnotes list (short backlinks, ~1% link text) is not a link farm"
    element = html.fromstring(_FOOTNOTE_LIST)
    assert element.tag == "list"
    assert trafilatura.htmlprocessing.link_density_test(element) is False


def test_link_density_menu_list_pruned():
    "a list whose items are only short links is still pruned"
    element = html.fromstring(_MENU_LIST)
    assert element.tag == "list"
    assert trafilatura.htmlprocessing.link_density_test(element) is True


_FOOTNOTE_DOC = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>On Measuring Extraction Quality</title></head>
<body><main><article>
<h1>On Measuring Extraction Quality</h1>
<p>Benchmarks of web-text extraction usually report precision and recall against
hand-labelled corpora, and the headline numbers look reassuring. The catch is that
the errors are not distributed evenly across the page: boilerplate is easy to spot,
while short, dense passages at the end of an article are easy to lose.<a href="#fn1" class="footnote-ref" id="fnref1" role="doc-noteref"><sup>1</sup></a></p>
<p>A second effect is less often discussed. When an author qualifies a claim, the
qualification frequently lives in a footnote rather than in the main text, because
the main text has to stay readable. Losing the footnote therefore does not merely
lose information; it changes what the article asserts.<a href="#fn2" class="footnote-ref" id="fnref2" role="doc-noteref"><sup>2</sup></a></p>
<p>We measured the effect on a small corpus of essays and documentation pages.
The full method is described in the appendix, but the summary is simple: check
the end of the document, not just the beginning, before trusting an extraction.</p>
<section id="footnotes" class="footnotes footnotes-end-of-document" role="doc-endnotes">
<hr>
<ol>
<li id="fn1"><p>The corpus used here excludes paywalled pages, so the results say
nothing about extraction behind login walls.<a href="#fnref1" class="footnote-backref" role="doc-backlink">↩︎</a></p></li>
<li id="fn2"><p>In one case the footnote contained the only statement of the
sample size, which the headline result depended on.<a href="#fnref2" class="footnote-backref" role="doc-backlink">↩︎</a></p></li>
</ol>
</section>
</article></main></body></html>"""


def test_extract_keeps_pandoc_footnotes():
    "end-to-end: both endnote texts appear in the extracted output"
    out = extract(_FOOTNOTE_DOC, url="https://example.org/essay") or ""
    assert "Benchmarks of web-text extraction" in out
    assert "excludes paywalled pages" in out
    assert "only statement of the sample size" in out


def test_overall_discard_legacy_tokens():
    "regression on the legacy single-PR discard tokens, each decided by a full-WMB single-token A/B \
    (see xpaths.py audit note): 'yin' STAYS (net-positive despite English '-ying'/'y+Info' \
    collisions -- a prior removal was reverted after a sign-error), 'xg1' was REMOVED (net-negative \
    -- it discarded the real content of a Chinese forum page to nothing)."
    for cls in ("yin", "zlylin", "mol-factbox"):
        assert _xpath_hits(xp.OVERALL_DISCARD_XPATH, f'class="{cls}"'), cls
    assert not _xpath_hits(xp.OVERALL_DISCARD_XPATH, 'class="xg1"')  # removed 2026-07-10
    # 'yin' only where a word starts, not inside e.g. TYPO3's tx-countryinformation
    assert _xpath_hits(xp.OVERALL_DISCARD_XPATH, 'class="box yin-box"')
    for cls in ("tx-countryinformation", "everything"):
        assert not _xpath_hits(xp.OVERALL_DISCARD_XPATH, f'class="{cls}"'), cls
    # players, "now playing" widgets and print bars that the substring used to catch
    for cls in ("video-js vjs-default-skin", "now-playing", "Now_Playing", "NowPlaying", "tupian_dayin"):
        assert _xpath_hits(xp.OVERALL_DISCARD_XPATH, f'class="{cls}"'), cls


def test_overall_discard_matches_both_attributes():
    "regression: discard tokens must match whichever of id/class carries them, regardless of \
    attribute order in the source (re:test(@id|@class,...) alone only tests the source-FIRST one). \
    Exception: 'cookie' is a class token only -- pages about cookies carry it in section ids."
    discarded = partial(_xpath_hits, xp.OVERALL_DISCARD_XPATH)
    assert discarded('class="x" id="author-box"')  # token in @id, class written first
    assert discarded('id="x" class="sidebar"')  # token in @class, id written first
    assert discarded('id="x" class="cookie-banner"')
    assert not discarded('id="using-cookie-based-sessions"')


def test_overall_discard_attribute_rules():
    "regression: hidden and reply markers count on either attribute whatever their order, overflow:hidden \
    is layout, @role is matched after translate(@role, 'N', 'n'), and the boilerplate rule only applies to div, p, section, span etc."
    discarded = partial(_xpath_hits, xp.OVERALL_DISCARD_XPATH)
    for attrs in ('class="reply-box" id="x"', 'id="x" class="reply-box"', 'id="reply-box"'):
        assert discarded(attrs), attrs
    for attrs in ('id="hidden-box" style="color:red"', 'style="color:red" id="hidden-box"'):
        assert discarded(attrs), attrs
    assert discarded('style="visibility: hidden"')
    assert not discarded('id="x" style="overflow:hidden"')
    assert discarded('style="display: none"')
    assert discarded('aria-hidden="true"')
    assert discarded('role="mainNav"')
    assert not discarded('role="mainNav"', tag="article")
    assert discarded('class="sidebar"', tag="section")
    assert not discarded('class="sidebar"', tag="article")
    root = etree.fromstring("<html><body><!-- c --><?pi x?><div class='footer'><p>t</p></div></body></html>")
    assert [e.get("class") for f in xp.OVERALL_DISCARD_XPATH for e in f(root)] == ["footer"]


@pytest.mark.parametrize("tokens", [(), ("ac", "[Ab]c"), ("ac", "ab|cd"), ("ac", "^a?b")])
def test_xpath_alt_rejects(tokens):
    "An empty group would match every element, a token without a plain first character would change the rule."
    assert xp._alt(("a", "b")) == "a|b"
    with pytest.raises(ValueError):
        xp._alt(tokens)


def test_precision_discard_link_token_only():
    "regression: PRECISION_DISCARD_XPATH matches 'link' as a whole class TOKEN, not a bare \
    substring (2026-07-11). class='link' is still dropped (intended, cf. test_precision_recall), \
    but compound classes containing 'link' (permalink/headline-link/featured-link) must NOT be \
    -- the bare substring discarded real content in precision mode. 'bottom'/'header' unchanged."
    discarded = partial(_xpath_hits, xp.PRECISION_DISCARD_XPATH)
    assert discarded('class="link"')  # standalone token still dropped (intended)
    assert discarded('class="nav link"')  # token among others
    assert not discarded('class="article-permalink"')  # compound: no longer dropped
    assert not discarded('class="headline-link"')
    assert not discarded('class="featured-link--wrap"')
    assert discarded('class="article-bottom"')  # 'bottom' still matched at a token boundary
    assert discarded('class="site-header"', "header")  # .//header still discarded


def test_precision_discard_bottom_token_boundary():
    "regression: PRECISION_DISCARD_XPATH must match 'bottom' only where it starts or ends a \
    class token. As a bare substring it also matched CSS spacing utilities -- alsumaria.tv wraps \
    the article column in 'Padding-bottom-lg-30', so precision mode discarded the whole article."
    discarded = partial(_xpath_hits, xp.PRECISION_DISCARD_XPATH)
    # page-bottom chrome: still discarded, whichever end of the token 'bottom' sits at
    assert discarded('class="bottom"')
    assert discarded('class="article-bottom"')
    assert discarded('class="bottom-bar"')
    assert discarded('id="bottom"')
    assert discarded('class="wrapper bottom"')
    # spacing/border utilities on real content: 'bottom' mid-token, must NOT be discarded
    assert not discarded('class="Padding-bottom-lg-30"')
    assert not discarded('class="col-8 Padding-bottom-lg-30 floatL"')
    assert not discarded('class="border-bottom-0"')
    assert not discarded('class="mb-bottom-3"')
    assert not discarded('style="border: 1px solid"')


def test_template_content_dropped():
    "A <template> is inert and never shown, except a declarative shadow root, which is rendered in place."
    article = "<p>" + "This is the actual article body with enough text to be extracted. " * 4 + "</p>"
    options = core.Extractor(config=ZERO_CONFIG)
    page = (
        f"<html><body><div>{article}<template><p>Hidden template row</p></template>tail text"
        '<div><template shadowrootmode="open"><p>Shadow root text</p></template></div></div></body></html>'
    )
    cleaned = tree_cleaning(load_html(page), options).text_content()
    assert "Hidden template row" not in cleaned
    assert "tail text" in cleaned
    assert "Shadow root text" in cleaned
    assert "Hidden template row" not in extract(page, config=ZERO_CONFIG)


def test_wrapper_form_kept():
    "regression: ASP.NET WebForms and similar wrap the entire page in one <form id='aspnetForm'>. \
    tree_cleaning() deletes every form, so on those sites (alsumaria.tv) the whole document was \
    discarded and extraction fell back to unrelated sidebar chrome. A form holding most of the \
    text is a layout wrapper and must survive; genuine widget forms must still be removed."
    article = "<p>" + "This is the actual article body with enough text to be extracted. " * 4 + "</p>"
    options = core.Extractor(config=ZERO_CONFIG)

    # the wrapper form survives cleaning, so the content is still there to be selected --
    # without this the whole document was gone and only the recovery path could save anything
    wrapped = f'<html><body><form method="post" id="aspnetForm"><div>{article}</div></form></body></html>'
    cleaned = tree_cleaning(load_html(wrapped), options)
    assert "the actual article body" in cleaned.text_content()
    assert cleaned.find(".//form") is None  # demoted, not left as a form
    assert "the actual article body" in extract(wrapped, config=ZERO_CONFIG)

    # a search/newsletter widget alongside real content is still removed outright
    with_widget = f'<html><body><div>{article}</div><form><p>Search this site</p><input type="text"/></form></body></html>'
    cleaned = tree_cleaning(load_html(with_widget), options)
    assert "the actual article body" in cleaned.text_content()
    assert "Search this site" not in cleaned.text_content()

    # MANUALLY_CLEANED is mutated in place by users (cf. issue #746 and docs/settings.rst):
    # taking "form" out must keep widget forms instead of raising on the internal removal
    MANUALLY_CLEANED.remove("form")
    try:
        cleaned = tree_cleaning(load_html(with_widget), options)
        assert "Search this site" in cleaned.text_content()
    finally:
        MANUALLY_CLEANED.insert(5, "form")
    assert "form" in MANUALLY_CLEANED


def test_no_duplicate_paragraph_from_lb_tail():
    "A text-bearing div moved into result_body is not revisited (alsumaria.tv), whitespace-only <lb> tails are dropped."
    html = (
        "<html><body><article><div>"
        "First paragraph of the article, long enough to be kept by the extractor.<br/>"
        '        <div class="advert">        </div>        <br/>'
        "Second paragraph of the article, also long enough to be kept here."
        "</div></article></body></html>"
    )
    result = extract(html, config=ZERO_CONFIG)
    assert result.count("Second paragraph of the article") == 1
    assert "First paragraph of the article" in result
    # no blank, space-filled lines from the pruned block's indentation
    assert not any(line and line.isspace() for line in result.split("\n"))


def test_lb_only_subtree_stays_one_paragraph():
    "A body subtree holding only <lb> is emitted as one paragraph, not one <p> per line."
    html_str = (
        '<html><body><div class="entry-content">'
        "<br/>First line of text long enough to be kept by the extractor here."
        "<br/>Second line of text long enough to be kept by the extractor here."
        "</div></body></html>"
    )
    result = extract(html_str, config=ZERO_CONFIG, output_format="xml")
    assert result.count("<p>") == 1
    assert result.count("<lb/>") == 2


def test_extract_deep_caller_supplied_tree():
    "Caller-supplied trees have no depth cap, so the content walk must not recurse."
    tree = html.fromstring("<html><body><p>root text</p></body></html>")
    node = tree.find("body")
    for _ in range(3000):
        node = etree.SubElement(node, "div")
    node.text = "Deep text long enough to be kept by the extractor, appearing at the very bottom."
    result = extract(tree, config=ZERO_CONFIG)
    assert "Deep text long enough" in result


def test_extract_leaves_caller_tree_intact():
    "A caller-supplied tree must come back unchanged, prune_xpath included."
    tree = html.fromstring("<html><body><p>First paragraph.</p><p>Second paragraph.</p></body></html>")
    before = html.tostring(tree)
    result = extract(tree, prune_xpath="//p[1]", config=ZERO_CONFIG)
    assert result is not None
    assert "First paragraph" not in result
    assert html.tostring(tree) == before


@pytest.mark.parametrize(
    "block",
    [
        "<ul><li>Improve the tram network</li><li>Expand the bicycle lanes</li></ul>",
        "<table><tr><td>Budget</td><td>40</td></tr><tr><td>Staff</td><td>12</td></tr></table>",
        "<blockquote><p>We will deliver the plan on time and on budget.</p></blockquote>",
        "<pre>total = sum(values)</pre>",
    ],
)
def test_text_after_block_is_kept(block):
    "regression: text directly after a list, table, quote or code block (its tail) was dropped: \
    _extract() rebuilds those blocks as new elements and left the source tail behind. It is now \
    kept as a paragraph of its own, exactly once."
    html = (
        "<html><body><article><h1>Headline</h1>"
        f"<p>{'The committee reviewed the proposal over several sessions. ' * 4}</p>"
        f"{block}These totals include every department that submitted figures in time."
        f"<p>{'The findings were published together with the underlying data. ' * 4}</p>"
        "</article></body></html>"
    )
    result = extract(html, config=ZERO_CONFIG)
    assert result.count("These totals include every department") == 1


def test_text_after_inline_code_not_duplicated():
    "GH#951: inline code in a div is copied whole, tail included, so the tail must not also be     emitted as a paragraph of its own."
    html = (
        "<html><body><article>"
        f"<p>{'The committee reviewed the proposal over several sessions. ' * 4}</p>"
        "<div>Tool events such as <code>PreToolUse</code> and <code>PostToolUse</code> fire the same hooks.</div>"
        f"<p>{'The findings were published together with the underlying data. ' * 4}</p>"
        "</article></body></html>"
    )
    result = extract(html, config=ZERO_CONFIG)
    assert "PreToolUse and PostToolUse fire the same hooks." in result
    assert result.count("fire the same hooks") == 1


def test_body_xpath_fulltext_class():
    "GH#780: BODY_XPATH's fulltext-class rule (re:test(@class,'fulltext','i'), replacing an \
    obscure translate()-based case-fold hack) must still match every capitalization of a \
    genuine 'fulltext' content class. #780's actual complaint -- the bare substring ALSO \
    matching a wrapper div ('FulltextWrapper') that isn't the content itself -- is NOT fixed \
    here: word-boundary anchoring can't separate that from a legitimate 'FullText' class, since \
    both are equally well-bounded tokens (documented limitation, not a regression)."
    for cls in ("fulltext", "FullText", "fullText", "FULLTEXT", "article-fulltext"):
        assert _xpath_hits(xp.BODY_XPATH, f'class="{cls}"'), cls
    # #780's reported false positive: still matches (documented, not fixed by this change)
    assert _xpath_hits(xp.BODY_XPATH, 'class="FulltextWrapper"')


def test_basic_cleaning_cookie_banner_scope():
    "regression: BASIC_CLEAN_XPATH's cookie/consent tokens are ANCHORED banner/CMP compounds, not \
    bare substrings -- the substrings matched WP Cookie Notice BODY classes (cookies-not-set) and \
    topical content classes, deleting up to 97% of a page from baseline()/html2txt() and zeroing \
    the escalation-gate denominator. Banner containers (incl. CMP vendors) must still be pruned."
    content = "<p>" + "Real article text about a subject. " * 5 + "</p>"
    banners = (
        "<div id='onetrust-consent-sdk'><p>By clicking Accept you agree we can store cookies.</p></div>"
        "<div class='cookie-notice-container'><p>We use cookies to improve our service.</p></div>"
    )
    doc = html.fromstring(
        "<html><body class='single-post cookies-not-set'>"
        f"<div class='cookie-recipe-content'>{content}</div>{banners}</body></html>"
    )
    _, text, _ = trafilatura.baseline(doc)
    # body class + topical content class survive (the old substrings deleted both)
    assert "Real article text" in text
    assert "cookies" not in text  # banner containers pruned (substring lives only in banner prose)
    page_measure = html2txt(doc)
    assert "Real article text" in page_measure
    assert "cookies" not in page_measure


def test_cell_context_follows_real_ancestry():
    "Cell handling must follow real ancestry, not 'a cell exists somewhere' (#767)."
    tree = etree.fromstring("<body><table><row><cell><p>inside</p></cell></row></table><p>outside</p></body>")
    assert xml.xmltotxt(tree, include_formatting=True) == "| inside | \n\noutside\n"
    assert xml.xmltotxt(tree, include_formatting=False) == "| inside | \noutside"


_COLSPAN_CONTENT_BASE = "<tr><td>a</td><td>b</td><td>c</td></tr>"
_COLSPAN_CONTENT_ROW = "<tr><td>a</td><td colspan='2'><p>b</p><p>c</p></td></tr>"


@pytest.mark.parametrize(
    "rows,expected",
    [
        (1, "| a | b | c | \n| a | b c |  |"),
        (2, "| a | b | c | \n| a | b c |  | \n| a | b c |  |"),
    ],
    ids=["one-colspan-row", "two-colspan-rows"],
)
def test_table_colspan_content(rows, expected):
    "A colspan=2 cell with block children is flattened; the placeholder fills to max_cols."
    html_str = (
        f"<html><body><article><table>{_COLSPAN_CONTENT_BASE}{_COLSPAN_CONTENT_ROW * rows}</table></article></body></html>"
    )
    assert extract(html_str, fast=True, output_format="txt", config=ZERO_CONFIG, include_tables=True) == expected


@pytest.mark.parametrize(
    "table,recall,expected",
    [
        # comments/PIs in a <table> have a read-only .tag
        ("<table><!-- c1 --><tr><td>cell text<!-- c2 --></td></tr></table>", False, "<row><cell>cell text</cell></row>"),
        ("<table><tr><!-- ignored --><td>visible</td></tr></table>", False, "<row><cell>visible</cell></row>"),
        (
            "<table><tr><td>cell1</td><td>cell2</td></tr><tr><td>cell3</td><td>cell4</td></tr></table>",
            False,
            "<row><cell>cell1</cell><cell>cell2</cell></row><row><cell>cell3</cell><cell>cell4</cell></row>",
        ),
        (
            "<table><tr><td><p>text</p><p>more text</p></td></tr></table>",
            False,
            "<row><cell><p>text</p><p>more text</p></cell></row>",
        ),
        ("<table><tr><td>text<lb/><p>more text</p></td></tr></table>", False, "<row><cell>text<p>more text</p></cell></row>"),
        # the ref stays in the cell, a <p> wrapper detached it (#794)
        (
            "<table><tr><td><ref target='test'>link</ref></td></tr></table>",
            False,
            '<row><cell><ref target="test">link</ref></cell></row>',
        ),
        (
            "<table><tr><th>Month</th><th>Days</th></tr><tr><td>January</td><td>31</td></tr></table>",
            False,
            '<row><cell role="head">Month</cell><cell role="head">Days</cell></row><row><cell>January</cell><cell>31</cell></row>',
        ),
        (
            "<table><tr><th>Name</th><th colspan='2'>Phone</th></tr><tr><td>J</td><td>p1</td><td>p2</td></tr></table>",
            False,
            '<row><cell role="head">Name</cell><cell role="head">Phone</cell><cell role="head"/></row><row><cell>J</cell><cell>p1</cell><cell>p2</cell></row>',
        ),
        (
            "<table><tr><td><hi>highlighted text</hi></td></tr></table>",
            False,
            "<row><cell><hi>highlighted text</hi></cell></row>",
        ),
        # only the outer table is processed, the extraction walk re-extracts the inner one (T7)
        ("<table><tr><td>\n<table><tr><td>1</td></tr></table>\n</td></tr></table>", False, "<row><cell>\n</cell></row>"),
        (
            "<table><tr><td>\n<table><tr><td>1</td></tr></table>\n</td><td>text1</td></tr><tr><td>text2</td></tr></table>",
            False,
            "<row><cell>\n</cell><cell>text1</cell></row><row><cell>text2</cell><cell/></row>",
        ),
        (
            "<table><tr><td>A</td></tr><tr><td><table><tr><td>inner</td></tr></table></td></tr><tr><td>AFTER</td></tr></table>",
            False,
            "<row><cell>A</cell></row><row><cell>AFTER</cell></row>",
        ),
        # the tail after a nested table is kept, after the cell text or its last child
        (
            "<table><tr><td>before<table><tr><td>i</td></tr></table>after</td></tr></table>",
            False,
            "<row><cell>before after</cell></row>",
        ),
        (
            "<table><tr><td><del>struck</del><table><tr><td>i</td></tr></table>after</td></tr></table>",
            False,
            "<row><cell><del>struck</del> after</cell></row>",
        ),
        # lists in cells are only kept in recall mode
        (
            "<table><tr><td><p>a list</p><list><item>one</item></list></td></tr></table>",
            False,
            "<row><cell><p>a list</p></cell></row>",
        ),
        (
            "<table><tr><td><p>a list</p><list><item>one</item></list></td></tr></table>",
            True,
            "<row><cell><p>a list</p><list><item>one</item></list></cell></row>",
        ),
        # broken tables: orphan cells, a <p> in a <tr>, no <tr> at all, stray nested cells
        (
            "<table><td>cell1</td><tr><td>cell2</td></tr></table>",
            False,
            "<row><cell>cell1</cell></row><row><cell>cell2</cell></row>",
        ),
        (
            "<table><tr><td>a</td></tr><td>b</td><tr><td>c</td></tr></table>",
            False,
            "<row><cell>a</cell><cell>b</cell></row><row><cell>c</cell></row>",
        ),
        ("<table><tr><p>text</p></tr><tr><td>cell</td></tr></table>", False, "<row><cell>cell</cell></row>"),
        ("<table><td>a</td><td>b</td></table>", False, "<row><cell>a</cell><cell>b</cell></row>"),
        ("<table><tr><td><div><td>inner</td></div></td></tr></table>", False, "<row><cell><cell>inner</cell></cell></row>"),
        # colgroup/col are layout hints, a whitespace-only caption is skipped
        (
            "<table><colgroup><col style='width:50%'><col style='width:50%'></colgroup><tr><td>a</td><td>b</td></tr></table>",
            False,
            "<row><cell>a</cell><cell>b</cell></row>",
        ),
        ("<table><col span='2'><tr><td>x</td><td>y</td></tr></table>", False, "<row><cell>x</cell><cell>y</cell></row>"),
        (
            "<table><col><td>orphan</td><tr><td>normal</td></tr></table>",
            False,
            "<row><cell>orphan</cell></row><row><cell>normal</cell></row>",
        ),
        ("<table><caption>  </caption><tr><td>x</td></tr></table>", False, "<row><cell>x</cell></row>"),
    ],
)
def test_handle_table(table, recall, expected):
    "handle_table output structure on small and broken tables."
    assert etree.tostring(_handle_table(table, recall), encoding="unicode") == f"<table>{expected}</table>"


def test_table_processing():
    # complex table that hasn't been cleaned yet
    htmlstring = html.fromstring(
        """<html>
              <body><article>
                <table>
                  <tbody>
                    <tr>
                      <td>
                        <small>text<br></small>
                        <h4>more_text</h4>
                      </td>
                      <td><a href='link'>linktext</a></td>
                    </tr>
                  </tbody>
                </table>
              </article></body>
            </html>"""
    )
    processed = extract(htmlstring, fast=True, output_format="xml", config=ZERO_CONFIG, include_links=True)
    result = processed.replace("\n", "").replace(" ", "")
    assert (
        """<table><row><cell>text<headrend="h4">more_text</head></cell><cell><reftarget="link">linktext</ref></cell></row></table>"""
        in result
    )

    # multi-row table with <a> in every cell must keep all rows and link text
    # (regression: handle_formatting detached the ref mid-iteration, collapsing
    # subsequent rows into wild text, see issue #794)
    multi_row_links = """<html><body><article>
        <p>Enough intro text to satisfy trafilatura's minimum extraction length requirements for this test.</p>
        <table>
            <tr><th>Key</th><th>Value</th></tr>
            <tr><td><a href="/k1">Coord</a>:</td><td><a href="/v1">48 N</a></td></tr>
            <tr><td><a href="/k2">State</a>:</td><td><a href="/v2">BW</a></td></tr>
            <tr><td><a href="/k3">Region</a>:</td><td><a href="/v3">Stuttgart</a></td></tr>
        </table>
    </article></body></html>"""
    md = extract(multi_row_links, output_format="markdown", include_tables=True, include_links=True, config=ZERO_CONFIG)
    for key, href, value in [("Coord", "/k1", "48 N"), ("State", "/k2", "BW"), ("Region", "/k3", "Stuttgart")]:
        assert f"[{key}]({href})" in md
        assert value in md

    # tables with nested elements
    htmlstring = """<html><body><article>
<table>
<tr><td><b>Present Tense</b></td>
<td>I buy</td>
<td>you buy</td>
<td>he/she/it buys</td>
<td>we buy</td>
<td>you buy</td>
<td>they buy</td>
</tr>
    </table></article></body></html>"""
    my_result = extract(htmlstring, fast=True, output_format="xml", include_formatting=True, config=ZERO_CONFIG)
    assert (
        """<row>
        <cell>
          <hi rend="#b">Present Tense</hi>
        </cell>
        <cell>I buy</cell>
        <cell>you buy</cell>
        <cell>he/she/it buys</cell>
        <cell>we buy</cell>
        <cell>you buy</cell>
        <cell>they buy</cell>
      </row>"""
        in my_result
    )
    assert extract(htmlstring, fast=True, output_format="txt", config=ZERO_CONFIG).startswith(
        "| Present Tense | I buy | you buy |"
    )
    # table with links
    table = '<table><tr><td><a href="test.html">' + "ABCD" * 100 + "</a></td></tr></table>"
    result = _extract_doc(table, intro=False, fast=True, output_format="xml", include_tables=True, include_links=True)
    assert "ABCD" not in result
    # malformed source: <th> and inner <table> are siblings, not parent/child;
    # pipeline extracts them as two separate flat tables, not one nested structure
    table = "<table><th>1</th><table><tr><td>2</td></tr></table></table>"
    result = _extract_doc(table, intro=False, fast=True, output_format="xml", include_tables=True)
    assert '<cell role="head">1</cell>' in result
    assert "<cell>2</cell>" in result
    # table nested in figure https://github.com/adbar/trafilatura/issues/301
    table = "<figure><table><th>1</th><tr><td>2</td></tr></table></figure>"
    result = _extract_doc(table, intro=False, fast=True, output_format="xml", include_tables=True)
    assert "1" in result
    assert "2" in result
    # table headers in non-XML formats
    table = "<table><tr><th>head 1</th><th>head 2</th></tr><tr><td>1</td><td>2</td></tr></table>"
    assert "|---|---|" in _table_txt(table)
    # regression: a header row's separator must match the column count even with no body row (was "|---|")
    single_header = "<table><tr><th>a</th><th>b</th><th>c</th></tr></table>"
    assert "|---|---|---|" in _table_txt(single_header)

    # remove new lines in table cells in text format
    table = "<table><tr><td>cell<br>1</td><td>cell<p>2</p></td></tr></table>"
    assert "| cell 1 | cell 2 |" in _table_txt(table)

    # only one header row is allowed in text format
    table = "<table><tr><th>a</th><th>b</th></tr><tr><th>c</th><th>d</th></tr></table>"
    assert _table_txt(table).count("---|") == 2

    # colspan/span handling lives in test_table_colspan_* (parametrized)

    # links: this gets through (for now)
    table = '<table><tr><td><a href="link.html">a</a></td></tr></table>'
    assert _table_txt(table) == "| a |"

    # link: this is filtered out
    assert _table_txt(f'<table><tr><td><a href="link.html">{"abc" * 100}</a></td></tr></table>') == ""
    assert _table_txt(f'<table><tr><td><a href="link.html">{" " * 100}</a></td></tr></table>') == ""

    # image markdown tests live in test_table_image_in_cell (parametrized)


_IMG_URL = "http://aa.bb/c.jpg"
_IMG_TABLE_HEADER = "<tr><td>a</td><td>b</td><td>c</td></tr>"
_IMG_TABLE_TAIL = "<td><p>b</p><p>c</p></td><td>d</td>"


@pytest.mark.parametrize(
    "cell1,expected_cell1",
    [
        (
            f'<td>a<img src="{_IMG_URL}" alt="img"/><span>a</span></td>',
            f"a ![img]({_IMG_URL}) a",
        ),
        (
            f'<td><a href="{_IMG_URL}"><img src="{_IMG_URL}" alt="img"/><span>a</span></a></td>',
            f"![img]({_IMG_URL}) a",
        ),
        (
            f'<td><img src="{_IMG_URL}" alt="img"/><span>a</span></td>',
            f"![img]({_IMG_URL}) a",
        ),
        (
            f'<td><img src="{_IMG_URL}" alt="img1"/><span>a</span><img src="{_IMG_URL}" alt="img2"/></td>',
            f"![img1]({_IMG_URL}) a ![img2]({_IMG_URL})",
        ),
    ],
    ids=["text-img-span", "linked-img-span", "img-span", "two-imgs"],
)
def test_table_image_in_cell(cell1, expected_cell1):
    "Images in table cells render as GFM inline images; link wrapping is preserved."
    html_str = (
        f"<html><body><article><table>{_IMG_TABLE_HEADER}<tr>{cell1}{_IMG_TABLE_TAIL}</tr></table></article></body></html>"
    )
    result = extract(
        html_str, fast=True, output_format="markdown", config=ZERO_CONFIG, include_images=True, include_tables=True
    )
    assert result == f"| a | b | c | \n| {expected_cell1} | b c | d |"


# link + bold paragraph, plus a table cell with a link/bold and an image cell — shared by the combo tests
_COMBO_DOC = (
    "<html><body><article>"
    '<p>Intro with a <a href="http://x.io/p">link</a> and <b>bold</b> word.</p>'
    "<table><tr><td>h1</td><td>h2</td></tr>"
    '<tr><td><a href="http://x.io/c"><b>bold link</b></a></td>'
    '<td><img src="http://x.io/i.jpg" alt="pic"/></td></tr></table>'
    "</article></body></html>"
)
_COMBO_ALL_ON = {"include_links": True, "include_formatting": True, "include_images": True, "include_tables": True}


def test_combined_links_formatting_images_tables():
    "All four flags on: cells keep formatting + images, and a link wrapping formatting keeps its target."
    result = extract(_COMBO_DOC, output_format="markdown", config=ZERO_CONFIG, **_COMBO_ALL_ON)
    assert result == (
        "Intro with a [link](http://x.io/p) and **bold** word.\n\n"
        "| h1 | h2 | \n| [**bold link**](http://x.io/c) | ![pic](http://x.io/i.jpg) |"
    )


@pytest.mark.parametrize(
    "off,expected",
    [
        (
            "include_links",
            "Intro with a link and **bold** word.\n\n| h1 | h2 | \n| **bold link** | ![pic](http://x.io/i.jpg) |",
        ),
        (
            "include_formatting",
            "Intro with a [link](http://x.io/p) and bold word.\n| h1 | h2 | \n| [bold link](http://x.io/c) | ![pic](http://x.io/i.jpg) |",
        ),
        (
            "include_images",
            "Intro with a [link](http://x.io/p) and **bold** word.\n\n| h1 | h2 | \n| [**bold link**](http://x.io/c) |  |",
        ),
        ("include_tables", "Intro with a [link](http://x.io/p) and **bold** word."),
    ],
)
def test_combined_flags_toggle_off(off, expected):
    "Pin current behavior: disabling one flag changes only its feature (combined doc)."
    result = extract(_COMBO_DOC, output_format="markdown", config=ZERO_CONFIG, **{**_COMBO_ALL_ON, off: False})
    assert result == expected


# first-row tail cell + a 3-cell second row that sets the table to 3 columns;
# the first row fills to 3 via a colspan placeholder or a trailing pad depending on the span
_COLSPAN_ROWS = "<td>b</td></tr><tr><td>c</td><td>d</td><td>e</td></tr></table>"


def test_table_colspan_padding():
    "A colspan=2 cell materializes an inline placeholder; the row fills to the table's column count."
    assert "| a |  | b |" in _table_txt(f"<table><tr><td colspan='2'>a</td>{_COLSPAN_ROWS}")


def test_table_footer_after_body():
    "A <tfoot> written before <tbody> is shown below it, so its rows come last."
    result = _table_txt(
        "<table><thead><tr><th>Item</th><th>Qty</th></tr></thead>"
        "<tfoot><tr><td>Total</td><td>19</td></tr></tfoot>"
        "<tbody><tr><td>Cable</td><td>12</td></tr><tr><td>Hub</td><td>7</td></tr></tbody></table>"
    )
    assert (
        result.index("| Item | Qty |")
        < result.index("| Cable | 12 |")
        < result.index("| Hub | 7 |")
        < result.index("| Total | 19 |")
    )


def test_table_head_td_cells():
    "Cells of a <thead> row are header cells even when written as <td>."
    table = "<table><thead><tr>{0}Item{1}{0}Qty{1}</tr></thead><tbody><tr><td>Cable</td><td>12</td></tr></tbody></table>"
    result = _table_txt(table.format("<td>", "</td>"))
    assert "| Item | Qty | \n|---|---|\n| Cable | 12 |" in result
    assert result == _table_txt(table.format("<th>", "</th>"))


@pytest.mark.parametrize("bad_span", ['span="2"', 'span="2.1"', 'span="-1"', 'span="abc"'])
def test_table_bad_span_attr_treated_as_colspan1(bad_span):
    "Non-colspan span attributes are ignored (colspan=1); trailing pad fills to max_cols."
    assert "| a | b |  |" in _table_txt(f"<table><tr><td {bad_span}>a</td>{_COLSPAN_ROWS}")


@pytest.mark.parametrize(
    "first_cell", ['<td colspan="9007199254740991">a</td>', '<th colspan="9007199254740991">a</th>', '<td colspan="2x">a</td>']
)
def test_table_huge_or_bad_colspan_no_crash(first_cell):
    "Huge or non-numeric colspan must not crash or discard the document (#657)."
    assert _table_txt(f"<table><tr>{first_cell}{_COLSPAN_ROWS}") is not None


@pytest.mark.parametrize(
    "colspan,expected",
    [("1", 1), ("3", 3), ("12", 12), ("²", 1), ("1²", 1), ("2x", 1), ("", 1), ("-2", 1)],
)
def test_colspan_zero_trust(colspan, expected):
    "_span must default to 1 for non-decimal values (isdigit() admits superscripts that int() rejects)."
    assert _span(html.fromstring(f'<td colspan="{colspan}">x</td>'), "colspan") == expected


@pytest.mark.parametrize(
    "table,suffix",
    [
        # a rowspan leaves a placeholder in the continuation row
        ("<tr><td rowspan='2'>x</td><td>a</td></tr><tr><td>b</td></tr>", "| x | a | \n|  | b |"),
        # rowspan + colspan registers every spanned column
        ("<tr><td rowspan='2' colspan='2'>big</td><td>c</td></tr><tr><td>x</td></tr>", "|  |  | x |"),
        # padding a short row consumes the rowspan, no stale placeholder below
        (
            "<tr><td>a</td><td rowspan='2'>b</td><td>c</td></tr><tr><td>x</td></tr><tr><td>d</td><td>e</td><td>f</td></tr>",
            "| d | e | f |",
        ),
        # an empty <tr> still consumes one row of a pending rowspan
        ("<tr><td rowspan='3'>a</td><td>b</td></tr><tr></tr><tr><td>c</td></tr>", "| a | b | \n|  | c |"),
        ("<tr><td rowspan='2'>a</td><td>b</td></tr><tr></tr><tr><td>c</td><td>d</td></tr>", "| a | b | \n| c | d |"),
    ],
    ids=["aligned", "colspan-combined", "decrement-on-padding", "through-empty-row", "ends-on-empty-row"],
)
def test_table_rowspan(table, suffix):
    "Rowspan placeholders keep the columns aligned."
    assert _table_md(f"<table>{table}</table>").endswith(suffix)


@pytest.mark.parametrize(
    "html,suffix",
    [
        ("<table><tr><td></td><td>b</td></tr></table>", "|  | b |"),
        ("<table><tr><td>a</td><td></td></tr></table>", "| a |  |"),
        ("<table><tr><td>a</td><td>b</td></tr><tr><td></td><td></td></tr></table>", "| a | b |"),
        (
            "<table><tr><td>a</td><td>c</td></tr><tr><td></td><td></td></tr><tr><td>d</td><td>e</td></tr></table>",
            "| a | c | \n| d | e |",
        ),
        (
            "<table><tr><td>a</td><td>c</td></tr><tr></tr><tr><td>d</td><td>e</td></tr></table>",
            "| a | c | \n| d | e |",
        ),
    ],
    ids=["leading-empty", "trailing-empty", "all-empty-row-dropped", "empty-row-middle", "empty-tr"],
)
def test_table_empty_cells_and_rows(html, suffix):
    "Empty cells are kept blank to keep columns aligned; rows that are entirely empty are dropped."
    assert _table_md(html).endswith(suffix)


# cases from PR #930 (issue #633)
@pytest.mark.parametrize("output_format", ["xml", "xmltei"])
@pytest.mark.parametrize(
    "first_row,expected",
    [
        ("<td></td><td>b</td><td>c</td>", [None, "b", "c"]),
        ("<td>a</td><td></td><td>c</td>", ["a", None, "c"]),
        ("<td>a</td><td>b</td><td></td>", ["a", "b", None]),
        ("<td colspan='2'>a</td><td>c</td>", ["a", None, "c"]),
        ("<td>a</td><td><p></p></td><td>c</td>", ["a", None, "c"]),
    ],
    ids=["leading-empty", "middle-empty", "trailing-empty", "colspan-placeholder", "emptied-cell"],
)
def test_xml_table_preserves_empty_cells(output_format, first_row, expected):
    "XML cleanup keeps blank cells so the following values stay in their columns."
    result = _extract_doc(
        f"<table><tr>{first_row}</tr><tr><td>d</td><td>e</td><td>f</td></tr><tr><td></td><td></td></tr></table>",
        output_format=output_format,
        include_tables=True,
    )
    rows = etree.fromstring(result).xpath(".//*[local-name()='table']/*[local-name()='row']")
    assert [[cell.text for cell in row] for row in rows] == [expected, ["d", "e", "f"]]


def test_table_cell_list_no_row_break():
    "A <ul> in a cell (no recall mode) must not inject a row-breaking newline."
    row = _table_md("<table><tr><td><ul><li>i1</li><li>i2</li></ul></td><td>b</td></tr></table>").split("\n\n")[-1]
    assert "\n" not in row
    assert row.endswith("| b |")


@pytest.mark.parametrize(
    "html,suffix,kwargs",
    [
        ("<table><tr><td><h2>Title</h2></td><td>b</td></tr></table>", "| Title | b |", {}),
        ("<table><tr><td><p>para</p></td><td>b</td></tr></table>", "| para | b |", {}),
        ("<table><tr><td><h2>Title</h2>txt</td><td>b</td></tr></table>", "| Title txt | b |", {}),
        (
            "<table><tr><td><ul><li>i1</li><li>i2</li></ul></td><td>b</td></tr></table>",
            "| i1 i2 | b |",
            {"favor_recall": True},
        ),
    ],
    ids=["heading", "paragraph", "heading-plus-tail", "list-recall"],
)
def test_table_cell_block_elements_flattened(html, suffix, kwargs):
    "Block elements in a cell are flattened to inline: no ## marker, space-separated, no mashing."
    assert _table_md(html, **kwargs).endswith(suffix)


@pytest.mark.parametrize(
    "expected,cell,kwargs",
    [
        ("**bold**", "<p><b>bold</b></p>", {"include_formatting": True}),
        ("![a](/i.jpg)", "<p><img src='/i.jpg' alt='a'></p>", {"include_images": True}),
        ("pre **mid** post", "<p>pre <b>mid</b> post</p>", {"include_formatting": True}),
        ("x ~~gone~~ y", "<p>x <del>gone</del> y</p>", {"include_formatting": True}),
        ("x `c` y", "<p>x <code>c</code> y</p>", {"include_formatting": True}),
    ],
)
def test_table_cell_keeps_nested_formatting(expected, cell, kwargs):
    "regression #829/#396: formatting/images wrapped in a block inside a cell must survive."
    assert expected in _table_md(f"<table><tr><td>{cell}</td><td>x</td></tr></table>", **kwargs)


@pytest.mark.parametrize("fmt", ["xml", "xmltei"])
def test_table_cell_escaping_stays_out_of_xml(fmt):
    "GFM cell escaping is markdown-only: a nested element in a cell keeps its literal pipe."
    doc = (
        "<html><body><article>"
        f"<p>{'A paragraph long enough to clear the minimum extracted size without any trouble. ' * 3}</p>"
        "<table><tr><td><code>x | y<code>z | w</code></code></td></tr></table>"
        "</article></body></html>"
    )
    result = extract(doc, output_format=fmt, include_tables=True, include_formatting=True, fast=True) or ""
    assert "x | y z | w" in result
    assert "\\|" not in result


def test_include_images_does_not_truncate():
    "regression #194/#842: a lead image plus one paragraph must not let _extract break early and drop later content."
    # real config + a >250-char lead so wild-text recovery does not fire and mask the early break
    lead = "This single lead paragraph is deliberately long enough to exceed the minimum extracted size. " * 4
    doc = (
        "<html><body>"
        f"<article><img src='/lead.jpg' alt='lead'><p>{lead}</p></article>"
        "<div id='content'>"
        + "".join(f"<p>Continuation paragraph {i} that must also survive extraction in full here.</p>" for i in range(1, 5))
        + "</div></body></html>"
    )
    result = extract(doc, output_format="txt", include_images=True) or ""
    assert "/lead.jpg" in result
    assert all(f"Continuation paragraph {i}" in result for i in range(1, 5))


def test_short_document_fallback_preserves_image():
    """A text-only fallback must not erase a requested image when it recovers no text."""
    first = (
        "Some reasonably long paragraph of body text that trafilatura will keep because it "
        "is clearly the main content of this document and not navigation furniture."
    )
    second = "A second paragraph that follows the figure and continues the argument at length."
    doc = (
        f"<html><body><article><p>{first}</p>"
        '<img src="https://cdn.test/a.png" alt="a chart"/>'
        f"<p>{second}</p></article></body></html>"
    )
    result = extract(doc, output_format="xml", include_images=True, include_links=True) or ""
    assert '<graphic src="https://cdn.test/a.png" alt="a chart"/>' in result

    # wild-text recovery must not append an image paragraph the main pass already kept
    img = '<img src="https://cdn.test/a.png" alt="a chart"/>'
    doc = doc.replace(img, f"<p>{img}</p>")
    for fast in (True, False):
        result = extract(doc, output_format="xml", include_images=True, fast=fast) or ""
        assert result.count("<graphic") == 1

    # recall-mode recovery moves the outer div into the body before reaching its nested table,
    # so the image in the table cell has to be checked against the live body
    doc = (
        "<html><body><div>Intro text <table><tr><td>"
        '<img src="https://cdn.test/t.png" alt="cell"/>'
        "</td></tr></table></div><p>Short page text.</p></body></html>"
    )
    for fast in (True, False):
        result = extract(doc, output_format="xml", include_images=True, fast=fast, favor_recall=True) or ""
        assert result.count('<graphic src="https://cdn.test/t.png"') == 1

    # an image inside inline code is kept by the main pass, recovery must not append it again
    doc = (
        "<html><body><article><p>First paragraph with enough words here.</p><span>Some words "
        '<b><code><img src="https://cdn.test/c.png" alt="code"/></code></b> more words.</span></article></body></html>'
    )
    result = extract(doc, output_format="xml", include_images=True, include_formatting=True) or ""
    assert result.count('<graphic src="https://cdn.test/c.png"') == 1


def test_longer_fallback_can_replace_requested_image():
    """A real content recovery still wins even when its source cannot preserve an image."""
    recovered = "Recovered canonical article body with meaningful information and complete sentences. " * 12
    payload = json.dumps({"@type": "Article", "articleBody": recovered})
    doc = (
        f'<html><head><script type="application/ld+json">{payload}</script></head><body><article>'
        '<p>A short visible article paragraph below the extraction threshold.</p><img src="chart.png" alt="chart"/>'
        "</article></body></html>"
    )
    result = extract(doc, output_format="xml", include_images=True) or ""
    assert "Recovered canonical article body" in result
    assert "<graphic" not in result


def test_no_duplicate_content():
    "regression #768/#817: content must not be emitted twice (overlapping candidates / wild-text recovery)."
    # real config: ZERO_CONFIG's min_extracted_size=0 hides #817
    dup768 = "<!doctype html><body><main><article><div><br>Line that has to have at least 125 characters for the bug to appear so here is some filler text text text text text text text</div></article></main></body></html>"
    assert (extract(dup768, output_format="txt") or "").count("Line that has to have") == 1
    dup817 = "<html><body><div id='content'><p>Authoritative taxonomy of but let us leave it as it is 1 2 3</p></div><p>some text long enough not to skip and printed twice on this line some text long enough not to skip and printed twice on this line</p></body></html>"
    assert (extract(dup817, output_format="txt") or "").count("Authoritative taxonomy") == 1
    # #879: a small <article>/<main> body (below min_extracted_size) triggers wild-text recovery,
    # which must not re-append the paragraphs the main pass already collected (interleaved dupes)
    dup879 = (
        "<html><body><nav>menu chrome</nav><article><h1>The Example Chronicle</h1>"
        "<p>First synthetic paragraph of adequate length for extraction to engage properly.</p>"
        "<p>Second synthetic paragraph, also long enough to matter for the extractor.</p>"
        "</article><footer>footer chrome</footer></body></html>"
    )
    for doc in (dup879, dup879.replace("article>", "main>")):
        out = extract(doc, output_format="txt") or ""
        assert out.count("First synthetic paragraph") == 1
        assert out.count("Second synthetic paragraph") == 1


def test_short_document_keeps_structure():
    "regression #896: the baseline rescue must not flatten a valid short extraction it cannot improve on."
    doc = (
        "<html><body><article><h1>Notice Title</h1>"
        "<p>This municipal notice concerns the closure of the main road for repairs.</p>"
        "<ul><li>Detour signposted east</li><li>Works end on Friday</li></ul>"
        "</article></body></html>"
    )
    # real config: the doc is below min_extracted_size, so the rescue engages (ZERO_CONFIG hides it)
    result = extract(doc, output_format="markdown", include_formatting=True) or ""
    assert "# Notice Title" in result
    assert "- Detour signposted east" in result


def test_short_document_baseline_rescue_accepted():
    "the other side of the #896 gate: when the rescue does add text, it must still win."
    # distinct sentences: a repeated one trips the body-level duplicate_test instead.
    # The empty <body> keeps the main extractor at zero, so the rescue is what supplies the text.
    body = " ".join(f"Sentence {i} of a body that arrives only as structured data." for i in range(6))
    doc = f'<html><body><script type="application/ld+json">{{"@type": "Article", "articleBody": "{body}"}}</script></body></html>'
    assert "Sentence 3 of a body" in (extract(doc, output_format="txt") or "")


def test_no_duplicate_content_list_item():
    "regression T6: a <p> already folded into a <list> item by the main pass must not be re-added by \
    recover_wild_text — backup_tree is a snapshot taken before the main pass marks consumed tags 'done'."
    options = core.Extractor()
    para = "This is a moderately long description paragraph exceeding the fifty character dedup threshold here."
    htmlstring = f"<html><body><article><dl><dt>Term</dt><dd><p>{para}</p></dd></dl></article></body></html>"
    cleaned = convert_tags(tree_cleaning(html.fromstring(htmlstring), options), options)
    _, text = extract_content(cleaned, options)
    assert text.count(para) == 1


def test_no_duplicate_content_nonadjacent():
    "regression T6 (non-adjacent case): the duplicate is not the element immediately preceding it in \
    result_body once genuine wild text is recovered in between — an adjacent-only dedup check would miss it."
    dup = "X" * 30 + " short duplicate description text for the list item here right now please."
    wild = (
        "Y" * 30 + " this is genuinely separate wild text living outside the article container elsewhere"
        " in the page body content over here, quite far removed from it."
    )
    htmlstring = f"<html><body><p>{wild}</p><article><dl><dt>Term</dt><dd><p>{dup}</p></dd></dl></article></body></html>"
    result = extract(htmlstring, output_format="txt", fast=True) or ""
    assert result.count(dup) == 1
    assert result.count(wild) == 1
    assert "Term" in result


def test_no_duplicate_content_short_elements():
    "regression #634: on short pages, recovery must not re-add elements the main pass already \
    extracted, even when their text is below the substring-dedup length gate."
    body = (
        '<p>this is sample intro</p><h3 class="wp-block-heading">intro 2</h3><p>table below</p>'
        '<figure class="wp-block-table"><table><tbody><tr><td>a</td><td>b</td><td></td></tr>'
        "<tr><td>f</td><td>s</td><td>s</td></tr><tr><td>g</td><td></td><td>b</td></tr></tbody></table></figure>"
        "<p>header table below</p>"
        '<figure class="wp-block-table"><table><thead><tr><th>b</th><th>s</th><th>h</th></tr></thead>'
        "<tbody><tr><td>a</td><td>b</td><td></td></tr><tr><td>f</td><td>s</td><td>s</td></tr>"
        "<tr><td>g</td><td></td><td>b</td></tr></tbody></table></figure>"
        "<p>list below</p><ul><li>this is 1</li><li>this is 2</li><li>this is 3</li></ul>"
        "<p>numbered list below</p><ol><li>this is 1</li><li>this is 2</li><li>this is 3</li></ol>"
    )
    doc = f'<html><body><div class="entry-content">{body}</div></body></html>'
    result = extract(doc, output_format="txt", fast=True) or ""
    assert result.count("this is sample intro") == 1


def test_recover_wild_text_inline_formatting_dedup():
    "regression: the recovery dedup must render accumulated text per element with plain \
    concatenation, exactly like the candidates -- ' '.join across all text nodes invented \
    spaces at inline-tag boundaries (Hyper<b>link</b>ed -> 'Hyper link ed'), so a paragraph \
    folded into a list item escaped the substring check and was emitted twice."
    para = (
        "This paragraph has Hyper<b>link</b>ed formatting inside and needs to be comfortably "
        "longer than the fifty character dedup gate to be caught by the substring check."
    )
    doc = f"<html><body><article><dl><dt>Term one</dt><dd><p>{para}</p></dd></dl></article></body></html>"
    result = extract(doc, output_format="txt", include_formatting=True, fast=True) or ""
    assert result.count("formatting inside") == 1


def test_recover_wild_text_dedup_scan_cap(monkeypatch):
    "regression: DEDUPE_SCAN_CAP gates the O(n) substring scan against `existing` -- a \
    >MIN_DUPLICATE_LENGTH-char substring duplicate is caught while `existing` is under the \
    cap, and kept (scan skipped, exact-match set is the only check left) once past it."
    options = core.Extractor(recall=True)
    container = "The quick brown fox jumps over the lazy dog while the sun was setting slowly over the meadow today."
    substring_dup = "quick brown fox jumps over the lazy dog while the sun was setting slowly"  # substring of container
    assert substring_dup in container
    assert len(substring_dup) > me.MIN_DUPLICATE_LENGTH
    filler = "Zebra quokka platypus wallaby echidna kookaburra numbat bilby quoll dingo marsupial. " * 4

    def run(cap):
        monkeypatch.setattr(me, "DEDUPE_SCAN_CAP", cap)
        htmlstring = f"<html><body><div>{filler}</div><div>{container}</div><div>{substring_dup}</div></body></html>"
        tree = html.fromstring(htmlstring)
        result_body = etree.Element("body")
        me.recover_wild_text(tree, result_body, options)
        return [trim("".join(el.itertext())) for el in result_body]

    # cap comfortably covers filler+container: substring scan runs, duplicate dropped
    assert substring_dup not in run(cap=len(filler) + len(container) + 100)
    # cap smaller than filler alone: scan is skipped once `existing` passes it, duplicate kept
    assert substring_dup in run(cap=len(filler) // 4)


@pytest.mark.parametrize(
    "markup",
    [
        "<root/>",
        "<root><p/></root>",
        "<root><p>abc</p><p>def</p></root>",
        "<root><p>A<hi>B</hi>C<hi>D</hi>E</p>outside</root>",
        "<root><p>α中🙂</p><p>text</p></root>",
        "<root><p>A<p>B<hi>C</hi>D</p>E</p><p>F</p></root>",
        "<root><p>A<!--ignored-->B<?ignored text?>C</p></root>",
        "<root><div><p>long enough paragraph</p></div><article><p>x</p></article></root>",
    ],
)
@pytest.mark.parametrize("minimum", [0, 1, 3, 5, 6, 7, 8, 20, 100])
def test_paragraph_text_threshold(markup, minimum):
    "same result as the former XPath, also on a subtree since the check is document-wide"
    tree = etree.fromstring(markup)
    texts = tree.xpath("//p//text()")
    expected = bool(texts) and len("".join(texts)) >= minimum
    for subtree in (tree, *tree[-1:]):
        assert me._has_enough_paragraph_text(subtree, minimum) == expected


def test_prune_boilerplate_table_after_nested():
    "regression: prune_unwanted_sections must not skip a boilerplate table that follows a deleted \
    table containing a nested one (deleting mid tree.iter() made the iterator lose the following sibling)."
    options = core.Extractor(tables=True)
    link = '<ref target="/x">link text that is reasonably long over here</ref>'
    rows = "".join(f"<row><cell>{link}</cell></row>" for _ in range(6))
    nested = "<row><cell><table><row><cell>x</cell></row></table></cell></row>"
    real = "Real article content paragraph that should always survive the pruning pass intact here now."
    htmlstring = f"<html><body><table>{rows}{nested}</table><table>{rows}</table><p>{real}</p></body></html>"
    pruned = prune_unwanted_sections(html.fromstring(htmlstring), {"table", "p"}, options)
    assert pruned.findall(".//table") == []
    assert pruned.find(".//p") is not None


def test_prune_strips_span_and_ref():
    "spans are always flattened, refs only when links are not kept"
    options = core.Extractor()
    htmlstring = '<html><body><p>One <span>two</span> <ref target="/x">three</ref> four.</p></body></html>'
    pruned = prune_unwanted_sections(html.fromstring(htmlstring), {"p"}, options)
    assert pruned.find(".//span") is None
    assert pruned.find(".//ref") is None
    assert trim(pruned.find(".//p").text_content()) == "One two three four."
    pruned = prune_unwanted_sections(html.fromstring(htmlstring), {"p", "ref"}, options)
    assert pruned.find(".//span") is None
    assert pruned.find(".//ref") is not None


def test_prune_keep_teasers():
    "regression: keep_teasers spares teaser-class blocks (some sites wrap real article text in them); \
    the recovery path uses it in fast mode so content isn't lost after the main extractor already failed."
    options = core.Extractor(tables=True)
    htmlstring = (
        '<html><body><div class="teaser"><p>Real article body text that is long enough '
        "to count as genuine content here now.</p></div></body></html>"
    )
    assert prune_unwanted_sections(html.fromstring(htmlstring), {"p"}, options).find(".//p") is None
    assert prune_unwanted_sections(html.fromstring(htmlstring), {"p"}, options, keep_teasers=True).find(".//p") is not None


def test_text_after_script():
    "Scripts and styles go, the text after them stays."
    page = "<html><body><div><p>First text.</p><script>var a;</script>After a script.<style>b{}</style> After a style.</div></body></html>"
    assert extract(page) == "First text.\nAfter a script. After a style."


def test_recall_escalation():
    "a short balanced extraction covering little of the page is retried in recall mode: \
    wild paragraphs block the baseline rescue while the bulk of the content sits in bare divs."
    ps = "".join(
        f"<p>Wild paragraph number {i} directly under body, with enough words to pass the paragraph checks in place.</p>"
        for i in range(3)
    )
    divs = "".join(
        f"<div>Main content block {i} living in a bare div element with plenty of meaningful words to matter here today.</div>"
        for i in range(30)
    )
    doc = f"<html><body>{ps}{divs}</body></html>"
    result = extract(doc, output_format="txt", fast=True) or ""
    assert result.count("Wild paragraph") == 3
    assert result.count("Main content block") == 30


# shared by the recall-escalation tests: long enough to clear the minimum extraction size
_ESCALATION_INTRO = (
    "<p>"
    + (
        "Introductory paragraph with regular prose content that is moderately long and clearly "
        "meaningful, providing enough text to exceed the minimum extraction size threshold used "
        "by the extractor. " * 2
    )
    + "</p>"
)


@pytest.mark.parametrize("layout", ["divs_outside_frame", "teaser_class"])
def test_recall_escalation_retry_fast(layout):
    "fast mode has no jusText candidate, only the recall retry finds text in bare divs after a short frame or in a teaser block"
    tag = "div" if layout == "divs_outside_frame" else "p"
    story = "".join(
        f"<{tag}>Story block {i} is the text of the article and not a link to another one, with enough words to be kept.</{tag}>"
        for i in range(30)
    )
    if layout == "divs_outside_frame":
        body = f"<article><p>Short frame.</p></article>{_ESCALATION_INTRO}{story}"
    else:
        body = f"<article>{_ESCALATION_INTRO}<div class='teaser-text'>{story}</div></article>"
    result = extract(f"<html><body>{body}</body></html>", fast=True) or ""
    assert "Introductory paragraph" in result
    assert result.count("Story block") == 30


@pytest.mark.parametrize("focus", ["balanced", "recall", "precision"])
@pytest.mark.parametrize("intro_layout", ["bare", "content"])
def test_recall_escalation_justext(focus, intro_layout):
    "the recall escalation also tries justext, which reaches content the rule-based retry \
    cannot: 'sidebar'-classed divs are discarded by both the main extractor/recall retry \
    (OVERALL_DISCARD_XPATH) and readability (unlikelyCandidatesRe), but justext classifies \
    them on paragraph density alone and keeps them."
    messages = [
        f"Message number {i} contains substantial discussion content with "
        "plenty of genuine words and enough length to be recognized as real text by a paragraph "
        "density classifier, not boilerplate at all today, said the author."
        for i in range(8)
    ]
    divs = "".join(f"<div class='sidebar'>{message}</div>" for message in messages)
    intro_html = _ESCALATION_INTRO if intro_layout == "bare" else f"<div id='content'>{_ESCALATION_INTRO}</div>"
    doc = f"<html><body>{intro_html}{divs}</body></html>"
    result = extract(
        doc,
        favor_recall=focus == "recall",
        favor_precision=focus == "precision",
    )
    intro = _ESCALATION_INTRO.removeprefix("<p>").removesuffix("</p>").strip()
    expected = intro if focus == "precision" else "\n".join([intro, *messages])
    assert result == expected


@pytest.mark.parametrize("focus", ["balanced", "recall", "precision"])
def test_recall_escalation_rejected_justext(focus, fast):
    "Reject short menu entries without repeating stages 1-2 in recall mode."
    menus = "".join(f"<div class='sidebar'>Menu entry number {i} of the page.</div>" for i in range(200))
    doc = f"<html><body><div id='content'>{_ESCALATION_INTRO}</div>{menus}</body></html>"
    with (
        patch.object(core, "page_text", wraps=core.page_text) as page_text,
        patch.object(core, "justext_rescue", wraps=core.justext_rescue) as rescue,
        patch.object(core, "_recall_retry", wraps=core._recall_retry) as retry,
    ):
        result = extract(doc, fast=fast, favor_recall=focus == "recall", favor_precision=focus == "precision")
    assert result == _ESCALATION_INTRO.removeprefix("<p>").removesuffix("</p>").strip()
    assert rescue.call_count == int(not fast and focus != "precision")
    assert retry.call_count == int(focus == "balanced")
    if fast and focus == "recall":
        page_text.assert_not_called()


@pytest.mark.parametrize(("jt_words", "winner"), [(1000, "justext"), (40, "retry")])
def test_recall_escalation_justext_over_longer_retry(monkeypatch, jt_words, winner):
    "Above the justext ratio, the justext candidate wins even when the recall retry is longer."

    def candidate(label, words):
        body = etree.Element("body")
        etree.SubElement(body, "p").text = f"{label} " * words
        return body, f"{label} " * words

    monkeypatch.setattr(core, "_recall_retry", lambda *args: candidate("retry", 2000))
    monkeypatch.setattr(core, "justext_rescue", lambda *args: candidate("justext", jt_words))
    messages = "".join(f"<div class='sidebar'>Menu entry number {i} of the page.</div>" for i in range(200))
    result = extract(f"<html><body>{_ESCALATION_INTRO}{messages}</body></html>", output_format="txt") or ""
    assert result.startswith(winner)


def _formatted_comment_doc(comment):
    article = "".join(
        f"<p>Article paragraph number {i} with plenty of text to be extracted properly by the main extractor here.</p>"
        for i in range(6)
    )
    return (
        f'<html><body><article>{article}</article><div id="comments"><div class="comment">{comment}</div></div></body></html>'
    )


@pytest.mark.parametrize("output_format", ["txt", "markdown", "json", "xml"])
def test_comments_keep_inline_formatting_in_paragraph(output_format, fast):
    first = "I really love this post, thanks a lot for sharing it with everybody here."
    second = "Another reader also found this article useful and left a separate comment."
    document = _formatted_comment_doc(
        f"<p>I really  <b>love</b>   this post, <i>thanks</i>  a lot for sharing it with everybody here.</p><p>{second}</p>"
    )
    result = extract(document, output_format=output_format, include_formatting=True, include_comments=True, fast=fast)
    assert result is not None
    if output_format == "xml":
        tree = etree.fromstring(result)
        comments = tree.find("comments")
        assert comments is not None
        assert [elem.tag for elem in comments] == ["p", "p"]
        assert "".join(comments[0].itertext()) == first
        assert [elem.get("rend") for elem in comments[0]] == ["#b", "#i"]
        assert comments[1].text == second
    else:
        if output_format == "json":
            result = json.loads(result)["comments"]
            expected = first
        else:
            expected = "I really **love** this post, *thanks* a lot for sharing it with everybody here."
        assert result.count(expected) == 1
        assert result.count(second) == 1


@pytest.mark.parametrize(
    "comment,expected",
    [
        (
            "<p><b>Really <i>useful</i></b> article for everybody reading it today.</p>",
            "Really useful article for everybody reading it today.",
        ),
        (
            "<p>Hyper<b>link</b>ed words stay connected in this reader comment.</p>",
            "Hyperlinked words stay connected in this reader comment.",
        ),
        (
            "<p>  I really  <b>love</b>   this post, <i>thanks</i>  a lot for sharing it with everybody here.  </p>",
            "I really love this post, thanks a lot for sharing it with everybody here.",
        ),
    ],
)
def test_comments_preserve_nested_inline_text(comment, expected):
    document = extract_with_metadata(_formatted_comment_doc(comment), include_formatting=True, include_comments=True)
    assert document is not None
    assert [elem.tag for elem in document.commentsbody] == ["p"]
    assert "".join(document.commentsbody[0].itertext()) == expected


def test_comments_without_formatting_still_preserve_text():
    comment = "<p>I really <b>love</b> this post, <i>thanks</i> a lot for sharing it with everybody here.</p>"
    result = extract(_formatted_comment_doc(comment), include_formatting=False, include_comments=True)
    assert result is not None
    assert result.count("I really love this post, thanks a lot for sharing it with everybody here.") == 1


_DFP_JSONLD = (
    '<script type="application/ld+json">{"@context":"https://schema.org",'
    '"@type":"DiscussionForumPosting","headline":"Test thread"}</script>'
)


def _thread_doc(jsonld: str, reply_tag: str = "div", intro: str = _ESCALATION_INTRO, wrap: bool = True) -> str:
    "Thread page: article intro plus 8 replies in a comments-classed container."
    replies = "".join(
        f"<{reply_tag} class='comment-body'>Reply number {i} contains substantial discussion "
        "content with plenty of genuine words and enough length to be recognized as real text "
        f"by a paragraph density classifier, not boilerplate at all today, said the commenter.</{reply_tag}>"
        for i in range(8)
    )
    # unwrapped: no article-region marker at all, so body selection stays broad
    article = f"<article>{intro}</article>" if wrap else f"<div>{intro}</div>"
    return f"<html><head>{jsonld}</head><body>{article}<div id='comments' class='comments-area'>{replies}</div></body></html>"


_LONG_OP = "".join(
    f"<p>Opening post paragraph {i} lays out the question in full detail, with context, "
    "history and several worked examples that make the thread starter alone longer than "
    "the escalation length gate, so no rescue pass can be relied upon for the replies.</p>"
    for i in range(16)
)


@pytest.mark.parametrize(
    "page,options,replies",
    [
        ({}, {}, 0),
        ({}, {"fast": True}, 0),
        ({"jsonld": _DFP_JSONLD}, {}, 8),
        ({"wrap": False}, {"include_comments": True}, 0),
        ({"wrap": False}, {"include_comments": True, "fast": True}, 0),
        ({"jsonld": _DFP_JSONLD, "reply_tag": "p"}, {"include_comments": True}, 8),
        ({"jsonld": _DFP_JSONLD}, {"include_comments": True}, 8),
        ({"jsonld": _DFP_JSONLD, "reply_tag": "p", "intro": _LONG_OP}, {"include_comments": True}, 8),
        ({"jsonld": _DFP_JSONLD, "reply_tag": "p"}, {"include_comments": True, "favor_precision": True}, 8),
        ({"jsonld": _DFP_JSONLD, "reply_tag": "p"}, {"include_comments": True, "fast": True}, 8),
    ],
    ids=[
        "blog_excludes_comments",
        "blog_excludes_comments_fast",
        "forum_keeps_posts",
        "blog_comment_leak",
        "blog_comment_leak_fast",
        "dfp_captured_as_comments",
        "dfp_capture_missed",
        "dfp_long_opening_post",
        "dfp_precision",
        "dfp_fast",
    ],
)
def test_thread_page_reply_count(page, options, replies):
    """Thread page with 8 replies in a comments container. Blogs: the containers are stripped
    before justext and the recall retry (AEB), also without an article wrapper. Forums
    (DiscussionForumPosting): they hold the posts (WCXB), each appears once with include_comments.
    `replies` counts the body; blog replies, p or bare div, go to the comments when included."""
    page = {"jsonld": "", **page}
    result = extract(_thread_doc(**page), output_format="xml", **options) or ""
    body, _, comments = result.partition("<comments")
    assert ("Opening post paragraph" if "intro" in page else "Introductory paragraph") in body
    assert body.count("Reply number") == replies
    assert comments.count("Reply number") == (8 - replies if options.get("include_comments", True) else 0)


def test_recall_escalation_captured_comment_list(fast):
    "regression (#881): a captured ol/ul comment list must not come back in the body through the recall escalation."
    intro = "".join(
        f"<p>Article paragraph {i} stays above the rescue floor but under the escalation gate.</p>" for i in range(5)
    )
    replies = "".join(
        f"<li><p>Reply number {i} contains substantial discussion content with plenty of genuine words "
        "and enough length to be recognized as real text, said the commenter.</p></li>"
        for i in range(20)
    )
    doc = f"<html><body><div>{intro}</div><ol class='commentlist'>{replies}</ol></body></html>"
    result = extract(doc, output_format="xml", include_comments=True, fast=fast) or ""
    body, comments = result.split("<comments")
    assert "Article paragraph" in body
    assert body.count("Reply number") == 0
    assert comments.count("Reply number") == 20


def test_escalation_retry_no_comment_capture():
    "regression (review round 3): the stage-4 retry re-ran extract_comments although the \
    caller discards the retry's comments triple -- a container matching COMMENTS_XPATH but \
    not REMOVE_COMMENTS_XPATH had its text captured and deleted inside the retry, so it \
    vanished from both channels. The retry must not capture comments at all."
    intro = "".join(f"<li>Point number {i} of the short visible article summary text here.</li>" for i in range(4))
    cont = "".join(
        f"<p>Continuation paragraph {i} with substantial article prose that only the "
        "recall retry can recover from inside the form wrapper element.</p>"
        for i in range(12)
    )
    replies = "".join(
        f"<p>Reply {i} ZQXJKVREPLY says something reasonably long about the topic at hand "
        "in this discussion thread below the article body.</p>"
        for i in range(8)
    )
    doc = (
        f"<html><body><article><h1>Title of the page</h1><ul>{intro}</ul>"
        f"<form>{cont}<div class='user-comment-area'>{replies}</div></form></article></body></html>"
    )
    result = extract(doc, output_format="txt", include_comments=True, fast=True) or ""
    assert "Continuation paragraph 5" in result
    assert "ZQXJKVREPLY" in result


def test_main_pass_excludes_comments_when_disabled():
    "regression: with include_comments=False, comment containers must be pruned before the MAIN \
    pass, not only in precision mode -- balanced/recall let the div-ladder pull a short article's \
    comment thread into the body (a bare-div thread the comment extractor cannot capture)."
    intro = "<p>Short intro under the escalation and rescue thresholds here.</p>"
    replies = "".join(
        f"<div>Reader comment number {i} that must never appear when comments are excluded, long enough to matter.</div>"
        for i in range(8)
    )
    doc = f"<html><body><article>{intro}</article><div id='comments' class='comments-area'>{replies}</div></body></html>"
    # WordPress comment lists: still ol/ul on the raw tree
    items = replies.replace("<div>", "<li>").replace("</div>", "</li>")
    doc_lists = [
        f"<html><body><article>{intro}</article><{tag} class='{cls}'>{items}</{tag}></body></html>"
        for tag, cls in (("ol", "commentlist"), ("ul", "comment-list"))
    ]
    for page in (doc, *doc_lists):
        for fast in (False, True):
            result = extract(page, output_format="txt", include_comments=False, fast=fast) or ""
            assert "Short intro" in result
            assert result.count("Reader comment number") == 0


def test_main_pass_excludes_details_wrapped_comments():  # 850
    "regression (#850): comment containers wrapped in <details> must also be pruned when \
    include_comments=False -- REMOVE_COMMENTS_XPATH matched only div/list/section, so a \
    <details id='comments'> thread leaked into the body outside precision mode. A <details> \
    without a comment id/class must be kept (no over-pruning)."
    body = "<article>" + "<p>Real article paragraph with enough content to be extracted normally here.</p>" * 3 + "</article>"
    comments = (
        "<details id='comments'><summary>Comments</summary>"
        + "".join(f"<p>Reader comment number {i} that must never leak into the body text.</p>" for i in range(6))
        + "</details>"
    )
    doc = f"<html><body>{body}{comments}</body></html>"
    for fast in (False, True):
        result = extract(doc, output_format="txt", include_comments=False, fast=fast) or ""
        assert "Real article paragraph" in result
        assert result.count("Reader comment number") == 0
    # a non-comment <details> is legitimate content and must survive
    faq = "<details class='faq'><summary>More</summary><p>Kept expandable content paragraph that is genuine.</p></details>"
    doc_faq = f"<html><body>{body}{faq}</body></html>"
    assert "Kept expandable content" in (extract(doc_faq, output_format="txt") or "")
    # "commentary" is content, not reader comments
    for attr in ("id", "class"):
        commentary = f"<section {attr}='commentary'><p>Expert commentary paragraph that is part of the article.</p></section>"
        doc_commentary = f"<html><body>{body}{commentary}</body></html>"
        assert "Expert commentary" in (extract(doc_commentary, output_format="txt", include_comments=False) or "")


def test_comment_container_with_h1_kept():
    "a comment-named container holding the page h1 is the main content, the comment prune keeps it"
    body = "".join(f"<p>Article paragraph {i} with enough real prose to be the main text.</p>" for i in range(4))
    for tag, cls in (("div", "comments-page"), ("section", "post-comments"), ("ul", "comment-list")):
        inner = f"<h1>Page title</h1>{body}"
        inner = f"<li>{inner}</li>" if tag == "ul" else inner
        doc = f"<html><body><{tag} class='{cls}'>{inner}</{tag}></body></html>"
        for fast in (False, True):
            result = extract(doc, output_format="txt", include_comments=False, fast=fast) or ""
            assert "Article paragraph 2" in result


_ARTICLE_PARAGRAPHS = "".join(
    f"<p>Article paragraph {i} carries the actual story with enough words to be kept as main text.</p>" for i in range(6)
)


@pytest.mark.parametrize(
    ("cls", "boilerplate"),
    [
        ("c-article-detail-card js-adchecker-screen is-hidden", "<h2>Ads are disabled</h2><p>Please allow ads.</p>"),
        ("c-article-detail-card js-adchecker-screen", "<h2>Ads are disabled</h2><p>Please allow ads.</p>"),
        ("adblock-notice", "<p>Please allow ads.</p>"),
        (
            "siu-preferred-source",
            (
                '<p>Follow this publication on Google.</p><a href="https://google.com/preferences/source?q=example.org">'
                "Add as preferred source</a>"
            ),
        ),
    ],
    ids=["hidden-adchecker", "adchecker", "adblock", "preferred-source"],
)
def test_adblock_notices_and_preferred_source_discarded(cls, boilerplate, fast):
    first = (
        "The report describes how residents prepared for the opening of a new public park. "
        "Volunteers from three nearby schools spent the spring planting trees along the paths."
    )
    second = (
        "The park will open on Saturday and will include walking paths and a playground. "
        "The town council will ask visitors for feedback before starting work on the next section."
    )
    doc = (
        f'<html><body><article><p class="reading is-hidden-print adblock-analysis preferred-source-analysis">{first}</p>'
        f'<div class="{cls}">{boilerplate}</div><p>{second}</p></article></body></html>'
    )
    assert extract(doc, fast=fast) == f"{first}\n{second}"


def test_div_text_comments_captured(fast):
    "comments written straight into divs (no p/list markup inside the comment) went to the main \
    text: extract_comments found no candidate and left the whole thread in the body. User, date \
    and title lines are left out, as with other comment layouts."
    replies = "".join(
        "<li class='Comments-Comment'><div class='Comments-CommentCore'>"
        f"<div class='Comments-User'><span class='Comments-Username'>reader{i}</span>"
        "<span class='Comments-Date'>2 hours ago</span></div>"
        f"<div>Reader reply {i} with an opinion about the story above, long enough to count as a comment.</div>"
        "</div></li>"
        for i in range(3)
    )
    doc = (
        f"<html><body><article><div class='entry-content'>{_ARTICLE_PARAGRAPHS}</div>"
        "<div id='comments' class='Comments'><div class='Comments-Title'>Comments</div>"
        f"<ul class='Comments-List'>{replies}</ul></div></article></body></html>"
    )
    result = extract(doc, output_format="xml", include_comments=True, fast=fast) or ""
    body, comments = result.split("<comments")
    assert body.count("Article paragraph") == 6
    assert "Reader reply" not in body
    assert comments.count("Reader reply") == 3
    assert "reader0" not in result
    assert "2 hours ago" not in result
    assert ">Comments<" not in comments

    without = extract(doc, output_format="txt", include_comments=False, fast=fast) or ""
    assert "Article paragraph 5" in without
    assert "Reader reply" not in without


def test_infinite_scroll_container_with_h1_kept():
    "regression: the #911 prune deleted the real article when the scroll container holds the h1 (BGR)."
    real = "<p>Real article paragraph with enough content to be extracted normally here.</p>" * 4
    appended = "<p>Appended follow-up story text that belongs to another article entirely.</p>" * 4
    for fast in (False, True):
        doc = (
            "<html><body><div class='site-content infinite-scroll-container'>"
            f"<article><h1>Real title</h1>{real}</article></div></body></html>"
        )
        assert "Real article paragraph" in (extract(doc, output_format="txt", fast=fast) or "")
        # still pruned: an infinite-scroll container without an h1, an mvp container even with one
        for cls, head in (("infinite-scroll", "h2"), ("mvp-post-add-box", "h1")):
            doc = (
                f"<html><body><article><h1>Real title</h1>{real}<div class='{cls}'>"
                f"<{head}>Next story</{head}>{appended}</div></article></body></html>"
            )
            result = extract(doc, output_format="txt", fast=fast) or ""
            assert "Real article paragraph" in result
            assert "Appended follow-up" not in result


@pytest.mark.parametrize("mode", [{}, {"favor_precision": True}, {"fast": True}])
def test_infinite_scroll_container_with_primary_h2_kept(mode):
    "regression (#961): the primary article may use an h2 inside an infinite-scroll shell."
    paragraphs = [
        f"Workshop paragraph {i}: volunteers repaired bicycles and recorded the spare parts needed. "
        "Organizers demonstrated the tools and explained safe maintenance procedures to visitors."
        for i in range(4)
    ]
    body = "".join(f"<p>{text}</p>" for text in paragraphs)
    doc = (
        "<html><body><div class='infinite-scroll'><nav><a href='/'>Home</a></nav>"
        f"<div class='article'><h2>Community workshop</h2><div id='content'>{body}</div></div></div></body></html>"
    )
    result = extract(doc, **mode) or ""
    for text in paragraphs:
        assert text in result
    assert "Home" not in result


def test_infinite_scroll_h2_preview_before_h1_pruned():
    "The no-h1 condition must inspect the whole document, including a later real article."
    tree = html.fromstring(
        "<html><body><div class='infinite-scroll'><h2>Preview</h2></div><article><h1>Real title</h1></article></body></html>"
    )
    assert xp.RAW_TREE_PRUNE_XPATH[0](tree) == tree.xpath("//div")


@pytest.mark.parametrize(
    "unclean,own_len,jt_len,expect_jt",
    [(True, 350, 100, False), (True, 250, 100, True), (False, 150, 149, False), (False, 150, 300, True)],
    ids=["unclean_ratio_keeps_own", "unclean_ratio_justext", "short_keeps_own", "short_justext_adds"],
)
def test_compare_extraction_justext_override(monkeypatch, unclean, own_len, jt_len, expect_jt):
    "Unclean body: justext may be shorter, up to JUSTEXT_OVERRIDE_RATIO (3x, 4x let comments in). \
    Short body: justext must add text (#896)."
    jt_text = "j" * jt_len
    jt_body = etree.Element("body")
    etree.SubElement(jt_body, "p").text = jt_text
    monkeypatch.setattr(external, "justext_rescue", lambda tree, options: (jt_body, jt_text))

    # lengths are relative to the default min_extracted_size (250), empty tree keeps readability out
    empty_tree = html.fromstring("<html><body></body></html>")
    body = html.fromstring("<body><p>text</p><aside>x</aside></body>" if unclean else "<body><p>text</p></body>")
    own = "a" * own_len
    _, text = external.compare_extraction(empty_tree, body, own, core.Extractor())
    assert text == (jt_text if expect_jt else own)


def test_compare_extraction_justext_input_cleaned(monkeypatch):
    "Justext reads a tree_cleaning'd copy, the input tree stays untouched."
    monkeypatch.setattr(external, "try_readability", lambda tree, limit: etree.Element("body"))
    long = "This sentence is long enough to be classified as content by itself. " * 3
    tree = html.fromstring(f"<html><body><p>{long}</p><dialog><p>Dialog {long}</p></dialog></body></html>")
    _, text = external.compare_extraction(tree, etree.Element("body"), "", core.Extractor())
    assert text == long.strip()
    assert tree.find(".//dialog") is not None


def test_page_text_minimum():
    "The page text is only left out if it cannot be longer than the minimum."
    tree = html.fromstring("<html><body><aside>menu</aside><div><p>one</p><p>two</p></div></body></html>")
    text = page_text(tree)
    assert text == "one two"
    assert page_text(tree, len(text) - 1) == text
    assert page_text(tree, 100) == ""
    assert tree.find(".//aside") is not None
    # the root itself is never cleaned away
    assert page_text(html.fromstring("<aside><p>one</p><p>two</p></aside>"), 6) == "one two"


def test_readability_limit():
    "Readability gives up if the text left after the removal of unlikely blocks is within the limit."
    paragraph = "This sentence is long enough, with a comma, to be scored as a paragraph. " * 3
    page = f"<html><body><div><p>{paragraph}</p></div><div class='sidebar'>{paragraph * 5}</div></body></html>"
    size = len(paragraph.strip())
    assert try_readability(html.fromstring(page), limit=size).text_content() == ""
    assert try_readability(html.fromstring(page), limit=size - 1).text_content().strip() == paragraph.strip()


_PROSE = "Some words, " * 74 + "and the end."


@pytest.mark.parametrize(
    "recall,own_tag,own_len,content,wins",
    [
        # the output has 900 characters and has to be more than twice as long, 1.5 times with recall
        (False, "p", 449, _PROSE, True),
        (False, "p", 450, _PROSE, False),
        (True, "p", 599, _PROSE, True),
        (True, "p", 600, _PROSE, False),
        # an extraction without paragraphs is replaced sooner, but not by the same length or by less than half
        (False, "head", 899, _PROSE, True),
        (False, "head", 900, _PROSE, False),
        (False, "head", 1800, _PROSE, True),
        (False, "head", 1801, _PROSE, False),
        # and only by a long enough text
        (False, "head", 300, _PROSE[-450:], False),
        # raw JSON never wins (#632)
        (False, "p", 300, "{" + _PROSE[1:], False),
        (True, "p", 300, "{" + _PROSE[1:], False),
        (False, "head", 800, "{" + _PROSE[1:], False),
        # markup read as text gets longer in the output, libxml2 2.14+ reads <xmp> this way
        (False, "p", 504, f"{_PROSE[:510]}<xmp>{'1 &lt; 2 &amp; 3 ' * 20}</xmp>", etree.LIBXML_VERSION >= (2, 14)),
    ],
)
def test_readability_wins(recall, own_tag, own_len, content, wins):
    "Readability replaces the own extraction right above the length it has to exceed."
    options = core.Extractor(recall=recall)
    options.min_extracted_size = 250
    tree = html.fromstring(f"<html><body><div><p>{content}</p></div><div class='sidebar'>{_PROSE}</div></body></html>")
    own = "a" * own_len
    body = etree.fromstring(f"<body><{own_tag}>{own}</{own_tag}></body>")
    assert (external.compare_extraction(tree, body, own, options)[1] != own) is wins


@pytest.mark.parametrize(
    "body,expected",
    [
        pytest.param("<blockquote><p>One</p><p>Two</p></blockquote><p>After</p>", "> One\n>\n> Two\n\nAfter", id="paragraphs"),
        pytest.param("<blockquote>quoted</blockquote>tail", "> quoted\n\ntail", id="tail-outside"),
        pytest.param(
            "<blockquote><p>Lead</p><ul><li>one</li><li>two</li></ul></blockquote><p>After</p>",
            "> Lead\n>\n> - one\n> - two\n\nAfter",
            id="list",
        ),
        pytest.param(
            "<blockquote><p>Run</p><pre><code>a = 1\nb = 2</code></pre></blockquote><p>After</p>",
            "> Run\n>\n> ```\n> a = 1\n> b = 2\n> ```\n\nAfter",
            id="code-block",
        ),
    ],
)
def test_markdown_blockquote(body, expected):
    "Every line of a quote carries the '>' marker, the text after it does not (#1111)."
    assert _md_inline(body) == f"{_INTRO}\n\n{expected}"


@pytest.mark.parametrize(
    "body,expected",
    [
        pytest.param("<pre>col1   col2\nval1   val2</pre><p>After</p>", "col1   col2\nval1   val2\n\nAfter", id="pre-text"),
        pytest.param(
            "<blockquote><p>Q</p><pre>col1   col2</pre></blockquote><p>After</p>",
            "> Q\n>\n> col1 col2\n\nAfter",
            id="pre-in-quote",
        ),
    ],
)
def test_markdown_preformatted_not_quoted(body, expected):
    "A <pre> that is not code is stored as a quote but gets no '>' marker of its own."
    assert _md_inline(body) == f"{_INTRO}\n\n{expected}"


@pytest.mark.parametrize("fmt", ["xml", "xmltei"])
@pytest.mark.parametrize(
    "body,expected",
    [
        pytest.param(
            "<pre>Roses are red,\n  violets are blue.</pre>",
            '<quote rend="pre">Roses are red,\n  violets are blue.</quote>',
            id="pre-text",
        ),
        pytest.param(
            "<pre>Roses are <b>red</b>,\n  violets are blue.</pre>",
            '<quote rend="pre">Roses are <hi rend="#b">red</hi>,\n  violets are blue.</quote>',
            id="pre-with-child",
        ),
        pytest.param(
            "<ul><li><pre>Roses are red,\n  violets are blue.</pre></li></ul>",
            "<quote>Roses are red, violets are blue.</quote>",
            id="pre-in-item",
        ),
        pytest.param(
            "<blockquote>Roses are red,\n  violets are blue.</blockquote>",
            "<quote>Roses are red, violets are blue.</quote>",
            id="blockquote",
        ),
    ],
)
def test_xml_preformatted_keeps_layout(fmt, body, expected):
    "A <pre> that is not code keeps its line breaks and indentation in the XML and TEI outputs (#1206)."
    assert expected in _extract_doc(body, output_format=fmt, include_formatting=True)


def test_markdown_blockquote_nested():
    assert _md("<doc><quote><p>outer</p><quote><p>inner</p></quote></quote></doc>") == "> outer\n>\n> > inner"


def test_markdown_blockquote_after_spaces():
    "A quote after a run of spaces starts its own line, so it is not read as a code block."
    assert _md("<doc><p>Lead   <quote>q</quote></p></doc>") == "Lead   \n> q"


def test_txt_blockquote_unmarked():
    body = "<blockquote><p>One</p><p>Two</p></blockquote><p>After</p>"
    assert _extract_doc(body, output_format="txt") == f"{_INTRO}\nOne\nTwo\nAfter"


@pytest.mark.parametrize(
    "body,expected",
    [
        pytest.param("<ul><li><p>x <b>bold</b> y</p></li></ul>", "- x **bold** y", id="item-block-child-single-bullet"),
        pytest.param("<p>a <b> x </b> b</p>", "a  **x**  b", id="843-flanking-b"),
        pytest.param("<p>a <i> x </i> b</p>", "a  *x*  b", id="843-flanking-i"),
        pytest.param("<p>a <del> x </del> b</p>", "a  ~~x~~  b", id="843-flanking-del"),
        pytest.param("<p>a <code> x </code> b</p>", "a  `x`  b", id="843-flanking-code"),
        pytest.param("<p>a <b>   </b> b</p>", "a     b", id="843-whitespace-only-inline"),
        pytest.param("<p>see <a href='/x'> bold link </a> ok</p>", "see  [bold link](/x)  ok", id="843-link-flanking"),
        pytest.param("<ol><li>one</li><li>two</li><li>three</li></ol>", "1. one\n2. two\n3. three", id="843-ordered"),
        pytest.param("<ol><li>only</li></ol>", "1. only", id="843-ordered-single"),
        pytest.param("<ul><li>a</li><li>b</li></ul>", "- a\n- b", id="843-unordered"),
        pytest.param("<ul><li>a<ul><li>b</li><li>c</li></ul></li><li>d</li></ul>", "- a\n  - b\n  - c\n- d", id="A5-nested"),
        pytest.param("<ul><li>a<ol><li>b</li></ol></li></ul>", "- a\n  1. b", id="A5-nested-ordered"),
        pytest.param("<ol><li>a<ol><li>b</li></ol></li><li>c</li></ol>", "1. a\n   1. b\n2. c", id="nested-in-ordered"),
        pytest.param("<ol><li>a<ul><li>b</li></ul></li></ol>", "1. a\n   - b", id="bullets-in-ordered"),
        pytest.param('<ol start="3"><li>c</li><li>d</li></ol>', "3. c\n4. d", id="ordered-start"),
        pytest.param('<ol start="0"><li>z</li></ol>', "0. z", id="ordered-start-zero"),
        pytest.param('<ol start="9"><li>a<ul><li>b</li></ul></li></ol>', "9. a\n   - b", id="ordered-start-nested"),
        pytest.param(
            '<ol start="4"><li>a<ol start="7"><li>b</li></ol></li></ol>', "4. a\n   1. b", id="ordered-start-sublist"
        ),
        pytest.param('<list rend="ol" start="x"><item>a</item></list>', "1. a", id="ordered-start-raw-list"),
        pytest.param('<ol start="x"><li>a</li></ol>', "1. a", id="ordered-start-invalid"),
        pytest.param('<ol start="-2"><li>a</li></ol>', "1. a", id="ordered-start-negative"),
        pytest.param('<ul start="3"><li>a</li></ul>', "- a", id="unordered-start-ignored"),
        pytest.param('<list rend="ol" start="5"><item>a</item></list>', "5. a", id="ordered-start-raw-list-valid"),
        pytest.param('<ol reversed start="5"><li>a</li><li>b</li></ol>', "1. a\n2. b", id="ordered-start-reversed"),
        pytest.param('<ol start="999999999"><li>a</li></ol>', "999999999. a", id="ordered-start-max"),
        pytest.param('<ol start="999999999"><li>a</li><li>b</li></ol>', "1. a\n2. b", id="ordered-start-too-large"),
        pytest.param(
            '<ol start="999999999"><div><li>a</li><li>b</li></div></ol>', "1. a\n2. b", id="ordered-start-too-large-wrapped"
        ),
        pytest.param('<ol start="3">Intro<li>a</li><li>b</li></ol>', "2. Intro\n3. a\n4. b", id="ordered-start-loose-text"),
        pytest.param('<ol start="2">Intro<li>a</li></ol>', "1. Intro\n2. a", id="ordered-start-loose-text-two"),
        pytest.param('<ol start="0">Intro<li>a</li></ol>', "0. Intro\n1. a", id="ordered-start-loose-text-zero"),
        pytest.param("<ol>Intro<li>a</li></ol>", "1. Intro\n2. a", id="ordered-loose-text-default"),
        pytest.param(
            "<ol>" + "<li>x</li>" * 9 + "<li>ten<ul><li>b</li></ul></li></ol>",
            "\n".join(f"{i}. x" for i in range(1, 10)) + "\n10. ten\n    - b",
            id="nested-in-two-digit-item",
        ),
        pytest.param("<ul><li><ul><li>b</li></ul></li><li>d</li></ul>", "  - b\n- d", id="A5-sublist-only-item"),
        pytest.param("<ul><li><p>a</p></li><li>b</li></ul>", "- a\n- b", id="A5-item-paragraph"),
        pytest.param("<ul><li><br/>a</li><li>b<br/>c</li></ul>", "- a\n- b\nc", id="A5-item-leading-br"),
        pytest.param(
            '<ul><li><a href="/x"></a></li><li><a href="/y">b</a></li><li>c</li></ul>', "- [b](/y)\n- c", id="A5-empty-item"
        ),
        pytest.param(
            "<ul><li>see <a href='http://x.com'><b>bold link</b></a> here</li></ul>",
            "- see [**bold link**](http://x.com) here",
            id="item-link-bold-only",
        ),
        pytest.param(
            "<ul><li>see <a href='http://x.com'>link <b>bold</b></a> here</li></ul>",
            "- see [link **bold**](http://x.com) here",
            id="item-link-mixed",
        ),
        pytest.param(
            "<p>see <a href='http://x.com'><b>bold</b></a> more</p>", "see [**bold**](http://x.com) more", id="p-link-bold"
        ),
        pytest.param("<p>text <b><i>nested</i></b> end</p>", "text ***nested*** end", id="nested-bold-italic"),
        pytest.param("<p><b>prefix <i>italic</i></b></p>", "**prefix *italic***", id="nested-italic-in-bold"),
        pytest.param("<ul><li>text <b><i>nested</i></b> end</li></ul>", "- text ***nested*** end", id="nested-in-item"),
        pytest.param("<blockquote><b>bold</b> text here</blockquote>", "> **bold** text here", id="blockquote-bare-inline"),
        pytest.param("<del>gone</del>", "~~gone~~", id="del-top-level"),
        pytest.param("<ul><li>text <del>struck</del> more</li></ul>", "- text ~~struck~~ more", id="del-in-item"),
        pytest.param("<blockquote>text <del>struck</del> more</blockquote>", "> text ~~struck~~ more", id="del-in-blockquote"),
        pytest.param("<ul><li>use <code>func()</code> here</li></ul>", "- use `func()` here", id="code-in-item"),
        pytest.param("<p>before <b>bold <del>struck</del></b></p>", "before **bold ~~struck~~**", id="del-in-bold-with-text"),
        pytest.param("<ol><li>Foo <em>bar</em> baz.</li></ol>", "1. Foo *bar* baz.", id="845-item-tail-space"),
        pytest.param("<blockquote><p>A <b>bold</b> word</p></blockquote>", "> A **bold** word", id="blockquote-bold"),
        pytest.param(
            "<blockquote><p>see <a href='http://x.com'>link</a></p></blockquote>",
            "> see [link](http://x.com)",
            id="blockquote-link",
        ),
        pytest.param(
            "<blockquote><p>text</p><img src='x.jpg' alt='img'/></blockquote>",
            "> text\n>\n> ![img](x.jpg)",
            id="blockquote-image",
        ),
        pytest.param("<blockquote><img src='x.jpg' alt='img'/></blockquote>", "> ![img](x.jpg)", id="blockquote-image-only"),
        pytest.param(
            "<ul><li><img src='/i.jpg' alt='a'></li><li>plain</li></ul>", "- ![a](/i.jpg)\n- plain", id="item-image-bullet"
        ),
    ],
)
def test_markdown_inline_rendering(body, expected):
    "Inline markers, links and list markers in markdown (regressions #843, A5, marker composition)."
    assert _md_inline(body, include_links=True, include_images=True) == f"{_INTRO}\n\n{expected}"


@pytest.mark.parametrize(
    "body,expected",
    [
        pytest.param("<ol><li><h3>Step title</h3><p>Step body.</p></li></ol>", "1. Step title\n   Step body.", id="paragraph"),
        pytest.param(
            "<ol><li><h3>2024. Results</h3><p>Step body.</p></li></ol>", "1. 2024\\. Results\n   Step body.", id="escaped"
        ),
        pytest.param("<ol><li><h3>Step title</h3># 1 step</li></ol>", "1. Step title\n   \\# 1 step", id="tail"),
        pytest.param(
            "<ul><li><h4>Head</h4><a href='/x'>\n      Link\n</a></li></ul>", "- Head\n  [Link](/x)", id="indented-link"
        ),
        pytest.param(
            "<ul><li><h4>Head</h4><a href='/x'><b>\n      Link</b></a></li></ul>",
            "- Head\n  [**Link**](/x)",
            id="indented-nested",
        ),
        pytest.param(
            "<ul><li><h4>Head</h4><i> </i>\n      <b>\n   Bold</b> rest</li></ul>",
            "- Head\n  **Bold** rest",
            id="indented-after-empty",
        ),
        pytest.param("<ul><li><h4>Head</h4><i> </i>\n      text</li></ul>", "- Head\n  text", id="indented-tail-of-empty"),
        pytest.param(
            "<ul><li><h4>Head</h4>\n      <img src='/a.jpg' alt='Alt'> after</li></ul>",
            "- Head\n  ![Alt](/a.jpg) after",
            id="indented-image",
        ),
        pytest.param(
            "<ol><li><h3>Step title</h3><p>&nbsp;</p>Step body.</li></ol>",
            "1. Step title\n   Step body.",
            id="empty-paragraph",
        ),
        pytest.param(
            "<ol><li><h3>Step title</h3><p><br>Step body.</p></li></ol>", "1. Step title\n   Step body.", id="leading-break"
        ),
        pytest.param("<ul><li><h4>Head</h4></li><li>Next</li></ul>", "- Head\n- Next", id="heading-only"),
        pytest.param(
            "<ul><li>Intro<h3>Step title</h3><p>Step body.</p></li></ul>",
            "- Intro\n  Step title\n  Step body.",
            id="text-before",
        ),
        pytest.param("<dl><dt>Term</dt><dd><h3>Head</h3><p>Body.</p></dd></dl>", "- Term\n  Head\n  Body.", id="definition"),
        pytest.param(
            "<ol>" + "<li>x</li>" * 9 + "<li><h3>Tenth</h3><p>Body.</p></li></ol>",
            "\n".join(f"{i}. x" for i in range(1, 10)) + "\n10. Tenth\n    Body.",
            id="two-digit-marker",
        ),
        pytest.param("<ol><li><h3>Step title</h3><ul><li>sub</li></ul></li></ol>", "1. Step title\n   - sub", id="sublist"),
        pytest.param("<h3>Outside</h3><p>Body.</p>", "### Outside\n\nBody.", id="outside-list"),
    ],
)
def test_markdown_heading_in_item(body, expected):
    "A heading in a list item is a line of the item, the rest of the item continues below it (#1208)."
    assert _md_inline(body, include_links=True, include_images=True) == f"{_INTRO}\n\n{expected}"


def test_loose_text_tail_not_squished():
    "regression #661: a block's loose-text tail must not mash onto the next sibling block."
    html_string = """<!DOCTYPE html><html lang="en-us"><body><main><section>
        <p>First</p>
        This gets Squished
        <div>
            <h4>There should be a space</h4>
            <p>Another sentence</p>
            This also gets Squished
        </div>
        <div>
            <h4>Where is the space</h4>
            <p>This sentence has to be long enough. If it's long enough the duplication stops, but if it's not long enough then you'll get an extra first. This sentence has to be long enough.</p>
        </div>
    </section></main></body></html>"""
    result = extract(html_string) or ""
    assert "SquishedThere" not in result
    assert "SquishedWhere" not in result


@pytest.mark.parametrize(
    "rend,expected",
    [
        ("h1", "# T"),
        ("h2", "## T"),
        ("h6", "###### T"),
        (None, "## T"),  # absent -> default level 2
        ("", "## T"),
        ("h", "## T"),  # no digit
        ("hx", "## T"),  # non-digit
        ("h²", "## T"),  # superscript: isdigit() True but int() raises -> must not crash
        ("h٤", "## T"),  # non-ASCII decimal digit -> not an accepted level
        ("h0", "## T"),  # out of range
        ("h9", "## T"),  # out of range
    ],
)
def test_heading_level_zero_trust(rend, expected):
    "replace_element_text must never crash on a malformed head rend and defaults to level 2."
    el = etree.Element("head")
    el.text = "T"
    if rend is not None:
        el.set("rend", rend)
    assert xml.replace_element_text(el, True) == expected


def test_table_nested_in_cell_pipeline():
    "End-to-end: nested table is extracted as a separate table by the main walk, not inlined — no duplication."
    outer_text = "This is the outer row with plenty of text to survive readability. " * 2
    inner_text = "Inner nested table cell with sufficient content for extraction. " * 2
    doc = f"<table><tr><td>{outer_text}</td></tr><tr><td><table><tr><td>{inner_text}</td></tr></table></td></tr></table>"
    # intro=True ensures readability selects the full <article> (not just one <tr>)
    result = _extract_doc(doc, intro=True, output_format="xml", include_tables=True)
    assert outer_text.strip()[:20] in result
    assert inner_text.strip()[:20] in result
    # no duplication: inner text appears in exactly one cell
    assert result.count(inner_text.strip()) == 1


def test_table_caption():
    "Table caption is emitted as a header row above the table body."
    result = _table_md("<table><caption>My Caption</caption><tr><td>a</td><td>b</td></tr></table>")
    assert "My Caption" in result
    # caption row appears before the body row
    assert result.index("My Caption") < result.index("| a |")
    # separator must span all columns (2), not just the caption cell (1)
    assert "|---|---|" in result


def test_table_caption_image_kept():
    "An image in a caption is emitted once, its caption text is not repeated."
    words = "Article words go here and they are plentiful. " * 3
    doc = (
        f"<html><body><article><p>Intro {words}</p><table><caption><img src='https://e.com/c.png' alt='Chart'/>"
        f" Caption words</caption><tr><td>Cell one {words}</td><td>Cell two</td></tr></table>"
        f"<p>Outro {words}</p></article></body></html>"
    )
    result = extract(doc, include_images=True, output_format="markdown", fast=True)
    assert result.count("![Chart](https://e.com/c.png)") == 1
    assert result.count("Caption words") == 1


@pytest.mark.parametrize("role", ["presentation", "none"])
def test_aria_layout_table_reclassified(role):
    "Any table with role=presentation/none is reclassified as div (explicit WAI-ARIA layout declaration)."
    opts = core.Extractor()
    opts.tables = True
    # with nested table: outer reclassified, inner kept
    doc = html.fromstring(
        f'<html><body><table role="{role}"><tr><td><table><tr><td>data</td></tr></table></td></tr></table></body></html>'
    )
    tree_cleaning(doc, opts)
    assert doc.find(".//table[@role]") is None
    assert doc.find(".//table") is not None
    # without nested table: also reclassified
    doc = html.fromstring(f'<html><body><table role="{role}"><tr><td>text</td></tr></table></body></html>')
    tree_cleaning(doc, opts)
    assert doc.find(".//table") is None


def test_sanitize_tree_th_dedup():
    "sanitize_tree marks only the first <th>-containing row per parent as role=head; subsequent th-rows are plain cells."
    opts = core.Extractor()
    opts.tables = True
    # two <th> rows: only the first should get role="head"
    doc = html.fromstring(
        "<html><body><table>"
        "<tr><th>A</th><th>B</th></tr>"
        "<tr><th>C</th><th>D</th></tr>"
        "<tr><td>1</td><td>2</td></tr>"
        "</table></body></html>"
    )
    tree, _ = sanitize_tree(doc, opts)
    head_cells = tree.xpath('.//cell[@role="head"]')
    plain_cells = [c for c in tree.xpath(".//cell") if c.get("role") != "head"]
    assert len(head_cells) == 2  # only A and B
    assert all(c.text in ("A", "B") for c in head_cells)
    assert all(c.text in ("C", "D", "1", "2") for c in plain_cells)
    # regression: a table with no <th> at all must not crash and produces no head cells
    doc2 = html.fromstring("<html><body><table><tr><td>x</td></tr></table></body></html>")
    tree2, _ = sanitize_tree(doc2, opts)
    assert tree2.xpath('.//cell[@role="head"]') == []


def test_list_item_attr_whitelist():
    "Nested elements in a list item keep meaningful attrs only (no stray class/width leak)."
    body = '<ul><li>x <img src="p.jpg" class="c" width="9" alt="a"/> <a href="http://x.io" class="q">lnk</a> y</li></ul>'
    out = _extract_doc(body, output_format="xml", include_links=True, include_images=True, favor_recall=True)
    assert '<graphic src="p.jpg" alt="a"/>' in out  # class/width dropped
    assert "class=" not in out
    assert "width=" not in out
    assert '<ref target="http://x.io">' in out  # target kept


def test_xml_output_drops_source_attributes():
    "regression #1158: source attributes on list/item elements are dropped, a malformed one must not crash extract()."
    p = "<p>" + "word " * 50 + "</p>"
    html = f'<html><body><div>{p}<ol class="a type="1"><li>First item of the list.</li></ol>{p}</div></body></html>'
    result = extract(html, output_format="xml", config=ZERO_CONFIG)
    assert result is not None
    assert '<list rend="ol">' in result
    assert "class=" not in result


def test_image_tail_not_duplicated():
    "regression: an image's tail text must not be emitted twice outside a table cell."
    result = _extract_doc("<ul><li>a <img src='i.jpg' alt='A'/> b</li></ul>", include_images=True)
    assert result.endswith("a ![A](i.jpg) b")


@pytest.mark.parametrize(
    "link,expected",
    [
        ("<b>pre</b> <img src='a.png'/> tail", '<graphic src="a.png"/><ref target="/u"><hi rend="#b">pre</hi> tail</ref>'),
        ("<b>x <img src='a.png'/> y</b> z", '<graphic src="a.png"/><ref target="/u"><hi rend="#b">x y</hi> z</ref>'),
        (
            "<img src='a.png'/>mid<img src='b.png'/>end",
            '<graphic src="a.png"/><graphic src="b.png"/><ref target="/u">midend</ref>',
        ),
    ],
)
def test_image_in_link_tail_stays_in_place(link, expected):
    "regression: text after an image nested in or following markup keeps its position."
    body = f"<p>See <a href='/u'>{link}</a> after.</p>"
    result = _extract_doc(body, output_format="xml", include_links=True, include_images=True, include_formatting=True)
    assert expected in result


def test_image_in_link_keeps_order():
    "regression: an image lifted out of a link stays before the text following the link."
    body = (
        "<p>Intro. See <a href='/u'><img src='a.png' alt='A'/> linked words</a> after text. And <a href='/v'>plain</a> ok.</p>"
    )
    result = _extract_doc(body, output_format="xml", include_links=True, include_images=True)
    assert (
        '<p>Intro. See <graphic src="a.png" alt="A"/><ref target="/u"> linked words</ref> after text. And <ref target="/v">plain</ref> ok.</p>'
        in result
    )


@pytest.mark.parametrize(
    "items,expected",
    [
        # malformed list (common error): loose text becomes an item
        ("Description:<item>a</item><item>b</item>", "<item>Description:</item><item>a</item><item>b</item>"),
        ("header<item>text</item>", "<item>header</item><item>text</item>"),
        ("   <item>text</item>", "<item>text</item>"),
        ("<item><p>text</p></item>", "<item><p>text</p></item>"),
        ("<item>text1<p>text2</p></item>", "<item>text1<p>text2</p></item>"),
        ("<item>text<lb/>more text</item>", "<item>text<lb/>more text</item>"),
        # item tails join the item, after its last child
        ("<item>text</item>tail", "<item>text tail</item>"),
        ("<item><p>text</p></item>tail", "<item><p>text</p>tail</item>"),
        ("<item><p>text</p>tail1</item>tail", "<item><p>text</p>tail1 tail</item>"),
        ("<item><p>text</p>\n</item>tail", "<item><p>text</p>tail</item>"),
        ("<item><list><item>text</item></list></item>tail", "<item><list><item>text</item></list>tail</item>"),
        # the first item of a nested list does not come back as an item of the parent
        (
            "<item>a<list><item>b<list><item>c</item></list></item></list></item>",
            "<item>a<list><item>b<list><item>c</item></list></item></list></item>",
        ),
    ],
)
def test_handle_lists(items, expected, options):
    "handle_lists output structure on small and malformed lists."
    assert (
        etree.tostring(handle_lists(etree.fromstring(f"<list>{items}</list>"), options), encoding="unicode")
        == f"<list>{expected}</list>"
    )


def test_list_processing():
    # basic lists
    my_doc = "<html><body><article><p>P 1</p><ul><li>Item 1</li><li>Item 2</li></ul><p>P 2</p></article></body></html>"
    my_result = extract(my_doc, fast=True, output_format="txt", config=ZERO_CONFIG)
    assert my_result == "P 1\n- Item 1\n- Item 2\nP 2"
    # nested list
    htmlstring = """<html><body><article>
<ul>
  <li>Coffee</li>
  <li>Tea
    <ul>
      <li>Black tea</li>
      <li>Green tea</li>
    </ul>
  </li>
  <li>Milk</li>
</ul>
</article></body></html>"""
    my_result = extract(htmlstring, fast=True, output_format="xml", config=ZERO_CONFIG)
    expected = """
    <list rend="ul">
      <item>Coffee</item>
      <item>Tea
        <list rend="ul">
          <item>Black tea</item>
          <item>Green tea</item>
        </list>
      </item>
      <item>Milk</item>
    </list>""".replace("\n", "").replace(" ", "")
    assert expected in my_result.replace("\n", "").replace(" ", "")
    # description list
    htmlstring = """<html><body><article>
 <dl>
  <dt>Coffee</dt>
  <dd>Black hot drink</dd>
  <dt>Milk</dt>
  <dd>White cold drink</dd>
</dl>
</article></body></html>"""
    my_result = extract(htmlstring, fast=True, output_format="xml", config=ZERO_CONFIG)
    assert (
        """
    <list rend="dl">
      <item rend="dt-1">Coffee</item>
      <item rend="dd-1">Black hot drink</item>
      <item rend="dt-2">Milk</item>
      <item rend="dd-2">White cold drink</item>
    </list>"""
        in my_result
    )
    # txt/markdown output: definition follows its term without a list marker (GH #4)
    expected_dl_render = "- Coffee\n  Black hot drink\n- Milk\n  White cold drink"
    my_result = extract(htmlstring, fast=True, output_format="markdown", include_formatting=True, config=ZERO_CONFIG)
    assert expected_dl_render in my_result
    my_result = extract(htmlstring, fast=True, output_format="txt", config=ZERO_CONFIG)
    assert expected_dl_render in my_result
    # html output keeps dl, dt and dd (GH #720)
    my_result = extract(htmlstring, fast=True, output_format="html", config=ZERO_CONFIG)
    assert (
        "<dl>\n      <dt>Coffee</dt>\n      <dd>Black hot drink</dd>\n"
        "      <dt>Milk</dt>\n      <dd>White cold drink</dd>\n    </dl>"
    ) in my_result
    # list items whose only content is a link must be kept (GH #788)
    htmlstring = """<html><body><article>
<p>If your eye is twitching and you do not have other symptoms, here are some common everyday causes worth knowing about.</p>
<ul>
<li><p><a href="https://example.org/stress">Stress</a></p></li>
<li><p>Fatigue</p></li>
<li><p><a href="https://example.org/strain">Eye strain</a></p></li>
</ul>
</article></body></html>"""
    my_result = extract(htmlstring, fast=True, output_format="markdown", include_links=True, config=ZERO_CONFIG)
    assert "[Stress](https://example.org/stress)" in my_result
    assert "Fatigue" in my_result
    assert "[Eye strain](https://example.org/strain)" in my_result


def test_nested_list_first_item_not_duplicated():
    "regression: the first item of a nested list must not come back as an extra item of the parent list."
    three_levels = "<ul><li>a<ul><li>b<ul><li>c</li></ul></li><li>b2</li></ul></li><li>d</li></ul>"
    assert _extract_doc(three_levels) == f"{_INTRO}\n- a\n  - b\n    - c\n  - b2\n- d"
    assert "<item>b</item>" not in _extract_doc(three_levels, output_format="xml")

    with_link = "<ul><li>a<ul><li>see <a href='https://example.org/x'>link</a></li><li>c</li></ul></li><li>d</li></ul>"
    assert _extract_doc(with_link, include_links=True) == f"{_INTRO}\n- a\n  - see [link](https://example.org/x)\n  - c\n- d"


def test_list_item_block_divs_keep_word_boundaries():
    "regression: stripping block <div> elements inside <li> must not glue adjacent words together (#1239)."
    arabic = "<html><body><article><ul><li><div>بغداد</div><div>عاصمة العراق</div></li></ul></article></body></html>"
    assert extract(arabic, config=ZERO_CONFIG) == "- بغداد عاصمة العراق"

    latin = "<html><body><article><ul><li><div>Item one</div><div>Item two</div></li></ul></article></body></html>"
    assert extract(latin, config=ZERO_CONFIG) == "- Item one Item two"

    nested = (
        "<html><body><article><ul><li>Intro<div><span>One</span></div>"
        "Middle<div><span>Two</span></div>End</li></ul></article></body></html>"
    )
    assert extract(nested, config=ZERO_CONFIG) == "- Intro One Middle Two End"

    inline_bold = "<html><body><article><ul><li><div>one</div><b>two</b></li></ul></article></body></html>"
    assert extract(inline_bold, config=ZERO_CONFIG, output_format="markdown") == "- one **two**"

    inline_link = (
        '<html><body><article><ul><li><div>one</div><a href="https://example.org/x">two</a></li></ul></article></body></html>'
    )
    assert (
        extract(inline_link, config=ZERO_CONFIG, output_format="markdown", include_links=True)
        == "- one [two](https://example.org/x)"
    )


def test_code_blocks():
    highlightjs = """<div class="s-prose js-post-body" itemprop="text">
<p>Code:</p>
<pre class="lang-sql s-code-block"><code class="hljs language-sql">code\n
<span class="hljs-keyword">highlighted</span> more <span class="hljs-keyword">code</span>
</code></pre>
</div>"""
    testresult = extract(highlightjs, config=ZERO_CONFIG, output_format="xml")
    assert '<code rend="sql">code\n\nhighlighted more code\n</code>' in testresult
    assert "quote" not in testresult
    github = """<div class="highlight highlight-source-shell notranslate position-relative overflow-auto" dir="auto"><pre>$ pip install PyGithub</pre><div class="zeroclipboard-container position-absolute right-0 top-0">
    <clipboard-copy aria-label="Copy" class="ClipboardButton btn js-clipboard-copy m-2 p-0 tooltipped-no-delay" data-copy-feedback="Copied!" data-tooltip-direction="w" value="$ pip install PyGithub" tabindex="0" role="button" style="display: inherit;">
      <svg aria-hidden="true" height="16" viewBox="0 0 16 16" version="1.1" width="16" data-view-component="true" class="octicon octicon-copy js-clipboard-copy-icon m-2">
    <path d="M0 6.75C0 5.784.784 5 1.75 5h1.5a.75.75 0 0 1 0 1.5h-1.5a.25.25 0 0 0-.25.25v7.5c0 .138.112.25.25.25h7.5a.25.25 0 0 0 .25-.25v-1.5a.75.75 0 0 1 1.5 0v1.5A1.75 1.75 0 0 1 9.25 16h-7.5A1.75 1.75 0 0 1 0 14.25Z"></path><path d="M5 1.75C5 .784 5.784 0 6.75 0h7.5C15.216 0 16 .784 16 1.75v7.5A1.75 1.75 0 0 1 14.25 11h-7.5A1.75 1.75 0 0 1 5 9.25Zm1.75-.25a.25.25 0 0 0-.25.25v7.5c0 .138.112.25.25.25h7.5a.25.25 0 0 0 .25-.25v-7.5a.25.25 0 0 0-.25-.25Z"></path>
</svg>
      <svg aria-hidden="true" height="16" viewBox="0 0 16 16" version="1.1" width="16" data-view-component="true" class="octicon octicon-check js-clipboard-check-icon color-fg-success d-none m-2">
    <path d="M13.78 4.22a.75.75 0 0 1 0 1.06l-7.25 7.25a.75.75 0 0 1-1.06 0L2.22 9.28a.751.751 0 0 1 .018-1.042.751.751 0 0 1 1.042-.018L6 10.94l6.72-6.72a.75.75 0 0 1 1.06 0Z"></path>
</svg>
    </clipboard-copy>
  </div></div>
    """
    testresult = extract(github, config=ZERO_CONFIG, output_format="xml")
    assert "<code>$ pip install PyGithub</code>" in testresult
    assert "quote" not in testresult
    inline_code = "<div><p>paragraph</p><p>here is <code>some</code> code</p></div>"
    testresult = extract(inline_code, config=ZERO_CONFIG, output_format="xml")
    assert "<code>some</code>" in testresult
    assert "quote" not in testresult
    w3schools = """<div class="w3-example"><h3>Example</h3>
<p>Create a class named Person, use the __init__() function to assign values
for name and age:</p>
<div class="w3-code notranslate pythonHigh"><span class="pythoncolor" style="color:black"><span class="pythonnumbercolor" style="color:red">
</span>  <span class="pythonkeywordcolor" style="color:mediumblue">class</span> Person:<br>&nbsp; <span class="pythonkeywordcolor" style="color:mediumblue">def</span> __init__(self, name, age):<br>&nbsp;&nbsp;&nbsp; <span class="pythonnumbercolor" style="color:red">
</span>  self.name = name<br>&nbsp;&nbsp;&nbsp; self.age = age<br><br>p1 = Person(<span class="pythonstringcolor" style="color:brown">"John"</span>, <span class="pythonnumbercolor" style="color:red">
</span>  <span class="pythonnumbercolor" style="color:red">36</span>)<br><span class="pythonnumbercolor" style="color:red">
</span>  <br><span class="pythonkeywordcolor" style="color:mediumblue">print</span>(p1.name)<br><span class="pythonkeywordcolor" style="color:mediumblue">print</span>(p1.age) </span></div>
</div>"""
    testresult = extract(w3schools, config=ZERO_CONFIG, output_format="xml")
    expected = """<code>
  class Person:<lb/>\xa0 def __init__(self, name, age):<lb/>\xa0\xa0\xa0 
  self.name = name<lb/>\xa0\xa0\xa0 self.age = age<lb/><lb/>p1 = Person("John", 
  36)<lb/>
  <lb/>print(p1.name)<lb/>print(p1.age) </code>"""
    assert expected in testresult
    assert "quote" not in testresult
    pip = """<div><p>Code:</p>
<pre lang="python3"><span class="kn">import</span> <span class="nn">openai</span>
<span class="kn">from</span> <span class="nn">openai_function_call</span> <span class="kn">import</span> <span class="n">openai_function</span></pre></div>"""
    expected = """<code rend="python3">import openai
from openai_function_call import openai_function</code>"""
    testresult = extract(pip, config=ZERO_CONFIG, output_format="xml")
    assert expected in testresult
    assert "quote" not in testresult
    medium_js = """<div><p>Code:</p>
    <pre class="lw lx ly lz ma nq nr ns bo nt ba bj"><span id="fe48" class="nu mo ev nr b bf nv nw l nx ny" data-selectable-paragraph=""><span class="hljs-keyword">import</span> openai_function<br><br><span class="hljs-meta">@openai_function</span></span></pre>"""
    expected = """<code>import openai_function<lb/><lb/>@openai_function</code>"""
    testresult = extract(medium_js, config=ZERO_CONFIG, output_format="xml")
    assert expected in testresult
    assert "quote" not in testresult
    medium_ssr = """<div><p>Code:</p>
    <pre class="lw lx ly lz ma nq nr ns bo nt ba bj"><span id="fe48" class="nu mo ev nr b bf nv nw l nx ny">import openai_function<br><br>@openai_function<br>def sum(a:int, b:int):<br>  &quot;&quot;&quot;Sum description adds a + b&quot;&quot;&quot;</span></pre>"""
    expected = '''<code>import openai_function<lb/><lb/>@openai_function<lb/>def sum(a:int, b:int):<lb/>  """Sum description adds a + b"""</code>'''
    testresult = extract(medium_ssr, config=ZERO_CONFIG, output_format="xml")
    assert expected in testresult
    assert "quote" not in testresult
    # Python-Markdown's codehilite extension wraps Pygments output in div.codehilite
    codehilite = """<div><p>Code:</p>
<div class="codehilite"><pre><span class="kn">import</span> <span class="nn">os</span>
<span class="n">base_dir</span> <span class="o">=</span> <span class="n">os</span><span class="o">.</span><span class="n">getcwd</span><span class="p">()</span></pre></div></div>"""
    expected = """<code>import os
base_dir = os.getcwd()</code>"""
    testresult = extract(codehilite, config=ZERO_CONFIG, output_format="xml")
    assert expected in testresult
    assert "quote" not in testresult
    assert "base_dir = os.getcwd()" in extract(codehilite, config=ZERO_CONFIG, output_format="markdown")
    code_el = """<div><p>Code:</p>
    <pre><code><span>my code</span></code></pre>"""
    expected = """<code>my code</code>"""
    testresult = extract(code_el, config=ZERO_CONFIG, output_format="xml")
    assert expected in testresult
    assert "quote" not in testresult
    # blockquote with surrounding text/tail must not be misdetected as a highlightjs code block
    bq_text = "<html><body><article><blockquote>see <code>x</code> above</blockquote></article></body></html>"
    assert "<quote>" in extract(bq_text, output_format="xml", config=ZERO_CONFIG)
    bq_tail = "<html><body><article><blockquote><code>x</code> tail</blockquote></article></body></html>"
    assert "<quote>" in extract(bq_tail, output_format="xml", config=ZERO_CONFIG)
    # explicit language hints are kept and become the markdown fence info string
    labeled = """<div><p>Code:</p>
<pre><code class="language-python">import os
print(os.getcwd())</code></pre></div>"""
    testresult = extract(labeled, config=ZERO_CONFIG, output_format="markdown")
    assert "```python\nimport os\nprint(os.getcwd())\n```" in testresult
    testresult = extract(labeled, config=ZERO_CONFIG, output_format="xml")
    assert '<code rend="python">import os\nprint(os.getcwd())</code>' in testresult
    testresult = extract(labeled, config=ZERO_CONFIG, output_format="xmltei")
    assert '<code rend="python">import os\nprint(os.getcwd())</code>' in testresult
    # the hint can also sit on the pre element
    labeled_pre = """<div><p>Code:</p>
<pre class="language-python"><code>import os
print(os.getcwd())</code></pre></div>"""
    testresult = extract(labeled_pre, config=ZERO_CONFIG, output_format="markdown")
    assert "```python\nimport os\nprint(os.getcwd())\n```" in testresult
    # a payload with backtick runs keeps the widened fence and gains the info string
    nested = '<div><p>Code:</p>\n<pre><code class="language-python">a = 1\n```\nb = 2\n</code></pre></div>'
    testresult = extract(nested, config=ZERO_CONFIG, output_format="markdown")
    assert "````python\na = 1\n```\nb = 2\n````" in testresult
    # no hint: bare fence, no language is invented
    unlabeled = """<div><p>Code:</p>
<pre><code>import os
print(os.getcwd())</code></pre></div>"""
    testresult = extract(unlabeled, config=ZERO_CONFIG, output_format="markdown")
    assert "```\nimport os\nprint(os.getcwd())\n```" in testresult
    testresult = extract(unlabeled, config=ZERO_CONFIG, output_format="xml")
    assert "<code>import os\nprint(os.getcwd())</code>" in testresult
    # a language-* class comes first, lang usually names a natural language
    hinted = """<div><p>Code:</p>
<pre lang="en"><code class="language-python">import os
print(os.getcwd())</code></pre></div>"""
    testresult = extract(hinted, config=ZERO_CONFIG, output_format="markdown")
    assert "```python\nimport os\nprint(os.getcwd())\n```" in testresult
    # lang on a blockquote is a natural language: an embedded tweet stays a quote
    tweet = """<div><p>Before the tweet.</p>
<blockquote class="twitter-tweet" lang="en">Hello world, this is a tweet.<br>&mdash; Someone (@someone)</blockquote>
<p>After the tweet.</p></div>"""
    testresult = extract(tweet, config=ZERO_CONFIG, output_format="xml")
    assert "<quote>" in testresult
    assert "<code" not in testresult
    assert "`" not in extract(tweet, config=ZERO_CONFIG, output_format="markdown")
    # both sources are checked with one pattern before a value reaches the fence line
    for markup in (
        '<pre lang="py\nthon"><code>',
        '<pre class="language-*"><code class="language-*">',
        '<pre><code rend="a\nb">',
    ):
        unusable = f"<div><p>Code:</p>\n{markup}import os\nprint(os.getcwd())</code></pre></div>"
        testresult = extract(unusable, config=ZERO_CONFIG, output_format="markdown")
        assert "```\nimport os\nprint(os.getcwd())\n```" in testresult
        testresult = extract(unusable, config=ZERO_CONFIG, output_format="xml")
        assert "<code>import os\nprint(os.getcwd())</code>" in testresult
    # lang stays the fallback when the class names no usable language
    fallback = """<div><p>Code:</p>
<pre lang="python"><code class="language-*">import os
print(os.getcwd())</code></pre></div>"""
    testresult = extract(fallback, config=ZERO_CONFIG, output_format="markdown")
    assert "```python\nimport os\nprint(os.getcwd())\n```" in testresult
    # every code element of the block carries the hint: a doubly nested block gets a labeled fence
    doubly_nested = """<div><p>Code:</p>
<pre><code class="language-python"><code class="font-mono">import os
print(os.getcwd())</code></code></pre></div>"""
    testresult = extract(doubly_nested, config=ZERO_CONFIG, output_format="markdown")
    assert "```python\nimport os\nprint(os.getcwd())\n```" in testresult
    testresult = extract(doubly_nested, config=ZERO_CONFIG, output_format="xml")
    assert '<code rend="python">import os\nprint(os.getcwd())</code>' in testresult


@pytest.mark.parametrize(
    "table, expected",
    [
        # Pygments linenos="table" (Sphinx, MkDocs, Hugo)
        (
            (
                '<table class="highlighttable"><tr><td class="linenos"><div class="linenodiv"><pre>'
                '<span class="normal">1</span>\n<span class="normal">2</span></pre></div></td>'
                '<td class="code"><div class="highlight"><pre><span></span><span class="k">def</span> f():\n'
                '    <span class="k">return</span> 1\n</pre></div></td></tr></table>'
            ),
            "```\ndef f():\n    return 1\n```",
        ),
        # Crayon / Urvanov Syntax Highlighter (WordPress), one div per line
        (
            (
                '<table class="crayon-table"><tr><td class="crayon-nums"><div class="crayon-num">1</div>'
                '<div class="crayon-num">2</div></td><td class="urvanov-syntax-highlighter-code"><div class="crayon-pre">'
                '<div class="crayon-line">if x:</div><div class="crayon-line">    y = 1</div></div></td></tr></table>'
            ),
            "```\nif x:\n    y = 1\n```",
        ),
        # a single line
        (
            (
                '<table class="crayon-table"><tr><td class="crayon-nums"><div class="crayon-num">1</div></td>'
                '<td><div class="crayon-pre"><div class="crayon-line">apt install -y apgdiff</div></div></td></tr></table>'
            ),
            "`apt install -y apgdiff`",
        ),
        # data tables stay tables
        ("<table><tr><td>1</td><td><p>Step one</p><p>Step two</p></td></tr></table>", "| 1 |"),
        ("<table><tr><td>1</td><td>Alice</td></tr><tr><td>2</td><td>Bob</td></tr></table>", "| 2 | Bob |"),
        # superscript digits are not line numbers and must not break the extraction
        ("<table><tr><td>²</td><td><p>Note</p></td></tr></table>", "| ² | Note |"),
    ],
)
def test_line_numbered_code_tables(table, expected):
    "Code laid out as a table of line numbers and code lines becomes a code block."
    intro = "<p>" + "Some explanatory text about the example below. " * 4 + "</p>"
    html = f"<html><body><article>{intro}{table}{intro}</article></body></html>"
    assert expected in extract(html, config=ZERO_CONFIG, output_format="markdown")


def test_markdown_escaping():
    "Markdown-mode output escapes metacharacters that would corrupt GFM structure."
    # pipe in table cell text must be escaped so it doesn't split the column
    assert "a\\|b" in _md(b"<body><table><row><cell>a|b</cell><cell>c</cell></row></table></body>")

    # pipe inside formatted text (hi) inside a cell must also be escaped
    assert "x\\|y" in _md(b'<body><table><row><cell><hi rend="#b">x|y</hi></cell></row></table></body>')

    # URL with a space must be wrapped in angle brackets
    assert "[link](<http://a b/c>)" in _md(b'<body><p><ref target="http://a b/c">link</ref></p></body>')

    # square brackets in link text must be escaped
    assert "[a\\[b\\]c](http://x)" in _md(b'<body><p><ref target="http://x">a[b]c</ref></p></body>')

    # square brackets in image alt must be escaped
    assert "![a\\[b\\]c](img.png)" in _md(b'<body><graphic src="img.png" alt="a[b]c"/></body>')

    # a ref with no/empty target renders as bare [text]; a graphic with no src keeps empty parens
    assert _md(b"<body><p><ref>txt</ref></p></body>") == "[txt]"
    assert _md(b'<body><p><ref target="">txt</ref></p></body>') == "[txt]"
    assert _md(b'<body><graphic alt="a"/></body>') == "![a]()"

    # backtick in inline code needs a longer fence
    assert "``a`b``" in _md(b'<body><p><hi rend="#t">a\x60b</hi></p></body>')

    # inline code whose content abuts a backtick gets a space pad so the fence does not merge
    assert _md(b'<body><p><hi rend="#t">\x60x</hi></p></body>') == "`` `x ``"
    assert _md(b'<body><p><hi rend="#t">x\x60</hi></p></body>') == "`` x` ``"
    assert _md(b'<body><p><hi rend="#t">\x60</hi></p></body>') == "`` ` ``"

    # triple backtick in block code needs a 4-backtick fence
    result = _md(b"<body><code>a\x60\x60\x60b</code></body>")
    assert "````" in result
    assert "a```b" in result

    # a language hint on a block code element becomes the fence info string
    result = _md(b'<body><code rend="python">a\nb</code></body>')
    assert "```python\na\nb\n```" in result

    # ~~ inside del content must not close the strikethrough early
    assert "~~a\\~\\~b~~" in _md(b"<body><p><del>a~~b</del></p></body>")

    # del as a direct child of a table cell (no enclosing p)
    result = extract(
        "<html><body><table><tr><td><del>gone</del></td></tr></table></body>",
        output_format="markdown",
        include_formatting=True,
        config=ZERO_CONFIG,
    )
    assert result
    assert "~~gone~~" in result

    # del wrapping an inline child must preserve the strikethrough marker
    assert "~~**bold**~~" in _md(b'<body><p><del><hi rend="#b">bold</hi></del></p></body>')

    # pipe in graphic tail inside a table cell must be escaped
    assert "tail\\|text" in _md(
        b'<body><table><row><cell><graphic src="img.png" alt="img"/>tail|text</cell></row></table></body>'
    )
    # pipe in non-graphic element tail inside a cell must also be escaped (separate code path)
    assert "tail\\|pipe" in _md(b'<body><table><row><cell><hi rend="#b">bold</hi>tail|pipe</cell></row></table></body>')

    # block math in a cell must not inject newlines that split the table row
    result = _md(b"<body><table><row><cell>x \\[E=mc^2\\] y</cell></row></table></body>")
    assert "\n" not in result.strip()
    assert "$$ E=mc^2 $$" in result

    # bold wrapping a link must preserve both the bold marker and the link
    assert "**[link](http://x.com)**" in _md(b'<body><p><hi rend="#b"><ref target="http://x.com">link</ref></hi></p></body>')

    # a graphic wrapped in inline formatting must keep the image, not be dropped
    bold_img = b'<body><p><hi rend="#b">x <graphic src="i.jpg" alt="A"/> y</hi></p></body>'
    assert _md(bold_img) == "**x ![A](i.jpg) y**"
    struck_img = b'<body><p><del>x <graphic src="i.jpg" alt="A"/> y</del></p></body>'
    assert _md(struck_img) == "~~x ![A](i.jpg) y~~"


def test_markdown_asterisk_escaping():
    "Literal '*' in source text must be escaped so CommonMark renders it literally, not as emphasis."

    # a bare asterisk in plain paragraph text must not turn into emphasis
    assert _md(b"<body><p>This *should* not be italic and 3*4=12</p></body>") == "This \\*should\\* not be italic and 3\\*4=12"

    # a real <hi> bold marker must survive untouched next to escaped literal asterisks
    assert (
        _md(b'<body><p><hi rend="#b">bold</hi> and *literal* asterisks</p></body>') == "**bold** and \\*literal\\* asterisks"
    )

    # asterisks inside a heading are escaped, the '#' prefix is untouched
    assert _md(b'<body><head rend="h2">Title *with* asterisk</head></body>') == "## Title \\*with\\* asterisk"

    # asterisks inside a list item are escaped, the '- ' marker is untouched
    assert _md(b"<body><list><item>list item *text*</item></list></body>") == "- list item \\*text\\*"

    # asterisks inside table cell text are escaped alongside the pre-existing pipe escaping
    assert "a\\*b\\|c" in _md(b"<body><table><row><cell>a*b|c</cell></row></table></body>")

    # asterisks inside link text are escaped, the [text](url) syntax is untouched
    assert "[link \\*text\\*](http://x.com)" in _md(b'<body><p><ref target="http://x.com">link *text*</ref></p></body>')

    # asterisks inside image alt text are escaped
    assert "![a\\*b](i.png)" in _md(b'<body><graphic src="i.png" alt="a*b"/></body>')

    # asterisks inside struck-through (del) text are escaped, the ~~ markers are untouched
    assert _md(b"<body><p><del>a*b</del></p></body>") == "~~a\\*b~~"

    # a bold link keeps both its ** markers and its brackets: nested markup must not be
    # re-escaped as if it were literal source text
    assert (
        _md(b'<body><p><ref target="http://x.com"><hi rend="#b">bold link</hi></ref></p></body>')
        == "[**bold link**](http://x.com)"
    )

    # asterisks inside verbatim code (block and inline) must NOT be escaped
    assert _md(b"<body><code>a * b</code></body>") == "`a * b`"
    assert _md(b'<body><p><hi rend="#t">a*b</hi></p></body>') == "`a*b`"

    # a run of consecutive asterisks (e.g. a plain-text divider) must not be read as emphasis
    assert _md(b"<body><p>*** section break ***</p></body>") == "\\*\\*\\* section break \\*\\*\\*"

    # an even-length run must also be escaped character-by-character, not skipped as a pair
    assert _md(b"<body><p>**not bold**</p></body>") == "\\*\\*not bold\\*\\*"

    # a literal '*' touching a real <hi> open/close boundary (immediately inside or outside
    # the tag, singly or doubled) must be escaped without disturbing the real emphasis
    # marker. #i is the higher-risk case since its marker is a single '*', the same
    # character being escaped, while #b's '**' is a different-looking two-char sequence.
    for rend, marker in (("#i", "*"), ("#b", "**")):
        # just outside the opening tag
        assert _md(f'<body><p>*<hi rend="{rend}">x</hi></p></body>'.encode()) == f"\\*{marker}x{marker}"
        # just inside the opening tag (first character of the hi's own text)
        assert _md(f'<body><p><hi rend="{rend}">*x</hi></p></body>'.encode()) == f"{marker}\\*x{marker}"
        # just outside the closing tag
        assert _md(f'<body><p><hi rend="{rend}">x</hi>*</p></body>'.encode()) == f"{marker}x{marker}\\*"
        # just inside the closing tag (last character of the hi's own text)
        assert _md(f'<body><p><hi rend="{rend}">x*</hi></p></body>'.encode()) == f"{marker}x\\*{marker}"
        # wrapping the text from inside the tag on both sides
        assert _md(f'<body><p><hi rend="{rend}">*x*</hi></p></body>'.encode()) == f"{marker}\\*x\\*{marker}"
        # wrapping the whole <hi> element from outside on both sides
        assert _md(f'<body><p>*<hi rend="{rend}">x</hi>*</p></body>'.encode()) == f"\\*{marker}x{marker}\\*"
        # a literal '**' run just inside the tag on both sides
        assert _md(f'<body><p><hi rend="{rend}">**x**</hi></p></body>'.encode()) == f"{marker}\\*\\*x\\*\\*{marker}"
        # a literal '**' run just outside the tag on both sides
        assert _md(f'<body><p>**<hi rend="{rend}">x</hi>**</p></body>'.encode()) == f"\\*\\*{marker}x{marker}\\*\\*"

    # a pre-existing literal backslash immediately before an asterisk must round-trip:
    # rendered output should still show exactly one backslash then one asterisk
    assert _md(b"<body><p>Edge case: a\\*b</p></body>") == "Edge case: a\\\\\\*b"

    # include_formatting=False is plain-text mode: asterisks must be left completely alone
    assert _md(b"<body><p>This *stays* as-is</p></body>", include_formatting=False) == "This *stays* as-is"


def test_markdown_special_char_escaping():
    """Literal CommonMark metacharacters other than '*' must also be escaped so they render as
    themselves: '_', '`', '[', ']', '<', '~' are ambiguous wherever they appear in prose, while
    '#', '-', '+', '.'/')' after digits and '>' only matter at the very start of a fresh block
    line (heading/list/blockquote syntax). Everything else (quotes, parens, punctuation) is inert
    in body text and must be left alone.
    """

    # underscore, backtick, brackets and '<' are escaped anywhere in a paragraph
    assert (
        _md(b"<body><p>a_b_c and `code` and [bracket] and &lt;tag&gt; text</p></body>")
        == "a\\_b\\_c and \\`code\\` and \\[bracket\\] and \\<tag> text"
    )
    # a lone '~' is also escaped: GitHub renders a single tilde as strikethrough, not just '~~'
    assert _md(b"<body><p>~single~ tilde</p></body>") == "\\~single\\~ tilde"

    # a leading '#' in a plain paragraph must not become an ATX heading
    assert _md(b"<body><p># not a heading</p></body>") == "\\# not a heading"
    # a leading '>' in a plain paragraph must not become a blockquote
    assert _md(b"<body><p>&gt; not a quote</p></body>") == "\\> not a quote"
    # a leading '-'/'+' in a plain paragraph must not become a bullet list
    assert _md(b"<body><p>- not a list</p></body>") == "\\- not a list"
    assert _md(b"<body><p>+ not a list</p></body>") == "\\+ not a list"
    # a leading digit + '.'/')' in a plain paragraph must not become an ordered list
    assert _md(b"<body><p>1. not a list</p></body>") == "1\\. not a list"
    assert _md(b"<body><p>1) not a list</p></body>") == "1\\) not a list"

    # the same markers are safe mid-line and must be left alone (only line-start is risky)
    assert (
        _md(b"<body><p>mid-line - and 3.14 and 100% and word) stay put</p></body>")
        == "mid-line - and 3.14 and 100% and word) stay put"
    )

    # a list item's own content starting with a marker-like character must not nest as a
    # sub-list; the item's real '- '/'N. ' marker (added separately) is untouched
    assert _md(b"<body><list><item>- nested looking</item></list></body>") == "- \\- nested looking"
    assert (
        _md(b'<body><list rend="ol"><item>2. nested ordered looking</item></list></body>') == "1. 2\\. nested ordered looking"
    )

    # a blockquote element's own leading '>' must also be escaped
    assert _md(b"<body><quote>&gt; quoted text with - marker</quote></body>") == "> \\> quoted text with - marker"

    # a heading's own '#' prefix already claims the line, so an inner leading '#' is inert
    assert _md(b'<body><head rend="h2"># nested hash in heading</head></body>') == "## # nested hash in heading"

    # table cells are inline-only in GFM: a leading marker-like character there is never risky
    assert "| - looks like a list |" in _md(b"<body><table><row><cell>- looks like a list</cell></row></table></body>")

    # inert punctuation (quotes, parens, and other characters with no CommonMark meaning in
    # body text) must be left completely alone
    inert = b"<body><p>quote &quot; apostrophe ' paren ( ) percent % dollar $ at @ caret ^ eq = brace { } colon : semi ; comma , bang !</p></body>"
    assert (
        _md(inert)
        == "quote \" apostrophe ' paren ( ) percent % dollar $ at @ caret ^ eq = brace { } colon : semi ; comma , bang !"
    )
    # '!' alone (not immediately escaping a '[') does not need its own escaping
    assert _md(b"<body><p>! not an image on its own</p></body>") == "! not an image on its own"

    # verbatim code (block and inline) must not have any of these characters escaped
    assert _md(b"<body><code>a_b`c[d]e&lt;f&gt;</code></body>") == "``a_b`c[d]e<f>``"
    assert _md(b'<body><p><hi rend="#t">a_b`c</hi></p></body>') == "``a_b`c``"

    # brackets in link/image text are still escaped so a false image ('![...]') can't form,
    # without needing to escape '!' itself: an escaped '[' already blocks the image syntax
    assert (
        _md(b'<body><p><ref target="http://x.com">![img]-like text</ref></p></body>') == "[!\\[img\\]-like text](http://x.com)"
    )

    # a pre-existing literal backslash immediately before an underscore must round-trip:
    # rendered output should still show exactly one backslash then one underscore
    assert _md(b"<body><p>Edge case: a\\_b</p></body>") == "Edge case: a\\\\\\_b"

    # include_formatting=False is plain-text mode: none of these characters are touched
    assert (
        _md(b"<body><p>This _stays_ as-is with `code` [b] &lt;tag&gt;</p></body>", include_formatting=False)
        == "This _stays_ as-is with `code` [b] <tag>"
    )


def test_markdown_link_code_brackets():
    "Backslash escapes are literal inside a code span, so brackets in inline code within link text stay as-is."
    target = b' target="http://x.com"'
    cases = {
        b"<code>a[b]c</code>": "[`a[b]c`](http://x.com)",
        # code spans bind tighter than link brackets, unbalanced ones included
        b"<code>a]b</code>": "[`a]b`](http://x.com)",
        b'<hi rend="#t">x[0]</hi>': "[`x[0]`](http://x.com)",
        b"<code>a`b[1]</code>": "[``a`b[1]``](http://x.com)",
        # brackets in the surrounding link text are still escaped
        b"f <code>a]b</code> [q]": "[f `a]b` \\[q\\]](http://x.com)",
    }
    for inner, expected in cases.items():
        assert _md(b"<body><p><ref" + target + b">" + inner + b"</ref></p></body>") == expected


def test_markdown_link_angle_bracket_targets():
    "A '<' or '>' in a link/image target must stay inside the angle-bracket destination."
    # each URL forces the angle-bracket form (space/paren/</>) and must round-trip:
    # a bare '>' used to end the destination early (truncated URL), '<' voided the link
    cases = {
        "http://x.com/a>b": "[t](<http://x.com/a\\>b>)",
        "http://x.com/a<b": "[t](<http://x.com/a\\<b>)",
        "http://x.com/a<b>c": "[t](<http://x.com/a\\<b\\>c>)",
        "http://x.com/a b>c": "[t](<http://x.com/a b\\>c>)",
        # brackets at the very edge (abutting the < > delimiters) must still escape
        "http://x.com/end>": "[t](<http://x.com/end\\>>)",
        "<start.example/p": "[t](<\\<start.example/p>)",
        # a backslash already in the URL is itself escaped so it stays literal
        "http://x.com/a\\>b": "[t](<http://x.com/a\\\\\\>b>)",
        # consecutive brackets each pick up their own backslash
        "http://x.com/a>>b": "[t](<http://x.com/a\\>\\>b>)",
        # brackets abutting the opening/closing angle delimiter still escape
        ">x.com/p": "[t](<\\>x.com/p>)",
        "http://x.com/<>": "[t](<http://x.com/\\<\\>>)",
        # targets that were already correct keep their previous minimal form
        "http://x.com/a b/c": "[t](<http://x.com/a b/c>)",
        "http://x.com/a(b)": "[t](<http://x.com/a(b)>)",
        "http://x.com/a)b(c": "[t](<http://x.com/a)b(c>)",
        # a single unbalanced paren forces the wrap but needs no character escaping
        "http://x.com/a(b": "[t](<http://x.com/a(b>)",
        "http://x.com/plain": "[t](http://x.com/plain)",
    }
    for target, expected in cases.items():
        assert xml._md_link("t", target) == expected
        # images share the destination handling, only gaining a '!' prefix
        assert xml._md_link("t", target, image=True) == f"!{expected}"

    # a missing target degrades to plain bracketed text (no destination at all)
    assert xml._md_link("t", None) == "[t]"
    assert xml._md_link("t", None, image=True) == "![t]"

    # text-side escaping (brackets) and target escaping compose independently
    assert xml._md_link("a[b]c", "http://x.com/p>q") == "[a\\[b\\]c](<http://x.com/p\\>q>)"

    # end-to-end through xmltotxt: '>' and '<' arrive as entities in the attribute
    gt = b'<body><p><ref target="http://x.com/a&gt;b">t</ref></p></body>'
    assert _md(gt) == "[t](<http://x.com/a\\>b>)"
    lt = b'<body><graphic src="http://x.com/a&lt;b" alt="A"/></body>'
    assert _md(lt) == "![A](<http://x.com/a\\<b>)"


@pytest.mark.parametrize("include_formatting", [False, True])
def test_xmltotxt_decodes_text_but_preserves_urls(include_formatting):
    target = "https://example.org/?region=us&section=2&times=3&literal=&copy;"
    escaped = target.replace("&", "&amp;")
    tree = etree.fromstring(
        f'<body><p>It&amp;rsquo;s <ref target="{escaped}">AT&amp;amp;T</ref> '
        "&amp;#169; &amp;#xA9; &amp;lt;tag&amp;gt; &amp;notanentity;.</p>"
        f'<graphic src="{escaped}" title="It&amp;rsquo;s" alt="AT&amp;amp;T"/></body>'
    )
    before = etree.tostring(tree)
    tag = r"\<tag>" if include_formatting else "<tag>"
    separator = "\n\n" if include_formatting else "\n"
    expected = f"It’s [AT&T]({target}) © © {tag} &notanentity;.{separator}![It’s AT&T]({target})"
    assert xml.xmltotxt(tree, include_formatting).strip() == expected
    assert etree.tostring(tree) == before


def test_xmltotxt_no_mutation():
    "xmltotxt must not mutate its input tree (math/emphasis passes run on a deepcopy)."
    tree = etree.fromstring(b'<body><p>formula \\(x\\) <hi rend="#b"><hi rend="#i">y</hi></hi></p></body>')
    before = etree.tostring(tree, encoding="unicode")
    out = xml.xmltotxt(tree, True)
    assert "$x$" in out
    assert "***y***" in out
    assert etree.tostring(tree, encoding="unicode") == before  # source tree untouched


@pytest.mark.parametrize("include_formatting", [True, False])
@pytest.mark.parametrize("nested", [True, False])
def test_ordered_list_numbering_does_not_rescan_sibling_prefixes(include_formatting, nested):
    "Number flat and nested lists without repeated sibling scans or source mutations."
    visits = 0

    class CountedElement(etree.ElementBase):
        def itersiblings(self, *args, **kwargs):
            nonlocal visits
            for sibling in super().itersiblings(*args, **kwargs):
                visits += 1
                yield sibling

    parser = etree.XMLParser()
    parser.set_element_class_lookup(etree.ElementDefaultClassLookup(element=CountedElement))
    size = 100
    source = '<body><list rend="ol">' + "".join(f"<item>Entry {i}</item>" for i in range(size)) + "</list></body>"
    if nested:
        source = source.replace(
            "Entry 99</item>",
            'Entry 99<list rend="ol"><item>Nested entry</item></list>after nested</item>',
        )
    tree = etree.fromstring(source, parser)
    before = etree.tostring(tree)

    result = xml.xmltotxt(tree, include_formatting)

    expected = [f"{i + 1}. Entry {i}" if include_formatting else f"- Entry {i}" for i in range(size)]
    if nested:
        expected.extend(
            ["     1. Nested entry", "", "     after nested"] if include_formatting else ["  - Nested entry", "after nested"]
        )
    assert result.strip().splitlines() == expected
    assert visits == 0
    assert etree.tostring(tree) == before
    assert xml._list_marker(tree[0][-1], include_formatting) == ("100. " if include_formatting else "- ")


def test_ordered_list_numbers_ignore_non_item_children():
    "Preserve numbering when malformed lists contain nested lists without item wrappers."
    tree = etree.fromstring(
        '<body><list rend="ol"><item>Outer<list rend="ol"><item>First</item>'
        '<list rend="ol"><list rend="ol"><item>Nested</item></list>after</list>'
        "</list></item></list></body>"
    )
    assert xml.xmltotxt(tree, True) == "1. Outer\n   1. First\n   1. Nested\n\n      after\n"


def test_math_conversion():
    "LaTeX math delimiters are converted to $ notation; unmatched delimiters and code are left alone."
    # inline math \(...\) → $...$
    assert _md(b"<body><p>\\(x^2\\)</p></body>") == "$x^2$"
    # unmatched \( must not become a lone $
    assert _md(b"<body><p>regex \\( open</p></body>") == "regex \\( open"
    # math delimiters inside a fenced code block must not be converted
    tree = etree.fromstring(b"<body><code>prefix\n\\[E=mc^2\\]\nsuffix</code></body>")
    assert "\\[E=mc^2\\]" in xml.xmltotxt(tree, include_formatting=True)
    # math delimiters inside inline code must not be converted either
    tree = etree.fromstring(b'<body><p>use <hi rend="#t">a\\(x\\)b</hi> here</p></body>')
    assert "`a\\(x\\)b`" in xml.xmltotxt(tree, include_formatting=True)
    # but math in a code element's prose tail is still converted
    tree = etree.fromstring(b"<body><p><code>k</code> then \\(t\\) end</p></body>")
    assert "`k` then $t$ end" in xml.xmltotxt(tree, include_formatting=True)


def test_math_is_not_commonmark_escaped():
    """Inside a formula '_', '*', '[', ']', '<', '`' and '~' are LaTeX notation, so the
    CommonMark escaping pass must step over math spans while still escaping the prose
    around them."""

    # subscripts and '<' survive inline math verbatim
    assert _md(b"<body><p>we write \\(a_1 &lt; a_2\\) here</p></body>") == "we write $a_1 < a_2$ here"
    # block math too, including braces, stars and brackets
    assert _md(b"<body><p>\\[ x_i = \\sum_j A_{ij} y_j^* \\]</p></body>") == "$$\nx_i = \\sum_j A_{ij} y_j^*\n$$"
    assert _md(b"<body><p>\\(\\left[u_0\\right]\\)</p></body>") == "$\\left[u_0\\right]$"
    # prose on both sides of a formula is still escaped
    assert _md(b"<body><p>file_one has \\(n_1\\) rows in dir_two</p></body>") == "file\\_one has $n_1$ rows in dir\\_two"
    # an unmatched delimiter is not a math span, so its text is escaped as ordinary prose
    assert _md(b"<body><p>regex \\( a_b open</p></body>") == "regex \\( a\\_b open"


def test_dollar_math_is_not_commonmark_escaped():
    """Formulas already written as $...$ or $$...$$ in the source are LaTeX too (#986). They are
    recognized with the Pandoc rules, so dollar amounts in prose are still escaped as text."""

    # inline $...$ keeps its subscripts, braces and superscripts
    assert _md(b"<body><p>follows $V_i = B V^h$ here</p></body>") == "follows $V_i = B V^h$ here"
    assert _md(b"<body><p>rate $k_{on}$ and $x_i^2$</p></body>") == "rate $k_{on}$ and $x_i^2$"
    # display $$...$$, also over several lines
    assert _md(b"<body><p>$$x_i = \\sum_j A_{ij} y_j^*$$</p></body>") == "$$x_i = \\sum_j A_{ij} y_j^*$$"
    assert _md(b"<body><p>$$\na_1 &lt; a_2\n$$</p></body>") == "$$\na_1 < a_2\n$$"
    # prose around a formula is still escaped
    assert _md(b"<body><p>file_one has $n_1$ rows</p></body>") == "file\\_one has $n_1$ rows"
    # dollar amounts are not math: a closing $ needs a non-space before it and no digit after it
    assert _md(b"<body><p>from $5 to $10_000</p></body>") == "from $5 to $10\\_000"
    assert _md(b"<body><p>from $1_000-$2_000</p></body>") == "from $1\\_000-$2\\_000"
    assert _md(b"<body><p>set $user_name and $host</p></body>") == "set $user\\_name and $host"
    # an opening $ needs a non-space after it, and an escaped \\$ is no delimiter
    assert _md(b"<body><p>a $ b_c $ d</p></body>") == "a $ b\\_c $ d"
    assert _md(b"<body><p>\\$a_b$</p></body>") == "\\$a\\_b$"
    # shell variables are not math: a closing $ is not followed by a word character, "(" or "{"
    assert _md(b'<body><p>set $env:MY_PATH = "$(pwd)/bin"</p></body>') == 'set $env:MY\\_PATH = "$(pwd)/bin"'
    assert _md(b"<body><p>export PATH=$HOME/my_bin:$PATH</p></body>") == "export PATH=$HOME/my\\_bin:$PATH"
    assert _md(b"<body><p>echo $my_dir/${file_name}</p></body>") == "echo $my\\_dir/${file\\_name}"
    # end to end, as reported in #986
    doc = (
        "<html><body><article><p>The measured response follows $V_i = B V^h$. Each parameter is "
        "estimated from independent measurements to describe the observed biological process and its "
        "quantitative response, reported here together with the methods and results.</p></article></body></html>"
    )
    assert "$V_i = B V^h$" in extract(doc, output_format="markdown", include_formatting=True, config=ZERO_CONFIG)


def test_math_recovery():
    "MathML is replaced by its LaTeX source instead of being discarded with the <math> subtree."
    options = core.Extractor()
    options.tables = True

    def clean(html_string):
        return etree.tostring(
            tree_cleaning(html.fromstring(html_string), options),
            encoding="unicode",
        )

    # the annotation holds the original LaTeX and takes precedence over alttext
    result = clean(
        '<html><body><p>a <math alttext="rendered"><semantics>'
        '<annotation encoding="application/x-tex">x^2</annotation>'
        "</semantics></math> b</p></body></html>"
    )
    assert "\\(x^2\\)" in result
    assert "rendered" not in result
    # alttext is used when there is no LaTeX annotation
    assert "\\(y_1\\)" in clean('<html><body><p>a <math alttext="y_1"><mi>y</mi></math> b</p></body></html>')
    # display="block" yields block delimiters
    assert "\\[z\\]" in clean('<html><body><p><math display="block" alttext="z"><mi>z</mi></math></p></body></html>')
    # nothing to recover: unchanged behaviour, the element is dropped
    result = clean("<html><body><p>a <math><mi>q</mi></math> b</p></body></html>")
    assert "math" not in result
    assert "q" not in result
    # the tail of the formula survives alongside the recovered source
    assert "\\(u\\) tail" in clean('<html><body><p><math alttext="u"><mi>u</mi></math> tail</p></body></html>')
    # a formula in a table cell is no longer silently emptied
    result = clean(
        "<html><body><table><tr><td>name</td>"
        '<td><math alttext="1.33\\times 10^{-4}"><mi>v</mi></math></td></tr></table></body></html>'
    )
    assert "1.33\\times 10^{-4}" in result

    # end to end: Markdown output renders the recovered formula as $...$
    doc = (
        "<html><body><article><p>Some introductory prose that is long enough to be retained here.</p>"
        '<p>The error was <math alttext="1.33\\times 10^{-4}"><semantics>'
        '<annotation encoding="application/x-tex">1.33\\times 10^{-4}</annotation>'
        "</semantics></math> overall.</p></article></body></html>"
    )
    assert "$1.33\\times 10^{-4}$" in extract(doc, output_format="markdown", config=ZERO_CONFIG)


def test_math_recovery_data_mw():
    "Parsoid/MediaWiki keeps the LaTeX source in the data-mw attribute of <math>: formulas are not dropped."

    def math_tag(extsrc, content="<mrow><mi>x</mi></mrow>", **attributes):
        data_mw = json.dumps({"name": "math", "attrs": {}, "body": {"extsrc": extsrc}})
        attrs = " ".join(f'{k}="{v}"' for k, v in {"typeof": "mw:Extension/math", **attributes}.items())
        return f"<math {attrs} data-mw='{data_mw}'>{content}</math>"

    def extract_formula(formula):
        return _extract_doc(f"<p>with {formula} representing an unknown</p>", output_format="markdown")

    # inline formula: surrounding whitespace is trimmed
    assert "$ax^2 + bx + c = 0$" in extract_formula(math_tag(" ax^2 + bx + c = 0 "))
    # display="block" yields block delimiters
    formula = math_tag("e^{i \\pi} + 1 = 0", display="block")
    result = _extract_doc(f"<p>The identity is</p><p>{formula}</p>", output_format="markdown")
    assert "$$\ne^{i \\pi} + 1 = 0\n$$" in result
    # <annotation> and alttext keep precedence over data-mw
    annotation = '<semantics><annotation encoding="application/x-tex">y^2</annotation></semantics>'
    result = extract_formula(math_tag("x^2", annotation))
    assert "$y^2$" in result
    assert "x^2" not in result
    result = extract_formula(math_tag("x^2", alttext="y_1"))
    assert "$y_1$" in result
    assert "x^2" not in result
    # an empty <annotation> does not fall through to data-mw
    empty_annotation = '<semantics><annotation encoding="application/x-tex"> </annotation></semantics>'
    assert extract_formula(math_tag("x^2", empty_annotation)).endswith("with representing an unknown")


@pytest.mark.parametrize(
    "data_mw",
    [
        "",
        '{"name":"math"',
        '{"name":"math","body":{}}',
        '{"body":"x^2"}',
        "[1, 2]",
        '{"body":{"extsrc":42}}',
        '{"body":{"extsrc":"  "}}',
        pytest.param("[" * 20000 + "]" * 20000, id="too-deep"),
        # JSON escapes decoding to characters lxml refuses to store: the formula is dropped and tail stays intact
        '{"body":{"extsrc":"a\\u0000b"}}',
        '{"body":{"extsrc":"a\\ud800b"}}',
        '{"body":{"extsrc":"a\\uffffb"}}',
    ],
)
def test_math_recovery_data_mw_malformed(data_mw):
    "A damaged or unexpected data-mw attribute is ignored without losing surrounding text."
    formula = f"<math data-mw='{data_mw}'><mrow><mi>x</mi></mrow></math>"
    assert _extract_doc(f"<p>with {formula} representing an unknown</p>").endswith("with representing an unknown")


def test_inline_edge_cases():
    "Cover lb in inline context, structural-tag fallback, and redundant emphasis collapse."
    # <lb/> inside an inline element (hi) renders as a newline
    assert "**A\nB**" in xml.xmltotxt(etree.fromstring(b'<body><p><hi rend="#b">A<lb/>B</hi></p></body>'), True)
    # structural tag (e.g. <span>) nested inside inline: its text is carried through
    assert "**carried**" in xml.xmltotxt(
        etree.fromstring(b'<body><p><hi rend="#b"><span>carried</span></hi></p></body>'),
        True,
    )
    # redundant nested emphasis is collapsed: **x** not ****x****
    assert (
        xml.xmltotxt(
            etree.fromstring(b'<body><p><hi rend="#b"><hi rend="#b">x</hi></hi></p></body>'),
            True,
        ).strip()
        == "**x**"
    )


def test_heading_inline_formatting():
    "A heading keeps its # prefix even when it starts with an inline child (e.g. <h2><strong>...)."

    # child-first headings must NOT lose the # prefix
    assert _md(b'<body><head rend="h2"><hi rend="#b">B</hi> text</head></body>') == "## **B** text"
    assert _md(b'<body><head rend="h2"><hi rend="#b">B</hi></head></body>') == "## **B**"
    assert _md(b'<body><head rend="h3"><hi rend="#i">I</hi> rest</head></body>') == "### *I* rest"
    assert _md(b'<body><head><hi rend="#b">B</hi> t</head></body>') == "## **B** t"  # no rend -> level 2
    # text-first and plain headings are unchanged
    assert _md(b'<body><head rend="h2">x <hi rend="#b">B</hi></head></body>') == "## x **B**"
    assert _md(b'<body><head rend="h2">plain</head></body>') == "## plain"
    # a heading inside a table cell stays prefix-less
    assert (
        _md(b'<body><table><row><cell><head rend="h3"><hi rend="#b">H</hi></head></cell></row></table></body>') == "| **H** |"
    )


def test_mixed_content_extraction():
    "Test extraction from HTML with mixed content."
    html_content = '<html><body><p>Text here</p><img src="img.jpg"/><video src="video.mp4"/></body></html>'
    assert extract(html_content, fast=False, config=ZERO_CONFIG) == "Text here"


def test_nonstd_html_entities():
    "Test handling non-standard HTML entities."
    html_content = "<html><body><p>Text &customentity; more text</p></body></html>"
    assert extract(html_content, fast=False, config=ZERO_CONFIG) == "Text &customentity; more text"


def test_large_doc_performance():
    "Performance test on large HTML documents."
    large_html = "<html><body>" + "<p>Sample text</p>" * 10000 + "</body></html>"
    start = time.time()
    extract(large_html, fast=False, config=ZERO_CONFIG)
    end = time.time()
    assert end - start < 5, "Large document performance issue"


@pytest.mark.skipif(not LANGID_FLAG, reason="py3langid not installed")
def test_lang_detection():
    "Accuracy of language detection."
    samples = [
        {"html": "<html><body><p>Texto en español</p></body></html>", "expected": "es"},
        {"html": "<html><body><p>Texte en français</p></body></html>", "expected": "fr"},
    ]
    for sample in samples:
        result = extract(sample["html"], fast=False, config=ZERO_CONFIG)
        detected = language_classifier(result, "")
        assert detected == sample["expected"]


@pytest.mark.parametrize(
    ("include_comments", "min_comm_size", "kept"),
    [(True, "1", True), (False, "1", False), (True, "1000", False)],
)
def test_min_output_size_with_comments(include_comments, min_comm_size, kept):
    "A document is discarded only if both its text and its comments are below their minimum."
    page = (
        "<html><body><article><p>Short main text.</p></article>"
        '<div id="comments"><p>A reader comment that is long enough to count as comments text.</p></div>'
        "</body></html>"
    )
    config = use_config()
    config["DEFAULT"]["MIN_OUTPUT_SIZE"] = "100"
    config["DEFAULT"]["MIN_OUTPUT_COMM_SIZE"] = min_comm_size
    assert (extract(page, include_comments=include_comments, config=config) is not None) is kept


def test_config_loading():
    "Check if the config file is read correctly."
    with pytest.raises(FileNotFoundError):
        config = use_config(filename="/bogus-dir/bogus-file.txt")

    config = use_config(filename=path.join(RESOURCES_DIR, "newsettings.cfg"))
    assert config is not None

    # an explicit config object short-circuits and is returned unchanged
    assert use_config(config=config) is config

    # the settingsfile= argument must actually be applied, not silently ignored:
    # newsettings.cfg sets MIN_OUTPUT_SIZE/MIN_EXTRACTED_SIZE far above this doc's length
    settingsfile = path.join(RESOURCES_DIR, "newsettings.cfg")
    html = "<html><body><article><p>Short paragraph of content here.</p></article></body></html>"
    assert extract(html) is not None
    assert extract(html, settingsfile=settingsfile) is None
    assert extract_with_metadata(html, settingsfile=settingsfile) is None
    # an explicit config object is still honored when no settingsfile is given
    assert extract(html, config=NEW_CONFIG) is None
    # a missing settingsfile is reported, not silently ignored
    with pytest.raises(FileNotFoundError):
        extract(html, settingsfile="/bogus-dir/bogus-file.txt")

    # a partial settings file must not raise NoOptionError: defaults are seeded, user keys override
    import tempfile

    with tempfile.NamedTemporaryFile("w", suffix=".cfg", delete=False) as tmp:
        tmp.write("[DEFAULT]\nMIN_EXTRACTED_SIZE = 9999\n")
        partial_path = tmp.name
    partial = use_config(filename=partial_path)
    options = core.Extractor(config=partial)
    assert options.min_extracted_size == 9999  # from the partial file
    # unset key falls back to default; read fresh as DEFAULT_CONFIG may be mutated in-place elsewhere
    assert options.min_output_size == use_config().getint("DEFAULT", "MIN_OUTPUT_SIZE")


def test_settings_element_lists():
    "Modifying MANUALLY_CLEANED/MANUALLY_STRIPPED in place affects extraction (issue #746)."
    html = (
        "<html><body><div>"
        "<p>Alpha paragraph number one with more than enough length to be considered real body content.</p>"
        "<blockquote>Quoted block of text which is normally retained within the trafilatura extraction output.</blockquote>"
        "<p>Beta paragraph number two also with more than enough length to be treated as real body content.</p>"
        "<p>Gamma paragraph number three providing extra padding for the document body content section here.</p>"
        "<p>Delta paragraph number four keeping the extracted text comfortably above the minimum size limit.</p>"
        "</div></body></html>"
    )

    # by default the blockquote and its content are part of the output
    assert "Quoted block" in extract(html, fast=True)

    # documented usage: an in-place change discards the element and its content
    MANUALLY_CLEANED.append("blockquote")
    try:
        assert "Quoted block" not in extract(html, fast=True)
    finally:
        MANUALLY_CLEANED.remove("blockquote")

    # restoring the list restores the default behavior
    assert "Quoted block" in extract(html, fast=True)


def test_is_probably_readerable():
    "Test is_probably_readerable function."
    assert not is_probably_readerable("ABC")

    very_small_str = "hello there"
    small_str = "hello there " * 11
    large_str = "hello there " * 12
    very_large_str = "hello there " * 50
    linebreaks_str = f"{large_str} <br>" * 10

    very_small_doc = load_html(f"<html><p id='main'>{very_small_str}</p></html>")
    small_doc = load_html(f"<html><p id='main'>{small_str}</p></html>")
    large_doc = load_html(f"<html><p id='main'>{large_str}</p></html>")
    very_large_doc = load_html(f"<html><p id='main'>{very_large_str}</p></html>")
    likely_doc = load_html(
        f"<html><p id='main' class='header'>{very_large_str}</p><p id='header' class='article'>{very_large_str}</p><p id='footer' class='body'>{very_large_str}</p></html>"
    )
    unlikely_doc = load_html(f"<html><p id='header'>{very_large_str}</p><p class='footer'>{very_large_str}</p></html>")
    visible_doc = load_html(
        f"<html><p id='main' style='display: block'>{very_large_str}</p><p id='main'>{very_large_str}</p><p id='main' aria-hidden='false'>{very_large_str}</p></html>"
    )
    invisible_doc = load_html(
        f"<html><p id='main' style='display: none'>{very_large_str}</p><p id='main' hidden>{very_large_str}</p><p id='main' aria-hidden='true'>{very_large_str}</p></html>"
    )
    linebreaks_doc = load_html(f"<html><div>{linebreaks_str * 10}</div></html>")
    no_linebreaks_doc = load_html(f"<html><div>{large_str * 10}</div></html>")

    docs = (very_small_doc, small_doc, large_doc, very_large_doc)
    for options, expected in (
        (None, (False, False, False, True)),
        ({"min_content_length": 120, "min_score": 0}, (False, True, True, True)),
        ({"min_content_length": 200, "min_score": 0}, (False, False, False, True)),
        ({"min_content_length": 0, "min_score": 4}, (False, True, True, True)),
        ({"min_content_length": 0, "min_score": 11.5}, (False, False, True, True)),
    ):
        assert tuple(is_probably_readerable(doc, options) for doc in docs) == expected, options

    # should check id and class attributes
    assert is_probably_readerable(likely_doc)
    assert not is_probably_readerable(unlikely_doc)
    assert not is_probably_readerable(load_html(f"<html><p class='FOOTER'>{very_large_str}</p></html>"))

    # should check linebreaks in div elements
    assert is_probably_readerable(linebreaks_doc)
    assert not is_probably_readerable(no_linebreaks_doc)

    # a node visibility checker provided as option is used
    for visible in (False, True):
        calls = []
        options = {"visibility_checker": lambda node, visible=visible, calls=calls: calls.append(node) or visible}
        assert is_probably_readerable(very_large_doc, options) is visible
        assert calls

    # should use default node visibility checker
    assert is_probably_readerable(visible_doc)
    assert not is_probably_readerable(invisible_doc)

    # https://github.com/mozilla/readability/blob/main/test/test-pages/mozilla-2/source.html#L22
    with open(
        path.join(RESOURCES_DIR, "mozilla.org.firefox.developer.html"),
        encoding="utf-8",
    ) as f:
        teststring = f.read()

    doc = load_html(teststring)
    assert not is_probably_readerable(doc)


def test_html_conversion():
    "Test conversion from internal XML to HTML output."
    xml = """<xml>
    <list>
        <item>Item 1</item>
        <item>Item 2</item>
    </list>
    <p>Text</p>
    <head rend="h1">Heading 1</head>
    <head rend="h2">Heading 2</head>
    <head>No attribute</head>
    <hi rend="#i">Italic</hi>
    <hi rend="#b">Bold</hi>
    <hi>No rend</hi>
    <ref target="https://example.com">Link</ref>
    <ref>No href</ref>
</xml>"""
    tree = etree.fromstring(xml)
    html_tree = trafilatura.htmlprocessing.convert_to_html(copy(tree))
    expected_html = """<html><body>
    <ul>
        <li>Item 1</li>
        <li>Item 2</li>
    </ul>
    <p>Text</p>
    <h1>Heading 1</h1>
    <h2>Heading 2</h2>
    <h3>No attribute</h3>
    <i>Italic</i>
    <strong>Bold</strong>
    <i>No rend</i>
    <a href="https://example.com">Link</a>
    <a href="">No href</a>
</body></html>"""
    assert etree.tostring(html_tree, method="html").decode() == expected_html

    html = "<html><body><article><h1>Title</h1><p>Text.</p></article></body></html>"
    excepted_html = """<html>
  <body>
    <h1>Title</h1>
    <p>Text.</p>
  </body>
</html>"""
    result = extract(html, output_format="html", config=ZERO_CONFIG)
    assert result == excepted_html

    html = "<html><body><article><h1>Title 1</h1><p>Text.</p></article></body></html>"
    excepted_html = """<html>
  <head>
    <meta name="title" content="Title 1"/>
    <meta name="fingerprint" content="f6fd180b8fbe3670"/>{lang}
    <meta name="filedate" content="{filedate}"/>
  </head>
  <body>
    <h1>Title 1</h1>
    <p>Text.</p>
  </body>
</html>""".format(
        lang='\n    <meta name="language" content="ext"/>' if LANGID_FLAG else "",
        filedate=datetime.now().astimezone().strftime("%Y-%m-%d"),
    )
    result = extract(html, output_format="html", config=ZERO_CONFIG, with_metadata=True)
    assert result == excepted_html

    # list-valued metadata (tags, categories) is joined as in the XML output
    html = '<html><head><meta name="keywords" content="k1"/><meta property="article:tag" content="k2"/></head><body><article><h1>Title 1</h1><p>Text.</p></article></body></html>'
    result = extract(html, output_format="html", config=ZERO_CONFIG, with_metadata=True)
    assert '<meta name="tags" content="k1;k2"/>' in result

    # regression #819/#777: row->tr, head cell->th, plain cell->td, span/role dropped
    table_xml = (
        "<body><table>"
        '<row span="3"><cell role="head">Name</cell><cell role="head">Phone</cell></row>'
        '<row span="3"><cell>Jane</cell><cell>p1</cell><cell>p2</cell></row>'
        "</table></body>"
    )
    table_html = etree.tostring(trafilatura.htmlprocessing.convert_to_html(etree.fromstring(table_xml)), encoding="unicode")
    assert table_html == (
        "<html><body><table>"
        "<tr><th>Name</th><th>Phone</th></tr>"
        "<tr><td>Jane</td><td>p1</td><td>p2</td></tr>"
        "</table></body></html>"
    )

    # regression: internal <graphic> must become <img> in HTML output, keeping src/alt/title
    img_xml = '<body><graphic src="a.jpg" alt="cap" title="t"/></body>'
    img_html = etree.tostring(trafilatura.htmlprocessing.convert_to_html(etree.fromstring(img_xml)), encoding="unicode")
    assert img_html == '<html><body><img src="a.jpg" alt="cap" title="t"/></body></html>'

    # end-to-end: an image reaches HTML output as <img> (not <graphic>)
    doc = '<html><body><article><p>Body text here.</p><img src="pic.jpg" alt="a"/></article></body></html>'
    out = extract(doc, output_format="html", include_images=True, config=ZERO_CONFIG)
    assert '<img src="pic.jpg" alt="a"/>' in out
    assert "<graphic" not in out

    # ordered lists stay ordered in HTML output
    list_xml = '<body><list rend="ol"><item>a</item></list><list rend="ul"><item>b</item></list></body>'
    list_html = etree.tostring(trafilatura.htmlprocessing.convert_to_html(etree.fromstring(list_xml)), encoding="unicode")
    assert list_html == "<html><body><ol><li>a</li></ol><ul><li>b</li></ul></body></html>"
    doc = "<html><body><article><p>Body text here.</p><ol><li>first</li><li>second</li></ol></article></body></html>"
    out = extract(doc, output_format="html", config=ZERO_CONFIG)
    assert "<ol>\n      <li>first</li>\n      <li>second</li>\n    </ol>" in out

    # the start number of an ordered list is kept in XML and HTML, not in TEI
    doc = '<html><body><article><p>Body text here.</p><ol start="3"><li>third</li><li>fourth</li></ol></article></body></html>'
    assert '<list rend="ol" start="3">' in extract(doc, output_format="xml", config=ZERO_CONFIG)
    assert '<ol start="3">' in extract(doc, output_format="html", config=ZERO_CONFIG)
    assert "3. third\n4. fourth" in extract(doc, output_format="markdown", config=ZERO_CONFIG)
    tei = extract(doc, output_format="xmltei", config=ZERO_CONFIG)
    assert '<list rend="ol">' in tei
    assert "start=" not in tei
    # a nested start is kept in XML and HTML, markdown restarts at 1
    doc = '<html><body><article><p>Body text here.</p><ol start="4"><li>a<ol start="7"><li>b</li></ol></li></ol></article></body></html>'
    assert '<list rend="ol" start="7">' in extract(doc, output_format="xml", config=ZERO_CONFIG)
    assert '<ol start="7">' in extract(doc, output_format="html", config=ZERO_CONFIG)
    assert "4. a\n   1. b" in extract(doc, output_format="markdown", config=ZERO_CONFIG)
    # a raw <list> keeps a valid start
    doc = '<html><body><article><p>Body text here.</p><list rend="ol" start="5"><item>a</item></list></article></body></html>'
    assert '<list rend="ol" start="5">' in extract(doc, output_format="xml", config=ZERO_CONFIG)
    assert '<ol start="5">' in extract(doc, output_format="html", config=ZERO_CONFIG)


def test_ordered_list_start_from_fallback(monkeypatch):
    "The start number is validated for lists coming from readability too."
    # an empty main extraction lets the fallback output win
    monkeypatch.setattr(core, "extract_content", lambda *_: (etree.Element("body"), ""))
    items = "".join(f"<li>Item number {i} with enough words to count as real text.</li>" for i in range(4))
    for start, marker in (("3", "3. "), ("\u00b2", "1. "), ("x", "1. "), ("-2", "1. ")):
        doc = f'<html><body><article><ol start="{start}">{items}</ol></article></body></html>'
        markdown = extract(doc, output_format="markdown", config=ZERO_CONFIG)
        assert markdown.startswith(marker)
        html = extract(doc, output_format="html", config=ZERO_CONFIG)
        assert ('<ol start="3">' in html) == (start == "3")
        assert f'start="{start}"' not in html or start == "3"
    # only lists keep a start attribute in XML
    items = items.replace("<li>", '<li start="9">')
    cells = "".join(f'<tr><td start="9">Cell number {i} with enough words to count as real text.</td></tr>' for i in range(4))
    for content in (f'<ol start="3">{items}</ol>', f"<table>{cells}</table>"):
        xml = extract(f"<html><body><article>{content}</article></body></html>", output_format="xml", config=ZERO_CONFIG)
        assert ('start="3"' in xml) == content.startswith("<ol")
        assert 'start="9"' not in xml


@pytest.mark.parametrize("with_metadata", [False, True])
def test_html_output_preserves_document(with_metadata):
    "HTML output keeps comments and leaves the extracted XML available for other formats."
    document = Document(
        title="Title",
        body=etree.fromstring('<body><p>Body text.</p><p> </p><list rend="ol"><item>First</item></list></body>'),
        commentsbody=etree.fromstring('<body><p>A <hi rend="#b">comment</hi>.</p><p> </p></body>'),
    )
    before = (etree.tostring(document.body), etree.tostring(document.commentsbody))

    result = trafilatura.htmlprocessing.build_html_output(document, with_metadata=with_metadata)
    tree = etree.fromstring(result)
    assert tree.xpath("body/ol/li/text()") == ["First"]
    assert tree.xpath("body/section[@class='comments']/p/strong/text()") == ["comment"]
    assert not tree.xpath(".//p[not(normalize-space())]")
    assert (etree.tostring(document.body), etree.tostring(document.commentsbody)) == before
    assert trafilatura.htmlprocessing.build_html_output(document, with_metadata=with_metadata) == result
    assert (tree.find("head") is not None) is with_metadata


def test_html_output_comments_option():
    "The public extractor includes comments only when requested."
    source = (
        '<html><body><article><p>Body text.</p></article><div class="comments"><p>A reader comment.</p></div></body></html>'
    )
    for include_comments in (False, True):
        result = extract(source, output_format="html", config=ZERO_CONFIG, include_comments=include_comments)
        tree = etree.fromstring(result)
        assert bool(tree.xpath("body/section[@class='comments']")) is include_comments
        if include_comments:
            assert tree.xpath("body/section/p/text()") == ["A reader comment."]


_PYTHON_DL = '<dl><dt><strong>Python</strong></dt><dd>A <a href="https://python.org">language</a></dd><dd>A snake</dd></dl>'
_NESTED_DL = "<dl><dt>Drinks</dt><dd>Hot<ul><li>Tea</li></ul>and<dl><dt>Cold</dt><dd>Milk</dd></dl>end</dd></dl>"
_DL_IN_UL = "<ul><li>Outer<dl><dt>Term</dt><dd>Text</dd></dl>tail</li></ul>"


@pytest.mark.parametrize(
    ("fragment", "expected"),
    [
        # several descriptions for one term, with inline formatting and links
        (_PYTHON_DL, _PYTHON_DL),
        # nested lists keep their type, text and tails
        (_NESTED_DL, _NESTED_DL),
        (_DL_IN_UL, _DL_IN_UL),
        # malformed lists: dt and dd outside of a description list become list items
        ("<ul><li>a</li><dd>b</dd></ul>", "<ul><li>a</li><li>b</li></ul>"),
        ("<ol><dt>a</dt><li>b</li></ol>", "<ol><li>a</li><li>b</li></ol>"),
    ],
    ids=["descriptions-inline", "nested-in-dl", "dl-in-ul", "dd-in-ul", "dt-in-ol"],
)
def test_html_output_description_lists(fragment, expected):
    "HTML output keeps description lists and only uses dt and dd inside them."
    doc = f"<html><body><article><p>Lead paragraph.</p>{fragment}<p>Trailing paragraph.</p></article></body></html>"
    result = extract(doc, output_format="html", include_formatting=True, include_links=True, config=ZERO_CONFIG)
    body = etree.fromstring(result, etree.XMLParser(remove_blank_text=True)).find("body")
    assert (
        etree.tostring(body, encoding="unicode") == f"<body><p>Lead paragraph.</p>{expected}<p>Trailing paragraph.</p></body>"
    )


def test_deprecations():
    "Test deprecated function parameters."
    htmlstring = "<html><body><article>ABC</article></body></html>"
    with pytest.deprecated_call():
        assert extract(htmlstring, no_fallback=True, config=ZERO_CONFIG) is not None
    with pytest.deprecated_call():
        assert bare_extraction(htmlstring, no_fallback=True, config=ZERO_CONFIG) is not None
    with pytest.deprecated_call():
        assert bare_extraction(htmlstring, as_dict=True, config=ZERO_CONFIG) is not None
    with pytest.raises(ValueError):
        extract(htmlstring, max_tree_size=100)
    with pytest.raises(ValueError):
        bare_extraction(htmlstring, max_tree_size=100)

    # single source of truth for the effective "fast" flag
    with pytest.deprecated_call():
        assert core._check_deprecation(no_fallback=True) is True
    assert core._check_deprecation(fast=True) is True
    assert core._check_deprecation() is False

    # regression: no_fallback=True must reach Extractor.fast via both entry points
    captured = []

    class _SpyExtractor(core.Extractor):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            captured.append(self.fast)

    with patch.object(core, "Extractor", _SpyExtractor):
        with pytest.deprecated_call():
            extract(htmlstring, no_fallback=True, config=ZERO_CONFIG)
        with pytest.deprecated_call():
            bare_extraction(htmlstring, no_fallback=True, config=ZERO_CONFIG)
    assert captured
    assert all(captured)


def test_incompatible_options(caplog):
    "Incoherent option combinations warn (but do not raise) when building an Extractor."
    with caplog.at_level(logging.WARNING):
        # precision + recall: recall wins
        options = core.Extractor(precision=True, recall=True)
        assert options.focus == "recall"
        assert "mutually exclusive" in caplog.text

        # tei_validation only meaningful with xmltei output
        caplog.clear()
        core.Extractor(tei_validation=True, output_format="txt")
        assert "tei_validation" in caplog.text

        # include_formatting flattened away by JSON serialization
        caplog.clear()
        core.Extractor(formatting=True, output_format="json")
        assert "JSON" in caplog.text

        # coherent combinations stay silent
        caplog.clear()
        core.Extractor(tei_validation=True, output_format="xmltei")
        core.Extractor(formatting=True, output_format="html")
        core.Extractor(formatting=True, output_format="markdown")
        assert caplog.text == ""


def test_tree_cleaning_recall_keeps_paragraphs(options, monkeypatch):
    "The deletions are undone when they would remove every paragraph, outside recall only if almost no text is left."
    words = "word " * 60
    page_shapes = {
        # a page swallowed by an unclosed aside or button
        "<html><body><aside><p>only text</p></aside></body></html>": (True, True),
        "<html><body><button>Menu<div><p>only text</p><p>more text</p></div></button></body></html>": (True, True),
        # fallback copy: its paragraphs do not count as removed content
        "<html><body><noscript><p>only text</p></noscript></body></html>": (False, False),
        "<html><body><noscript><p>Enable JS</p></noscript><aside><p>only text</p></aside></body></html>": (True, True),
        # enough text survives outside the paragraphs
        f"<html><body><div>{words}</div><aside><p>only text</p></aside></body></html>": (False, True),
    }
    for doc, expected in page_shapes.items():
        for focus, restored in zip(("balanced", "recall"), expected, strict=True):
            options.focus = focus
            assert (tree_cleaning(html.fromstring(doc), options).find(".//p") is not None) is restored, (doc, focus)
    options.focus = "recall"
    # a later paragraph survives: nothing to undo
    doc = "<html><body><aside><p>only text</p></aside><p>kept</p></body></html>"
    assert tree_cleaning(html.fromstring(doc), options).find(".//aside") is None
    # a user-added "p" deletes the paragraphs themselves
    monkeypatch.setattr(trafilatura.htmlprocessing, "MANUALLY_CLEANED", ["p"])
    doc = "<html><body><div><p>only text</p></div></body></html>"
    assert tree_cleaning(html.fromstring(doc), options).find(".//p") is not None


def test_tree_cleaning_undo_without_tables():
    "Outside recall, the restored copy keeps the cell paragraphs but not the table markup."
    doc = "<html><body><table><tr><td><p>cell one</p></td><td><p>cell two</p></td></tr></table></body></html>"
    for focus, kept in (("balanced", 0), ("precision", 0), ("recall", 1)):
        options = core.Extractor(tables=False, precision=focus == "precision", recall=focus == "recall")
        cleaned = tree_cleaning(html.fromstring(doc), options)
        assert len(cleaned.findall(".//p")) == 2, focus
        assert len(cleaned.findall(".//table")) == kept, focus


def test_tree_cleaning_same_tag_after_nested(options):
    "A nested same-tag element must not end the deletion walk before later matches."
    doc = "<html><body><div><aside>one<aside>inner</aside></aside>tail1<p>text</p><aside>two</aside>tail2</div></body></html>"
    cleaned = tree_cleaning(html.fromstring(doc), options)
    assert cleaned.find(".//aside") is None
    assert "".join(cleaned.itertext()) == "tail1texttail2"


@pytest.mark.parametrize(
    ("page", "expected", "unexpected"),
    [
        (
            (
                '<!doctype html><html lang="de"><body class="cms-page-view page-layout-1column">'
                '<div class="page-wrapper"><header class="page-header"><div class="header content">'
                '<span data-action="toggle-nav" class="action nav-toggle"><span>Navigation umschalten</span></span>'
                '<div data-block="minicart" class="minicart-wrapper">'
                '<script>window.checkout = {"shoppingCartUrl":"https:\\/\\/shop.example\\/checkout\\/cart\\/",'
                '"baseUrl":"https:\\/\\/shop.example\\/","storeId":"1","autocomplete":"off",'
                '"captcha":{"user_login":{"isRequired":false,"timestamp":1796992609}}};</script>'
                "<style>.hidden-banner { display: none; }</style>"
                "</div></div></header>"
                '<footer class="page-footer"><div class="footer content">'
                "<p>Erhalten Sie regelmässig Informationen zu unseren Produkten.</p>"
                "</div></footer></div></body></html>"
            ),
            (),
            ("window.checkout", "display: none"),
        ),
        (
            (
                "<html><body><aside><p>Main article body paragraph here.</p>"
                "<script>var token = 42;</script><style>.x{color:red}</style></aside></body></html>"
            ),
            ("Main article body paragraph here.",),
            ("var token", "color:red"),
        ),
    ],
)
def test_extract_undo_drops_script_style(page, expected, unexpected):
    "Undoing over-aggressive cleaning recovers prose without restoring <script> or <style> text (#1231)."
    out = extract(page, favor_recall=True) or ""
    for text in expected:
        assert text in out
    for text in unexpected:
        assert text not in out


def test_convert_tags_links_off_keeps_contained_links(options):
    "Without links, only links inside div, li, p (or tables) stay as ref, the tree root does not count."
    doc = "<div><a>root</a><span><a>loose</a></span><p><a>para</a></p><table><tr><td><a>cell</a></td></tr></table></div>"
    options.links, options.tables = False, True
    converted = convert_tags(html.fromstring(doc), options)
    assert [ref.text for ref in converted.iter("ref")] == ["para", "cell"]
    options.tables = False
    converted = convert_tags(html.fromstring(doc), options)
    assert [ref.text for ref in converted.iter("ref")] == ["para"]


@pytest.mark.parametrize(
    "ref",
    [
        "&#1;",
        "&#8;",
        "&#11;",
        "&#12;",
        "&#31;",
        "&#001;",
        "&#x1;",
        "&#X1F;",
        "&#x0001;",
        "&#65534;",
        "&#65535;",
        "&#xFFFE;",
        "&#xffff;",
        "&#1",
    ],
)
def test_invalid_charref_does_not_discard_document(ref):
    "regression #1009: a numeric reference to an XML-illegal character used to make extract() return None"
    text = "Some article text. " * 30
    page = f"<html><body><article><p>{text}{ref}</p></article></body></html>"
    for output_format in ("txt", "xml", "json", "markdown"):
        result = extract(page, output_format=output_format)
        assert result is not None
        assert "Some article text." in result


def test_invalid_charref_pattern():
    "Only references to the characters INVALID_XML_CHARS strips are matched, in any spelling."
    for codepoint in range(0x10020):
        if 0xD800 <= codepoint < 0xE000:
            continue
        expected = INVALID_XML_CHARS.fullmatch(chr(codepoint)) is not None
        for template in ("&#{0};", "&#{0:07d};", "&#x{0:x};", "&#x{0:X};", "&#x{0:07x};", "&#{0}", "&#x{0:x}"):
            reference = template.format(codepoint)
            assert (INVALID_XML_CHARREFS.sub("", reference) == "") is expected, reference
    # valid references and following text are left alone
    assert (
        INVALID_XML_CHARREFS.sub("", "&#9;&#10;&#13;&#32;&#039;&#x1F600;&#123;&#x10000;&#xFFFF0;&#1x")
        == "&#9;&#10;&#13;&#32;&#039;&#x1F600;&#123;&#x10000;&#xFFFF0;x"
    )


def test_double_encoded_form_feed_does_not_crash_xmltotxt_or_extract():
    body = etree.Element("body")
    p = etree.SubElement(body, "p")
    p.text = "Page 1 &#12; Page 2"
    assert xml.xmltotxt(body, False) == "Page 1  Page 2"
    text = "Some article text. " * 25
    page = f"<html><body><article><p>{text}&amp;#12; more text.</p></article></body></html>"
    for output_format in ("txt", "markdown", "json", "csv"):
        result = extract(page, output_format=output_format)
        assert result is not None
        assert "more text." in result


_TREE_FILLER = "Filler text. " * 30


def _tree_page(body):
    return f"<html><body><article><p>{_TREE_FILLER}</p>{body}</article></body></html>"


@pytest.mark.parametrize(
    "body",
    [
        "<p>Start of the text. End of the text.</p>",
        "<p>Start of the text. <!-- note --> End of the text.</p>",
        "<p>Start of the text. <?php echo 1; ?> End of the text.</p>",
        "<h2>Title <!-- draft --> here</h2><p>Text.</p>",
        "<ul><li>Item <!-- note --> one</li><li>Item two</li></ul>",
        "<blockquote>Quoted <!-- note --> words.</blockquote>",
        "<p>Some text.\x0b</p>",
        "<p><b>Some</b> te\x0bxt.</p>",
        "<p>Some\x0b text.</p><p>More￾ text.</p>",
        "<pre><code>a = 1\x0b</code></pre>",
    ],
)
def test_tree_input_matches_string_input(body):
    "A parsed tree gives the result of the same document as a string, and is left untouched (#1144)."
    page = _tree_page(body)
    tree = html.fromstring(page)
    before = etree.tostring(tree)
    expected = extract(page)
    assert expected is not None
    assert extract(tree) == expected
    assert bare_extraction(tree).text == bare_extraction(page).text
    assert etree.tostring(tree) == before


@pytest.mark.parametrize(
    "body", ["<p>Some text.\x0b</p>", "<p>Some <!-- note --> text.</p>", "<p>Some <?php echo 1; ?>text.</p>"]
)
def test_tree_input_baseline(body):
    "html2txt() and baseline() accept the tree of a document with comments and control characters (#1144)."
    page = _tree_page(body)
    tree = html.fromstring(page)
    before = etree.tostring(tree)
    assert html2txt(tree) == html2txt(page)
    assert baseline(tree)[1] == baseline(page)[1]
    assert etree.tostring(tree) == before


ADV_STORY = "".join(
    f"<p>The council confirmed on Saturday that the new bridge will open to traffic next month. Paragraph {n} of the "
    "story says more about the bridge works.</p>"
    for n in range(6)
)


@pytest.mark.parametrize(
    "page,ad_kept",
    [
        # an ad slot whose class is "adv"
        (
            f'<article>{ADV_STORY}<div class="adv"><p>Buy our garden tools today at the best price in town</p></div></article>',
            False,
        ),
        (
            f'<article>{ADV_STORY}<div class="adv adv-leaderboard"><p>Buy our garden tools today at the best price in town</p></div></article>',
            False,
        ),
        # other classes starting with the same letters are no ad slots
        (
            f'<article>{ADV_STORY}<div class="advice"><p>Buy our garden tools today at the best price in town</p></div></article>',
            True,
        ),
        (
            f'<article><div class="advert-placement">{ADV_STORY}<p>Buy our garden tools today at the best price in town</p></div></article>',
            True,
        ),
    ],
    ids=["adv", "adv-and-more", "advice", "advert-placement"],
)
def test_ad_slot_named_adv(page, ad_kept, fast):
    "An element whose class is the bare token adv is an ad slot."
    text = extract(f"<html><body>{page}</body></html>", fast=fast)
    assert "Paragraph 5 of the story" in text
    assert ("garden tools" in text) is ad_kept


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({}, id="default"),
        pytest.param({"favor_recall": True}, id="recall"),
    ],
)
@pytest.mark.parametrize(
    "banner_cls",
    # also if another class stands for content
    ["cmplz-cookiebanner", "onetrust-banner-sdk", "cookie-notice", "cookie-notice content"],
)
def test_readability_fallback_prunes_cookie_banner(banner_cls, kwargs):
    "The readability fallback drops cookie/consent banners (#1228)."
    banner = (
        "To provide the best experiences, we use technologies like cookies to store and/or "
        "access device information. Consenting to these technologies will allow us to process "
        "data such as browsing behavior or unique IDs on this site. Not consenting or "
        "withdrawing consent may adversely affect certain features and functions."
    )
    links = "".join(f'<li><a href="/s{i}">Headline {i} about the city council budget vote</a></li>' for i in range(30))
    doc = f'<html><body><ul>{links}</ul><div class="{banner_cls}"><div>{banner}</div></div></body></html>'
    assert "Consenting to these technologies" not in (extract(doc, **kwargs) or "")


def test_ad_slot_named_adv_in_a_short_story(fast):
    "A short story keeps the labels of its adv slot otherwise (regional radio sites: chillifm.com.au, wavefm.com.au)."
    ad = (
        '<div data-space="article" class="adv adv-content t-center">'
        '<div class="code-block-label">Article continues after this ad</div><div id="gam-cn1"></div>'
        '<div class="code-block-label">Advertisement</div></div>'
    )
    story = (
        "<p>A 42 year old from Tarleton near Devonport has been charged with murder, after the victim of an alleged "
        "assault at a Railton property died at the Royal Hobart Hospital.</p><p>It is alleged authorities were called "
        "to a Railton home at 8.30am on Wednesday morning after reports a man had been assaulted.</p><p>The 42 year old "
        "man was originally charged with committing an unlawful act intended to cause bodily harm, that charge upgraded "
        "to murder.</p>"
    )
    end = "<p>He fronted the Devonport Magistrates Court on Thursday night.</p>"
    page = f'<html><body><div class="column news-article-content">{story}{ad}{end}</div></body></html>'
    text = extract(page, fast=fast)
    assert "Magistrates Court" in text
    assert "Article continues after this ad" not in text
    assert "Advertisement" not in text


@pytest.mark.parametrize(
    "rules,tag,attrs,expected",
    [
        # exact values, not substrings
        ("BODY_XPATH", "div", 'class="post"', True),
        ("BODY_XPATH", "div", 'class="entry"', True),
        ("BODY_XPATH", "div", 'class="posts"', False),
        ("BODY_XPATH", "div", 'class="cell"', False),
        ("BODY_XPATH", "div", 'id="story"', True),
        ("BODY_XPATH", "div", 'id="story-2"', False),
        ("BODY_XPATH", "div", 'class="My-Page-Content"', False),
        ("BODY_XPATH", "div", 'itemprop="articleBody"', True),
        ("BODY_XPATH", "section", 'role="article"', True),
        ("BODY_XPATH", "span", 'class="post"', False),
        # <main> and role=main, not a menu whose id or class starts with main
        ("BODY_XPATH", "main", "", True),
        ("BODY_XPATH", "div", 'role="main"', True),
        ("BODY_XPATH", "div", 'id="mainnav" class="main-menu"', False),
        ("COMMENTS_XPATH", "div", 'id="social-links"', False),
        # the attribute written first decides
        ("COMMENTS_XPATH", "list", 'id="comment-list" class="x"', True),
        ("COMMENTS_XPATH", "list", 'class="x" id="comment-list"', False),
        ("REMOVE_COMMENTS_XPATH", "div", 'id="disqus_thread"', True),
        ("REMOVE_COMMENTS_XPATH", "div", 'id="commentary"', False),
        ("REMOVE_COMMENTS_AND_LISTS_XPATH", "ol", 'id="comments"', True),
        ("REMOVE_COMMENTS_AND_LISTS_XPATH", "ol", 'id="disqus_thread"', True),
        ("REMOVE_COMMENTS_AND_LISTS_XPATH", "ol", 'id="disqus_thread" class="comments"', True),
        ("RAW_TREE_PRUNE_XPATH", "div", 'class="elementor-share-buttons--view"', True),
        ("RAW_TREE_PRUNE_XPATH", "div", 'id="elementor-share-buttons"', False),
        ("TEASER_DISCARD_XPATH", "p", 'class="bigTeaser"', True),
        ("DISCARD_IMAGE_ELEMENTS", "p", 'id="wp-caption"', True),
    ],
)
def test_attribute_rules(rules, tag, attrs, expected):
    "Elements selected by id, class and other attributes."
    assert _xpath_hits(getattr(xp, rules), attrs, tag) is expected


def test_comments_hint_covers_rules():
    "The rules only see what the hint finds: add new tokens here and to the hint."
    tokens = """comment Comment comments Comments comment-list commentlist comment-page comments-content article-comments
        post-comments comol disqus_thread dsq-comments""".split()
    root = etree.Element("body")
    for tag in ("div", "list", "section"):
        for token in tokens:
            etree.SubElement(root, tag, id=token)
            etree.SubElement(root, tag, {"class": f"{token} x"})
    found = xp.COMMENTS_HINT(root)
    matches = [rule(root) for rule in xp.COMMENTS_XPATH]
    assert all(matches)
    assert [rule(root, among=found) for rule in xp.COMMENTS_XPATH] == matches


@pytest.mark.parametrize("name", ["Cookie-Notice", "ONETRUST-banner"])
def test_consent_banner_any_case(name):
    "Consent banners are recognized in any case."
    assert html2txt(f'<html><body><p>Text</p><div class="{name}">We use cookies</div></body></html>') == "Text"


def test_consent_class_on_body():
    "A consent class on the body does not empty the readability fallback."
    paragraph = "A paragraph about the topic of the page, with commas, and long enough to count. " * 4
    tree = html.fromstring(f'<html><body class="cookie-notice"><div><p>{paragraph}</p><p>{paragraph}</p></div></body></html>')
    _, text = external.compare_extraction(tree, etree.Element("body"), "", core.Extractor())
    assert paragraph.strip() in text


def test_load_html_surrogate():
    "A lone surrogate does not cut the page off."
    assert "after" in trafilatura.utils.load_html("<html><body><p>before \ud83d after</p></body></html>").text_content()


@pytest.mark.parametrize(
    ("section_class", "kept"),
    [
        ("story-comments", False),
        ("entry-comments", False),
        ("ab-comments", False),
        # a state class names no comment section
        ("has-comments", True),
        ("no-comments", True),
    ],
)
def test_prefixed_comment_section_excluded(section_class, kept, fast):
    "A comment section with a prefixed class stays out of the text when comments are disabled."
    body = "".join(f"<p>Article paragraph {i} with enough real prose to be the main text of the page.</p>" for i in range(4))
    comments = "".join(
        f"<div><p>Reader comment number {i} that must stay out of the body when comments are excluded.</p></div>"
        for i in range(4)
    )
    doc = f"<html><body><article>{body}<section class='{section_class}'>{comments}</section></article></body></html>"
    result = extract(doc, output_format="txt", include_comments=False, fast=fast) or ""
    assert "Article paragraph 2" in result
    assert ("Reader comment number" in result) is kept


@pytest.mark.parametrize("include_comments", [False, True])
def test_prefixed_comments_class_outside_a_section_kept(include_comments):
    "A div or a list whose class ends in -comments can hold the main text or the comments themselves: it stays."
    posts = "".join(
        f"<div><p>Forum post number {i} with enough real prose to be the main text of this page.</p></div>" for i in range(4)
    )
    doc = f"<html><body><div class='columnContainer-comments'>{posts}</div></body></html>"
    assert "Forum post number 2" in (extract(doc, include_comments=include_comments) or "")
    body = "".join(f"<p>Article paragraph {i} with enough real prose to be the main text of the page.</p>" for i in range(4))
    comments = "".join(
        f"<li>Reader comment number {i} written below the article by one of its readers.</li>" for i in range(4)
    )
    doc = f"<html><body><article>{body}<ul class='mwpphu-comments'>{comments}</ul></article></body></html>"
    assert "Reader comment number 2" in (extract(doc, include_comments=include_comments) or "")
