# pylint:disable-msg=E0611,I1101
"""
Module bundling functions related to HTML and text processing,
content filtering and language detection.
"""

import logging
import re
import sys
import zlib
from collections.abc import Callable, Iterable, Iterator, Mapping
from copy import copy
from itertools import chain, islice
from typing import TYPE_CHECKING, Any, Literal, TypeAlias, cast
from unicodedata import normalize
from urllib.parse import urlsplit

# response compression
try:
    import brotli

    # output_buffer_limit (brotli >= 1.2) is the only way to bound the output:
    # process() otherwise returns the whole expansion, which voids the bomb cap
    try:
        brotli.Decompressor().process(b"", output_buffer_limit=1)
        HAS_BROTLI = True
    except Exception:  # pragma: no cover
        HAS_BROTLI = False
except ImportError:
    HAS_BROTLI = False

# zstd: stdlib from 3.14 on, official backport before
try:
    if sys.version_info >= (3, 14):
        from compression import zstd  # pragma: no cover
    else:
        from backports import zstd  # type: ignore[no-redef]

    HAS_ZSTD = True
except ImportError:
    HAS_ZSTD = False

# language detection
try:
    import py3langid

    LANGID_FLAG = True
except ImportError:
    LANGID_FLAG = False

# CChardet is faster and can be more accurate
try:
    from cchardet import detect as cchardet_detect
except ImportError:
    cchardet_detect = None  # type: ignore[assignment]

from charset_normalizer import from_bytes
from courlan import fix_relative_urls
from lxml.etree import Comment, ElementDefaultClassLookup, ProcessingInstruction, XPath, _Element, strip_tags, tostring
from lxml.html import HtmlComment, HtmlElement, HtmlEntity, HTMLParser, HtmlProcessingInstruction, fromstring

# response types
from urllib3.response import HTTPResponse

if TYPE_CHECKING:  # pragma: no cover
    from typing import ParamSpec, Protocol, TypeVar

    from .settings import Document, Extractor

    _P = ParamSpec("_P")
    _R = TypeVar("_R")
    _R_co = TypeVar("_R_co", covariant=True)

    class _CachedFunction(Protocol[_P, _R_co]):
        "Function wrapped by lru_cache, keeping its signature for type checkers."

        def __call__(self, *args: _P.args, **kwargs: _P.kwargs) -> _R_co: ...

        def cache_clear(self) -> None: ...

    # functools.lru_cache hides the signature of the decorated function
    def lru_cache(maxsize: int | None = 128, typed: bool = False) -> Callable[[Callable[_P, _R]], _CachedFunction[_P, _R]]: ...
else:
    from functools import lru_cache


class Response:
    "Store information gathered in a HTTP response object."

    __slots__ = ["data", "headers", "html", "status", "url"]

    def __init__(self, data: bytes, status: int, url: str) -> None:
        self.data = data
        self.headers: dict[str, str] | None = None
        self.html: str | None = None
        self.status = status
        self.url = url

    def __bool__(self) -> bool:
        return self.data is not None

    def __repr__(self) -> str:
        return self.html or decode_file(self.data)

    def store_headers(self, headerdict: Mapping[str, str]) -> None:
        "Store response headers with lowercase names."
        self.headers = {k.lower(): v for k, v in headerdict.items()}

    def decode_data(self, decode: bool, max_size: int | None = None) -> None:
        "Decode the bytestring in data and store a string in html."
        if decode and self.data:
            self.html = decode_file(self.data, max_size)

    def as_dict(self) -> dict[str, Any]:
        "Convert the response object to a dictionary."
        # heterogeneous value types (bytes, int, dict, str, None)
        return {attr: getattr(self, attr) for attr in self.__slots__}


# accepted input for HTML loading
HtmlInput: TypeAlias = HtmlElement | HTTPResponse | Response | bytes | str

LOGGER = logging.getLogger(__name__)

UNICODE_ALIASES = {"utf-8", "utf_8"}

DOCTYPE_TAG = re.compile("^< ?! ?DOCTYPE[^>]*/[^<>]*>", re.IGNORECASE)
FAULTY_HTML = re.compile(r"(<html.*?)\s*/>", re.IGNORECASE)
HTML_STRIP_TAGS = re.compile(r"(<!--.*?-->|<[^>]*>)")
# control characters
_INVALID_XML_BYTES = bytes(range(9)) + b"\x0b\x0c" + bytes(range(14, 32))
_INVALID_XML_NONASCII = "\ufffe\uffff"
INVALID_XML_CHARS = re.compile(f"[{re.escape(_INVALID_XML_BYTES.decode() + _INVALID_XML_NONASCII)}]")
# numeric character references to the same characters (&#1;, &#x1F;, &#65535;...), which libxml2
# decodes and lxml then refuses to store; the closing semicolon is optional for libxml2
INVALID_XML_CHARREFS = re.compile(
    r"&#(?:0*(?:[0-8]|1[124-9]|2[0-9]|3[01]|6553[45])(?![0-9])"
    r"|[xX]0*(?:[0-8bBcCeEfF]|1[0-9a-fA-F]|[fF]{3}[eEfF])(?![0-9a-fA-F]));?"
)
_INVALID_XML_CHARREFS_BYTES = re.compile(INVALID_XML_CHARREFS.pattern.encode())


# note: htmldate could use HTML comments
# huge_tree=True, remove_blank_text=True
def get_html_parser() -> HTMLParser:
    "Return a new HTML parser: a parser shared across threads makes concurrent extractions crash (#925)."
    parser = HTMLParser(collect_ids=False, default_doctype=False, encoding="utf-8", remove_comments=True, remove_pis=True)
    # one element class instead of the per-tag lxml.html lookup
    parser.set_element_class_lookup(
        ElementDefaultClassLookup(element=HtmlElement, comment=HtmlComment, pi=HtmlProcessingInstruction, entity=HtmlEntity)
    )
    return parser


URL_BLACKLIST_REGEX = re.compile(r"^https?://|/+$")

# Regex to check image file extensions
IMAGE_EXTENSION = re.compile(r"\.(?<=\S\.)(?i:avif|bmp|gif|hei[cf]|jpe?g|png|webp)\b")

# "ab" is a heading in TEI output
FORMATTING_PROTECTED = {"ab", "cell", "head", "hi", "item", "p", "quote", "ref", "td"}
SPACING_PROTECTED = {"code", "pre"}

# https://developer.mozilla.org/en-US/docs/Web/HTTP/Headers/Content-Language
TARGET_LANG_ATTRS = ('http-equiv="content-language"', 'property="og:locale"')

# Mostly filters for social media (text-level analog of the xpaths social/share tokens)
RE_FILTER = re.compile(
    r"\W*(Drucken|E-?Mail|Facebook|Flipboard|Google|Instagram|"
    "Linkedin|Mail|PDF|Pinterest|Pocket|Print|QQ|Reddit|Twitter|"
    "WeChat|WeiBo|Whatsapp|Xing|Mehr zum Thema:?|More on this.{,8}$)$",
    flags=re.IGNORECASE,
)
# link text > this fraction of total text = link farm (htmlprocessing.link_density_test)
LINK_FARM_RATIO = 0.9


def _capped(chunks: Iterable[bytes], max_size: int) -> bytes:
    "Accumulate decompressed chunks, rejecting payloads over max_size."
    out = bytearray()
    for chunk in chunks:
        out += chunk
        if len(out) > max_size:
            raise ValueError("decompressed content exceeds MAX_FILE_SIZE")
    return bytes(out)


# bgzip output needs ~320 members for 20MB
MAX_MEMBERS = 1000


def _bounded_members(raw: bytes, make_dec: Callable[[], Any], max_size: int) -> bytes:
    "Decompress a concatenated multi-member stream, rejecting output over max_size."
    out = bytearray()
    for _ in range(MAX_MEMBERS):
        dec = make_dec()
        # single capped call, no flush(): pending input must stay compressed or the cap is void
        out += dec.decompress(raw, max_size + 1 - len(out))
        # covers cap-truncated, oversized, and incomplete streams
        if len(out) > max_size or not dec.eof:
            raise ValueError("oversized or incomplete compressed stream")
        raw = dec.unused_data.lstrip(b"\0")  # NUL padding as gzip.decompress, copied each round
        if not raw:
            return bytes(out)
    raise ValueError("too many compressed members")


def _bounded_inflate(raw: bytes, max_size: int) -> bytes:
    "Decompress a single zlib/deflate stream, ignoring trailing bytes as zlib.decompress does."
    dec = zlib.decompressobj(zlib.MAX_WBITS)
    out = dec.decompress(raw, max_size + 1)
    if len(out) > max_size or not dec.eof:
        raise ValueError("oversized or incomplete compressed stream")
    return out


def _bounded_unbrotli(raw: bytes, max_size: int) -> bytes:
    "Decompress a brotli stream, output-capped at max_size."
    dec = brotli.Decompressor()
    out: bytes = dec.process(raw, output_buffer_limit=max_size + 1)
    # is_finished(): non-brotli input can yield b"" without raising
    if len(out) > max_size or not dec.is_finished():
        raise ValueError("oversized or incomplete compressed stream")
    return out


def handle_compressed_file(filecontent: bytes, max_size: int | None = None) -> bytes:
    """
    Don't trust response headers and try to decompress a binary string
    with a cascade of installed packages, capped at max_size (the configured
    MAX_FILE_SIZE by default) to guard against decompression bombs.
    Use magic numbers when available.
    """
    if not isinstance(filecontent, bytes):
        return filecontent

    if max_size is None:
        # deferred: circular import (settings imports utils)
        from .settings import DEFAULT_CONFIG  # noqa: PLC0415

        max_size = DEFAULT_CONFIG.getint("DEFAULT", "MAX_FILE_SIZE")

    # magic-numbered formats are terminal: failure means a corrupt file, not another format
    # source: https://stackoverflow.com/questions/3703276/how-to-tell-if-a-file-is-gzip-compressed
    if filecontent[:3] == b"\x1f\x8b\x08":
        try:
            return _bounded_members(filecontent, lambda: zlib.decompressobj(31), max_size)  # 31 = gzip header
        except (zlib.error, ValueError):
            LOGGER.warning("invalid or oversized GZ file")
    elif HAS_ZSTD and filecontent[:4] == b"\x28\xb5\x2f\xfd":
        try:
            return _bounded_members(filecontent, zstd.ZstdDecompressor, max_size)
        except (zstd.ZstdError, ValueError):
            LOGGER.warning("invalid or oversized ZSTD file")
    # no magic numbers: try brotli, then zlib/deflate speculatively
    else:
        if HAS_BROTLI:
            try:
                return _bounded_unbrotli(filecontent, max_size)
            except (brotli.error, ValueError):
                pass
        # single stream: multi-member concatenation is a gzip/zstd property, not a deflate one
        try:
            return _bounded_inflate(filecontent, max_size)
        except (zlib.error, ValueError):
            pass

    # return content unchanged if decompression failed
    return filecontent


def detect_encoding(bytesobject: bytes) -> list[str]:
    """ "Read all input or first chunk and return a list of encodings"""
    # alternatives: https://github.com/scrapy/w3lib/blob/master/w3lib/encoding.py
    # unicode-test
    try:
        bytesobject.decode("UTF-8")
        return ["utf-8"]
    except UnicodeDecodeError:
        pass
    guesses = []
    # additional module
    if cchardet_detect is not None:
        cchardet_guess = cchardet_detect(bytesobject)["encoding"]
        if cchardet_guess is not None:
            guesses.append(cchardet_guess.lower())
    # try charset_normalizer on first part, fallback on full document
    if len(bytesobject) < 10000:
        detection_results = from_bytes(bytesobject)
    else:
        detection_results = from_bytes(bytesobject[:5000] + bytesobject[-5000:]) or from_bytes(bytesobject)
    # return alternatives
    guesses.extend(r.encoding for r in detection_results)
    # it cannot be utf-8 (tested above)
    return [g for g in guesses if g not in UNICODE_ALIASES]


def decode_file(filecontent: bytes | str, max_size: int | None = None) -> str:
    """Decompress the bytestring if necessary, guess its encoding and
    decode to a Unicode string, resorting to destructive conversion otherwise.

    Args:
        filecontent: Bytes or string to decode, strings are returned as they are.
        max_size: Maximum size of decompressed input in bytes, MAX_FILE_SIZE by default.
    """
    if isinstance(filecontent, str):
        return filecontent

    filecontent = handle_compressed_file(filecontent, max_size)
    # fast path: valid UTF-8 (avoid decoding twice via detect_encoding)
    try:
        return filecontent.decode("utf-8")
    except UnicodeDecodeError:
        return _decode_guessed(filecontent)


def _decode_guessed(filecontent: bytes) -> str:
    "Decode a bytestring that is not valid UTF-8."
    for guessed_encoding in detect_encoding(filecontent):
        try:
            return filecontent.decode(guessed_encoding)
        except (LookupError, UnicodeDecodeError):  # noqa: PERF203 -- VISCII: lookup
            LOGGER.warning("wrong encoding detected: %s", guessed_encoding)

    # destructive fallback if nothing else succeeded
    return str(filecontent, encoding="utf-8", errors="replace")


def is_dubious_html(beginning: str) -> bool:
    "Assess if the object is proper HTML (awith a corresponding tag or declaration)."
    return "html" not in beginning


def repair_faulty_html(htmlstring: str, beginning: str, data: bytes | None = None) -> str:
    "Repair faulty HTML strings for libxml2, `data` is the same string in UTF-8."
    data = data or htmlstring.encode("utf8", "surrogatepass")
    if len(data.translate(None, _INVALID_XML_BYTES)) != len(data) or any(c in htmlstring for c in _INVALID_XML_NONASCII):
        htmlstring = INVALID_XML_CHARS.sub("", htmlstring)
        data = htmlstring.encode("utf8", "surrogatepass")
    if _INVALID_XML_CHARREFS_BYTES.search(data):
        htmlstring = INVALID_XML_CHARREFS.sub("", htmlstring)
    # libxml2/LXML issue: https://bugs.launchpad.net/lxml/+bug/1955915
    if "doctype" in beginning:
        end = htmlstring.find("\n")
        if end < 0 or DOCTYPE_TAG.match(htmlstring, 0, end):
            firstline, _, rest = htmlstring.partition("\n")
            htmlstring = DOCTYPE_TAG.sub("", firstline, count=1) + "\n" + rest
    # self-closing <html/> in the first lines
    for line in htmlstring[:4096].splitlines()[:4]:
        if "<html" in line and line.endswith("/>"):
            htmlstring = FAULTY_HTML.sub(r"\1>", htmlstring, count=1)
            break
    return htmlstring


def fromstring_bytes(htmlobject: str | bytes) -> HtmlElement | None:
    "Try to pass bytes to LXML parser."
    try:
        data = htmlobject.encode("utf8", "surrogatepass") if isinstance(htmlobject, str) else htmlobject
        return fromstring(data, parser=get_html_parser())
    except Exception as err:
        LOGGER.error("lxml parser bytestring %s", err)
    return None


# elements that legitimately live in <head>: HTML metadata content and the
# containers a parser may leave there; any other element child of <head> is
# flow content that belongs in <body>
HEAD_CONTENT_TAGS = {"base", "link", "meta", "noscript", "script", "style", "template", "title"}
HEAD_METADATA_TAGS = {"base", "title"}


def _is_head_metadata_element(child: HtmlElement) -> bool:
    """Return whether a direct child of <body> belongs in <head> metadata."""
    if not isinstance(child.tag, str) or "itemprop" in child.attrib:
        return False
    if child.tag == "link":
        return child.get("rel") in ("canonical", "alternate")
    return child.tag in HEAD_METADATA_TAGS or (child.tag == "meta" and child.get("content") is not None)


def _restore_head_metadata(tree: HtmlElement) -> None:
    """Move head metadata stranded in <body> back into <head>.

    Void or flow elements (e.g. an early tracking pixel or <span> inside
    <head>) close <head> in HTML parsing so subsequent <title>, <base>,
    <meta content=...>, and canonical/alternate <link> tags land as direct
    children of <body>. Move them back to <head> in document order, leaving
    any tail text in <body> and skipping microdata elements with itemprop.
    """
    body = tree.find("body")
    if body is None:
        return
    moved = [child for child in body if _is_head_metadata_element(child)]
    if not moved:
        return
    head = tree.find("head")
    if head is None:
        head = tree.makeelement("head")
        tree.insert(0, head)
    for child in moved:
        if child.tail:
            prev = child.getprevious()
            if prev is not None:
                prev.tail = (prev.tail or "") + child.tail
            else:
                body.text = (body.text or "") + child.tail
            child.tail = None
        head.append(child)


def _relocate_head_content(tree: HtmlElement) -> None:
    """Move flow content mis-nested in <head> to the front of <body>.

    libxml2 keeps the implied head open across HTML5 semantic sectioning
    elements (main, header, article, ...), so a document omitting the
    explicit <head> tag can parse with its article inside <head> -- which
    tree_cleaning then deletes wholesale. Element children of <head> that
    are not head content move, in document order and with their subtrees
    and tails, to the front of <body> (created if absent). Text that
    libxml2 2.14+ makes the body's leading text followed those elements
    in the source, so it goes after them.
    """
    head = tree.find("head")
    if head is None:
        return
    moved = [child for child in head if isinstance(child.tag, str) and child.tag not in HEAD_CONTENT_TAGS]
    if not moved:
        return
    body = tree.find("body")
    if body is None:
        body = tree.makeelement("body")
        tree.append(body)
    if body.text:
        moved[-1].tail = (moved[-1].tail or "") + body.text
        body.text = None
    for index, child in enumerate(moved):
        body.insert(index, child)


def load_html(htmlobject: HtmlInput, max_size: int | None = None) -> HtmlElement | None:
    """Load object given as input and validate its type
    (accepted: lxml.html tree, trafilatura/urllib3 response, bytestring and string).

    Expects a full document: without "html" in its first 50 characters, input that
    parses to fewer than two top-level elements is rejected, e.g. "<p>x</p>" or
    "<div><p>x</p></div>". Wrap fragments in "<html><body>...</body></html>" first.

    Parsed elements are plain HtmlElement objects, without lxml.html's form helpers
    (FormElement, InputElement...). Use lxml.html.fromstring() if they are needed.

    Args:
        htmlobject: Input to load.
        max_size: Maximum size of decompressed input in bytes, MAX_FILE_SIZE by default.
    """
    # use tree directly
    if isinstance(htmlobject, HtmlElement):
        return htmlobject
    # use trafilatura or urllib3 responses directly
    if isinstance(htmlobject, HTTPResponse) or hasattr(htmlobject, "data"):
        htmlobject = htmlobject.data
    # do not accept any other type after this point
    if not isinstance(htmlobject, (bytes, str)):
        raise TypeError("incompatible input type", type(htmlobject))
    # start processing
    # try to guess encoding and decode file: if None then keep original
    data = None
    if isinstance(htmlobject, bytes):
        data = handle_compressed_file(htmlobject, max_size)
        try:
            htmlobject = data.decode("utf-8")
        except UnicodeDecodeError:
            htmlobject, data = _decode_guessed(data), None
    # sanity checks
    beginning = htmlobject[:50].lower()
    check_flag = is_dubious_html(beginning)
    # repair first
    repaired = repair_faulty_html(htmlobject, beginning, data)
    # UTF-8 input without repairs is parsed as it is
    tree = fromstring_bytes(data if data and repaired == htmlobject else repaired)
    # rejection test: is it (well-formed) HTML at all?
    # log parsing errors
    if tree is not None and check_flag is True and len(tree) < 2:
        LOGGER.error("parsed tree length: %s, wrong data type or not valid HTML", len(tree))
        tree = None
    # content before <html> (e.g. PHP warnings) parses as a fragment: restore the page
    if tree is not None:
        parent = tree.getparent()
        if parent is not None and parent.tag == "html":
            tree.tag = "body"
            tree = parent
    # repair a mis-nested implied head (flow content parsed into <head>)
    # and restore head metadata stranded in <body> after an early head closure
    if tree is not None:
        _relocate_head_content(tree)
        _restore_head_metadata(tree)
    return tree


def copy_clean_tree(tree: HtmlElement) -> HtmlElement:
    """Copy a tree given by the caller and clean it like load_html() does for a string:
    comments, processing instructions and invalid XML characters are removed (#1144)."""
    tree = copy(tree)
    strip_tags(tree, Comment, ProcessingInstruction)  # tails are kept
    # one check on the whole text, the characters are rare
    if INVALID_XML_CHARS.search(tree.text_content()):
        for elem in tree.iter():
            if elem.text:
                elem.text = INVALID_XML_CHARS.sub("", elem.text)
            if elem.tail:
                elem.tail = INVALID_XML_CHARS.sub("", elem.tail)
    return tree


def safe_relative_url(baseurl: str, url: str) -> str:
    "Resolve a link against the base URL, empty string if malformed."
    try:
        return fix_relative_urls(baseurl, url)
    except ValueError:
        return ""


def document_base_url(tree: HtmlElement, url: str | None) -> str | None:
    "URL to resolve relative links against: the first <base href> joined with the page URL, else the page URL."
    for elem in tree.iter("base"):
        href = elem.get("href")
        if href is not None:
            base = safe_relative_url(url, href.strip()) if url else href.strip()
            parts = urlsplit(base)
            return base if parts.scheme in ("http", "https") and parts.netloc else url
    return url


# zero-width non-joiner and joiner: needed for Persian, Urdu and Indic
# spelling and emoji sequences, although str.isprintable() rejects them
ZERO_WIDTH_JOINERS = "\u200c\u200d"
ZERO_WIDTH_TABLE = str.maketrans("", "", ZERO_WIDTH_JOINERS)


@lru_cache(maxsize=2**14)  # sys.maxunicode = 1114111
def return_printables_and_spaces(char: str) -> str:
    "Return a character if it belongs to certain classes"
    return char if char.isprintable() or char.isspace() or char in ZERO_WIDTH_JOINERS else ""


def remove_control_characters(string: str) -> str:
    """Prevent non-printable and XML invalid character errors"""
    # in case most strings are already clean
    if string.isprintable() or "".join(string.split()).isprintable():
        return string
    return "".join(map(return_printables_and_spaces, string))


def normalize_unicode(string: str, unicodeform: Literal["NFC", "NFD", "NFKC", "NFKD"] = "NFC") -> str:
    "Normalize the given string to the specified unicode format."
    return normalize(unicodeform, string)


@lru_cache(maxsize=1024)
def line_processing(line: str, preserve_space: bool = False, trailing_space: bool = False) -> str | None:
    """Remove HTML space entities, then discard incompatible unicode
    and invalid XML characters on line level"""
    # spacing HTML entities: https://www.w3.org/MarkUp/html-spec/html-spec_13.html
    # unique code spaces
    cleaned = remove_control_characters(line.replace("&#13;", "\r").replace("&#10;", "\n").replace("&nbsp;", "\u00a0"))
    new_line: str | None = cleaned
    if not preserve_space:
        # normalize space characters (including newlines and Unicode spaces)
        new_line = trim(cleaned)
        # prune empty lines
        if not new_line:
            new_line = None
        elif trailing_space:
            space_before = " " if line[0].isspace() else ""
            space_after = " " if line[-1].isspace() else ""
            new_line = f"{space_before}{new_line}{space_after}"
    # drop text made only of zero-width characters (invisible lines in TXT/XML)
    # (only checked when a joiner is present, to keep the common path fast)
    if new_line is not None and ("\u200c" in new_line or "\u200d" in new_line):
        if not new_line.translate(ZERO_WIDTH_TABLE).strip():
            new_line = None
    return new_line


def sanitize(text: str, preserve_space: bool = False, trailing_space: bool = False) -> str | None:
    """Convert text and discard incompatible and invalid characters.

    Args:
        text: Text to sanitize, processed line by line.
        preserve_space: Keep the spaces as they are instead of normalizing them.
        trailing_space: Process the text as a single line, keep a leading or trailing space if present.
    """
    # consider all text as a single line
    if trailing_space:
        return line_processing(text, preserve_space, True)
    # process line by line
    try:
        return "\n".join(filter(None, (line_processing(line, preserve_space) for line in text.splitlines()))).replace(
            "\u2424",
            "",
        )
    except AttributeError:
        return None


def is_preformatted(elem: _Element) -> bool:
    "Whether the element is a quote made from a <pre> that is not code, its layout matters."
    return elem.tag == "quote" and elem.get("rend") == "pre"


def sanitize_tree(tree: _Element) -> _Element:
    """Trims spaces, removes control characters and normalizes unicode"""
    for elem in tree.iter():
        parent = elem.getparent()
        parent_tag = parent.tag if parent is not None else ""

        # preserve space if the element or its parent is a specific tag, or if the element has text and children
        # the last part is relevant for item elements with ref inside for example
        preserve_space = (
            elem.tag in SPACING_PROTECTED
            or parent_tag in SPACING_PROTECTED
            or is_preformatted(elem)
            or (parent is not None and is_preformatted(parent))
        )
        trailing_space = elem.tag in FORMATTING_PROTECTED or parent_tag in FORMATTING_PROTECTED or preserve_space

        # remove invalid attributes (copy: pop() during iteration)
        for attribute in list(elem.attrib):
            if ":" in attribute:  # colon is reserved for namespaces in XML
                if not elem.attrib[attribute] or attribute.split(":", 1)[0] not in tree.nsmap:
                    elem.attrib.pop(attribute)

        if elem.text:
            elem.text = sanitize(elem.text, preserve_space, trailing_space)
        if elem.tail:
            elem.tail = sanitize(elem.tail, preserve_space, trailing_space)
    return tree


@lru_cache(maxsize=1024)
def trim(string: str) -> str:
    "Remove unnecessary spaces within a text string."
    try:
        return " ".join(string.split())
    except (AttributeError, TypeError):
        return ""


def text_of(elem: _Element) -> str:
    "Same as text_content() and faster on small elements."
    if len(elem) == 0:
        return elem.text or ""
    return tostring(elem, method="text", encoding="unicode", with_tail=False)


NORMALIZED_LENGTH = XPath("string-length(normalize-space())")


def text_bound(tree: HtmlElement, skipped: tuple[str, ...], growth: int = 0, limit: float = float("inf")) -> int:
    """Upper bound of the trimmed text length without the skipped tags, plus `growth` for each &, < and >,
    not counted if the length is over the limit anyway."""
    texts = [text_of(elem) for elem in tree.iterdescendants(*skipped) if next(elem.iterancestors(skipped), None) is None]
    length = int(NORMALIZED_LENGTH(tree)) - sum(len(" ".join(text.split())) for text in texts)
    if growth and length <= limit:
        length += growth * sum(map(tostring(tree, method="text", encoding="utf-8").count, (b"&", b"<", b">")))
        length -= growth * sum(text.count(char) for text in texts for char in "&<>")
    return length


def as_list(value: Any) -> list[Any]:
    "Normalize a JSON-like value that may be a single object, a list of them, or None."
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


PLACEHOLDER_IMAGES = ("blank", "dummy", "spacer", "placeholder", "pixel", "1x1", "transparent")


def image_src(element: _Element) -> str | None:
    """Image source of an element: lazy-loading attributes, src, the first data-src* attribute
    pointing to an image file, then the first image URL of a srcset attribute. A placeholder
    src (blank.gif, spacer.png...) is only used if nothing else is found."""
    placeholder = None
    for attr in ("data-src", "data-lazy-src", "data-original", "src"):
        src = element.get(attr, "").strip()
        if is_image_file(src):
            # the file name, not the path: "track-spacer.jpg" is a real image
            if attr == "src" and src.split("?")[0].rsplit("/", 1)[-1].lower().startswith(PLACEHOLDER_IMAGES):
                placeholder = src
                continue
            return src
    data_srcs = (v for a, v in element.attrib.items() if a.startswith("data-src") and "srcset" not in a)
    # data-srcset and srcset first, then variants such as data-srcset-webp
    srcset_attrs = ["data-srcset", "srcset"] + [
        a for a in element.attrib if "srcset" in a and a not in ("data-srcset", "srcset")
    ]
    # srcset URLs can contain commas (e.g. CDN paths), candidates are separated by whitespace
    srcsets = (url.rstrip(",") for attr in srcset_attrs for url in element.get(attr, "").split())
    return next((v for v in chain(data_srcs, srcsets) if is_image_file(v)), placeholder)


def is_image_file(imagesrc: str | None) -> bool:
    """Check if the observed string corresponds to a valid image extension.
    Use a length threshold and apply a regex on the content."""
    if imagesrc is None or len(imagesrc) > 8192:
        return False
    return bool(IMAGE_EXTENSION.search(imagesrc))


def make_chunks(iterable: Iterable[str], n: int) -> Iterator[tuple[str, ...]]:
    "Chunk data into smaller pieces."
    # 3.12+: https://docs.python.org/3/library/itertools.html#itertools.batched
    iterator = iter(iterable)
    while batch := tuple(islice(iterator, n)):
        yield batch


def is_acceptable_length(my_len: int, options: "Extractor", url: str | None = None) -> bool:
    "Check if the document length is within acceptable boundaries."
    url = url or options.url
    if my_len < options.min_file_size:
        LOGGER.error("too small/incorrect for URL %s", url)
        return False
    if my_len > options.max_file_size:
        LOGGER.error("too large: length %s for URL %s", my_len, url)
        return False
    return True


def check_html_lang(tree: HtmlElement, target_language: str, strict: bool = False) -> bool:
    """Check HTML meta-elements for language information and split
    the result in case there are several languages."""
    for attr in TARGET_LANG_ATTRS:
        elems = tree.findall(f".//meta[@{attr}][@content]")
        if elems:
            if any(target_language in declared_languages(elem.get("content", "")) for elem in elems):
                return True
            LOGGER.debug("%s lang attr failed", attr)
            return False

    # HTML lang attribute: sometimes a wrong indication
    if strict:
        elems = tree.xpath("//html[@lang]")
        if elems:
            if any(target_language in declared_languages(elem.get("lang", "")) for elem in elems):
                return True
            LOGGER.debug("HTML lang failed")
            return False

    LOGGER.debug("No relevant lang elements found")
    return True


def language_code(value: Any) -> str | None:
    "First ISO 639-1 code in a declared language such as 'en-US', 'fr_FR' or 'de, en', None for 'utf-8' or 'eng'."
    if not isinstance(value, str):
        return None
    for part in re.split(r"[\s,;]+", value):
        code = re.split(r"[-_]", part, maxsplit=1)[0].lower()
        if len(code) == 2 and code.isascii() and code.isalpha():
            return code
    return None


def declared_languages(value: str) -> set[str]:
    "Primary language subtags in a declaration such as 'de_DE, en_US', without the region subtags."
    return {re.split(r"[-_]", part, maxsplit=1)[0] for part in re.split(r"[\s,;]+", value.lower())}


def language_classifier(temp_text: str, temp_comments: str) -> str | None:
    """Run external component (if installed) for language identification"""
    if LANGID_FLAG is True:
        result, _ = py3langid.classify(temp_text) if len(temp_text) > len(temp_comments) else py3langid.classify(temp_comments)
        return cast("str", result)
    LOGGER.warning("Language detector not installed, skipping detection")  # pragma: no cover
    return None  # pragma: no cover


def detectable_languages() -> set[str] | None:
    """Return the language codes the language detector can output, None if it is not installed"""
    if LANGID_FLAG is True:
        return {lang for lang, _ in py3langid.rank("")}
    return None


def language_filter(temp_text: str, temp_comments: str, target_language: str, docmeta: "Document") -> tuple[bool, "Document"]:
    """Filter text based on language detection and store relevant information"""
    # todo: run and pass info along anyway?
    if target_language is not None:
        # more thorough: detection on actual text content, the markup value stays if there is none
        detected = language_classifier(temp_text, temp_comments)
        docmeta.language = detected or docmeta.language
        # the detector can never return this language, so do not filter (as documented)
        available = detectable_languages()
        if available is not None and target_language not in available:
            LOGGER.warning("target language not available in the detector, skipping filter: %s", target_language)
            return False, docmeta
        # filter on the detected language only, HTML tags don't always match the content (#224)
        if detected is not None and detected != target_language:
            LOGGER.warning("wrong language: %s %s", docmeta.language, docmeta.url)
            return True, docmeta
    return False, docmeta


def textfilter(element: _Element) -> bool:
    """Filter out unwanted text"""
    testtext = element.tail if element.text is None else element.text
    # to check: line len → continue if len(line) <= 5
    return not testtext or testtext.isspace() or any(map(RE_FILTER.match, testtext.splitlines()))


def text_chars_test(string: str | None) -> bool:
    """Determine if a string is only composed of spaces and/or control characters"""
    # zero-width joiners alone are invisible — treat like empty for TXT/XML pruning
    if string and ("\u200c" in string or "\u200d" in string):
        string = string.translate(ZERO_WIDTH_TABLE)
    return bool(string and not string.isspace())
