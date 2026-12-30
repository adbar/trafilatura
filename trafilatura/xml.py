# pylint:disable-msg=E0611,I1101
"""
All functions related to XML generation, processing and validation.
"""

import csv
import logging
import re
import unicodedata
from collections.abc import Iterator
from copy import deepcopy
from html import unescape
from html.entities import html5
from importlib.metadata import version
from io import StringIO
from json import dumps as json_dumps
from pathlib import Path

from lxml.etree import DTD, Element, SubElement, XMLParser, _Element, fromstring, tostring

from .settings import INLINE_CARRIED, INLINE_CONSUMING, INLINE_FORMATTABLE, Document, Extractor
from .utils import INVALID_XML_CHARS, is_preformatted, remove_control_characters, sanitize, sanitize_tree, text_chars_test

LOGGER = logging.getLogger(__name__)
PKG_VERSION = version("trafilatura")

# validation
TEI_SCHEMA = str(Path(__file__).parent / "data" / "tei_corpus.dtd")
TEI_VALID_TAGS = {
    "ab",
    "body",
    "cell",
    "code",
    "del",
    "div",
    "graphic",
    "head",
    "hi",
    "item",
    "lb",
    "list",
    "p",
    "quote",
    "ref",
    "row",
    "table",
}
TEI_VALID_ATTRS = {"rend", "rendition", "role", "target", "type", "url"}
TEI_DTD = None  # to be downloaded later if necessary
TEI_REMOVE_TAIL = {"ab", "p"}
TEI_DIV_SIBLINGS = {"p", "list", "table", "quote", "ab"}
BLOCK_ELEMS = TEI_DIV_SIBLINGS | {"cell", "div", "head", "item", "row"}  # not allowed inside hi or ref

NEWLINE_ELEMS = {"graphic", "head", "lb", "list", "p", "quote", "row", "table"}
SPECIAL_FORMATTING = {"code", "del", "head", "hi", "ref", "item", "cell"}
WITH_ATTRIBUTES = {"cell", "row", "del", "graphic", "head", "hi", "item", "list", "ref"}
# attributes set by Trafilatura itself, source attributes are dropped (#1158)
XML_VALID_ATTRS = {"alt", "rend", "role", "src", "target", "title"}
NESTING_WHITELIST = {"cell", "figure", "item", "note", "quote"}

META_ATTRIBUTES = [
    "title",
    "author",
    "url",
    "hostname",
    "description",
    "sitename",
    "date",
    "categories",
    "tags",
    "fingerprint",
    "id",
    "license",
    "language",
    "image",
    "pagetype",
    "filedate",
]

HI_FORMATTING = {"#b": "**", "#i": "*", "#t": "`"}
# no markdown syntax for these: inline HTML, as in the html output format.
# Pandoc-style "~x~" is not usable: GitHub renders it as strikethrough.
HI_HTML_TAGS = {"#sup": "sup", "#sub": "sub", "#u": "u"}
# HTML tags for the places where CommonMark reads these markers as literal text
MARKER_HTML_TAGS = {"**": "strong", "*": "i", "~~": "del"}
# adjacent sup/sub stay apart: they are often distinct footnote references
MERGEABLE_RENDS = {*HI_FORMATTING, "#u"}
HEADING_LEVELS = frozenset("123456")
# preceding characters that already separate content, so no extra space/newline is needed
SEPARATORS = frozenset((" ", "\n", "|", ""))

# CommonMark inline-syntax characters that are ambiguous wherever they appear in prose text:
# emphasis/strikethrough (*, _, ~), code spans (`), link/image brackets ([, ]) and
# autolinks/raw HTML (<). Unlike '#', '-', '+', '>' and '.'/')' after a digit run, these are
# risky mid-line too, not just at the start of a block (see _escape_block_start for those).
_INLINE_SPECIAL_CHARS = ("*", "_", "`", "~", "[", "]", "<")
# each entry matches that character preceded by any run of backslashes already in the source text
_INLINE_SPECIAL_RUN_RES = {ch: re.compile(r"\\*" + re.escape(ch)) for ch in _INLINE_SPECIAL_CHARS}

# a leading heading/blockquote/list marker, only meaningful at the very start of a block line
_HEADING_START_RE = re.compile(r"^( {0,3})(#{1,6})(?=[ \t]|$)")
_QUOTE_START_RE = re.compile(r"^( {0,3})(>)")
_BULLET_START_RE = re.compile(r"^( {0,3})([-+])(?=[ \t]|$)")
_ORDERED_START_RE = re.compile(r"^( {0,3})(\d{1,9})([.)])(?=[ \t]|$)")
_BLOCK_START_RES = (_HEADING_START_RE, _QUOTE_START_RE, _BULLET_START_RE, _ORDERED_START_RE)

# an unescaped '[' or ']', used as a safety net for text that never went through the tree-wide pass;
# code spans are matched first and kept as-is, since backslash escapes are literal inside them
_UNESCAPED_BRACKET_RE = re.compile(r"((?<![\\`])(`+)(?!`).+?(?<!`)\2(?!`))|(?<!\\)([\[\]])", re.DOTALL)

# block \[...\] and inline \(...\) math; only matched pairs are converted
_MATH_BLOCK_RE = re.compile(r"(?<!\S)\\\[(.+?)\\\]", re.DOTALL)
_MATH_INLINE_RE = re.compile(r"\\\((.+?)\\\)")
# formulas already in $ notation, recognized with Pandoc's tex_math_dollars rules so that dollar
# amounts stay prose: $$...$$, or $...$ on one line whose opening $ is followed by a non-space and
# whose closing $ is preceded by a non-space and not followed by a digit; \$ is never a delimiter.
# The closing $ is also not followed by a letter, "_", "(" or "{", so that shell variables such as
# $HOME/bin:$PATH or "$(pwd)" stay prose
_DOLLAR_MATH = r"(?<![\\$])\$\$[^$]+?\$\$|(?<![\\$])\$(?=[^\s$])[^$\n]*?(?<=[^\s\\])\$(?![\w({])"
# all of these spans, as a splitter: math is LaTeX, not CommonMark, so the inline-special
# escaping has to step over exactly the formulas, and nothing else (_convert_math leaves $ ones as is)
_MATH_SPAN_RE = re.compile(r"((?s:(?<!\S)\\\[.+?\\\])|\\\(.+?\\\)|" + _DOLLAR_MATH + ")")

# Require a complete entity: HTML's permissive decoding corrupts text such as '&region=us'.
_HTML_ENTITY_RE = re.compile(r"&(#(?:[0-9]+|[xX][0-9a-fA-F]+);|[A-Za-z][A-Za-z0-9]+;)")


# https://github.com/lxml/lxml/blob/master/src/lxml/html/__init__.py
def delete_element(element: _Element, keep_tail: bool = True) -> None:
    """
    Removes this element from the tree, including its children and
    text. The tail text is joined to the previous element or parent.
    """
    parent = element.getparent()
    if parent is None:
        return

    if keep_tail and element.tail:
        previous = element.getprevious()
        if previous is None:
            parent.text = (parent.text or "") + element.tail
        else:
            previous.tail = (previous.tail or "") + element.tail

    parent.remove(element)


def merge_with_parent(element: _Element, include_formatting: bool = False) -> None:
    """Merge element with its parent and convert formatting to markdown.
    Children are moved to the parent, blocks are flattened to text inside hi, p and ref."""
    parent = element.getparent()
    if parent is None:
        return

    # inline-consuming elements fold their children into the text, the others hand them over
    children = [] if _consumes_inline_children(element) else list(element)
    if children and parent.tag in ("hi", "p", "ref"):
        # no blocks inside inline elements or paragraphs: flatten them to text first
        while (block := next((c for c in element if c.tag in BLOCK_ELEMS), None)) is not None:
            merge_with_parent(block, include_formatting)
        children = list(element)

    full_text = replace_element_text(element, include_formatting)
    if element.tail is not None and not children:
        full_text += element.tail

    previous = element.getprevious()
    if previous is not None:
        # There is a previous node, append text to its tail
        previous.tail = f"{previous.tail} {full_text}" if previous.tail else full_text
    elif parent.text is not None:
        parent.text = f"{parent.text} {full_text}"
    else:
        parent.text = full_text

    if children:
        if element.tail is not None:
            children[-1].tail = (children[-1].tail or "") + element.tail
        for child in children:
            element.addprevious(child)
    parent.remove(element)


def separates_inline(element: _Element) -> bool:
    "Whether the element is a line break before inline content."
    nxt = element.getnext()
    return element.tag == "lb" and nxt is not None and nxt.tag in INLINE_CARRIED


def remove_empty_elements(tree: _Element) -> _Element:
    """Remove text elements without text."""
    # bottom-up: document order never revisits a parent that its own children just emptied
    for element in reversed(list(tree.iter("*"))):  # 'head', 'hi', 'item', 'p'
        if (
            len(element) == 0
            and text_chars_test(element.text) is False
            and text_chars_test(element.tail) is False
            and not keeps_empty(element)
        ):
            delete_element(element, keep_tail=False)
    return tree


def keeps_empty(element: _Element) -> bool:
    "Whether an empty element must stay."
    parent = element.getparent()
    return (
        parent is None
        or element.tag == "graphic"
        or parent.tag == "code"
        or separates_inline(element)
        or is_padding_cell(element)
    )


def is_padding_cell(element: _Element) -> bool:
    "Whether the element is an empty cell keeping the following values of its row in their columns (#633)."
    parent = element.getparent()
    return element.tag == "cell" and parent is not None and text_chars_test("".join(parent.itertext())) is True


def strip_double_tags(tree: _Element) -> _Element:
    "Prevent nested tags among a fixed list of tags."
    for elem in reversed(tree.xpath(".//head | .//code | .//p")):
        for subelem in elem.iterdescendants("code", "head", "p"):
            if subelem.tag == elem.tag and subelem.getparent().tag not in NESTING_WHITELIST:
                merge_with_parent(subelem)
    return tree


def build_json_output(docmeta: Document, with_metadata: bool = True) -> str:
    """Build JSON output based on extracted information"""
    if with_metadata:
        outputdict = {slot: getattr(docmeta, slot, None) for slot in docmeta.__slots__}
        outputdict.update(
            {
                "source": outputdict.pop("url"),
                "source-hostname": outputdict.pop("sitename"),
                "excerpt": outputdict.pop("description"),
                "categories": ";".join(outputdict.pop("categories") or []),
                "tags": ";".join(outputdict.pop("tags") or []),
                "text": xmltotxt(outputdict.pop("body"), include_formatting=False),
            }
        )
        commentsbody = outputdict.pop("commentsbody")
        del outputdict["raw_text"]
    else:
        outputdict = {"text": xmltotxt(docmeta.body, include_formatting=False)}
        commentsbody = docmeta.commentsbody

    outputdict["comments"] = xmltotxt(commentsbody, include_formatting=False)

    return json_dumps(outputdict, ensure_ascii=False)


def clean_attributes(tree: _Element) -> _Element:
    """Remove unnecessary attributes."""
    for elem in tree.iter("*"):
        if elem.tag in WITH_ATTRIBUTES:
            for attribute in [a for a in elem.attrib if a not in XML_VALID_ATTRS and (a, elem.tag) != ("start", "list")]:
                elem.attrib.pop(attribute)
            continue
        # keep the language hint of code blocks and the origin of preformatted text,
        # except in list items whose text is flattened during extraction
        keep = elem.tag == "code" or (is_preformatted(elem) and next(elem.iterancestors("item"), None) is None)
        rend = elem.get("rend") if keep else None
        elem.attrib.clear()
        if rend:
            elem.set("rend", rend)
    return tree


def build_xml_output(docmeta: Document) -> _Element:
    """Build XML output tree based on extracted information"""
    output = Element("doc")
    add_xml_meta(output, docmeta)
    docmeta.body.tag = "main"

    # clean XML tree
    output.append(clean_attributes(docmeta.body))
    docmeta.commentsbody.tag = "comments"
    output.append(clean_attributes(docmeta.commentsbody))

    return output


def control_xml_output(document: Document, options: Extractor) -> str:
    """Make sure the XML output is conform and valid if required"""
    strip_double_tags(document.body)
    remove_empty_elements(document.body)

    func = build_xml_output if options.format == "xml" else build_tei_output
    output_tree = func(document)

    output_tree = sanitize_tree(output_tree)
    # necessary for cleaning
    output_tree = fromstring(tostring(output_tree, encoding="unicode"), XMLParser(remove_blank_text=True))

    # validate
    if options.format == "xmltei" and options.tei_validation:
        LOGGER.debug("TEI validation result: %s %s", validate_tei(output_tree), options.source)

    return tostring(output_tree, pretty_print=True, encoding="unicode").strip()


def meta_items(docmeta: Document) -> Iterator[tuple[str, str]]:
    "Non-empty metadata fields as strings, lists joined with semicolons."
    for attribute in META_ATTRIBUTES:
        if value := getattr(docmeta, attribute, None):
            yield attribute, value if isinstance(value, str) else ";".join(value)


def add_xml_meta(output: _Element, docmeta: Document) -> None:
    """Add extracted metadata to the XML output tree"""
    for attribute, value in meta_items(docmeta):
        output.set(attribute, value)


def build_tei_output(docmeta: Document) -> _Element:
    """Build TEI-XML output tree based on extracted information"""
    return check_tei(write_teitree(docmeta), docmeta.url)


def check_tei(xmldoc: _Element, url: str | None) -> _Element:
    """Check if the resulting XML file is conform and scrub remaining tags"""
    # convert head tags
    for elem in xmldoc.iter("head"):
        elem.tag = "ab"
        elem.set("type", "header")
        parent = elem.getparent()
        if parent is None:
            continue
        if len(elem) > 0:
            new_elem = _tei_handle_complex_head(elem)
            parent.replace(elem, new_elem)
            elem = new_elem
        if parent.tag == "p":
            _move_element_one_level_up(elem)
    # convert <lb/> when child of <div> to <p>
    for elem in xmldoc.findall(".//text/body//div/lb"):
        if elem.tail and elem.tail.strip():
            elem.tag, elem.text, elem.tail = "p", elem.tail, None
    # merge elements that are not valid first, their text and children go to the parent
    for elem in xmldoc.findall(".//text/body//*"):
        if elem.tag not in TEI_VALID_TAGS:
            LOGGER.warning("not a TEI element, removing: %s %s", elem.tag, url)
            merge_with_parent(elem)
    for elem in xmldoc.findall(".//text/body//*"):
        if elem.tag in TEI_REMOVE_TAIL:
            _handle_unwanted_tails(elem)
        elif elem.tag == "div":
            _handle_text_content_of_div_nodes(elem)
            _wrap_unwanted_siblings_of_div(elem)
        elif elem.tag in TEI_DIV_SIBLINGS and getattr(elem.getparent(), "tag", None) == "div":
            _handle_unwanted_tails(elem)  # e.g. text left behind by a merged element
        elif elem.tag == "graphic" and "src" in elem.attrib:
            # TEI points to the image with url, src would be dropped below
            elem.set("url", elem.attrib.pop("src"))
        # check attributes
        if elem.tag == "list":
            # no start in TEI, drop it without a warning
            elem.attrib.pop("start", None)
        for attribute in [a for a in elem.attrib if a not in TEI_VALID_ATTRS]:
            LOGGER.warning("not a valid TEI attribute, removing: %s in %s %s", attribute, elem.tag, url)
            elem.attrib.pop(attribute)
    return xmldoc


def validate_tei(xmldoc: _Element) -> bool:
    """Check if an XML document is conform to the guidelines of the Text Encoding Initiative"""
    global TEI_DTD

    if TEI_DTD is None:
        # https://tei-c.org/release/xml/tei/custom/schema/dtd/tei_corpus.dtd
        TEI_DTD = DTD(TEI_SCHEMA)

    result = TEI_DTD.validate(xmldoc)
    if result is False:
        LOGGER.warning("not a valid TEI document: %s", TEI_DTD.error_log.last_error)

    return result


def _code_fence(text: str, min_len: int = 1) -> str:
    "Return the shortest backtick string of at least min_len that does not appear as a run in text."
    fence_len = min_len
    run = 0
    for ch in text:
        if ch == "`":
            run += 1
            if run >= fence_len:
                fence_len = run + 1
        else:
            run = 0
    return "`" * fence_len


def _code_span(text: str) -> str:
    "Inline code span: fence wider than any internal backtick run, padding an edge that abuts a backtick."
    fence = _code_fence(text)
    if text.startswith("`") or text.endswith("`"):
        text = f" {text} "  # CommonMark: a space stops the edge backtick from merging with the fence
    return f"{fence}{text}{fence}"


def _md_wrap(text: str, opening: str, closing: str | None = None) -> str:
    "Wrap text in a markdown marker, leaving any flanking whitespace outside it (valid CommonMark)."
    stripped = text.strip()
    if not stripped:
        return text
    closing = opening if closing is None else closing
    return text.replace(stripped, f"{opening}{stripped}{closing}", 1)


def _is_punctuation(char: str) -> bool:
    "Whether the character is Unicode punctuation or a symbol, as defined by CommonMark."
    return char != "" and unicodedata.category(char)[0] in "PS"


def _outer_char(element: _Element, after: bool) -> str:
    """Character right after (or before) an inline element, empty next to other markup or at the edge of a block.
    Bold and italic are looked through, their markers join up."""
    while (parent := element.getparent()) is not None:
        sibling = element.getnext() if after else element.getprevious()
        text = element.tail if after else (parent.text if sibling is None else sibling.tail)
        text = remove_control_characters(text or "")
        if not text and sibling is not None and {element.get("rend"), sibling.get("rend")} <= {"#b", "#i"}:
            text = "".join(sibling.itertext())
        if text:
            return text[0] if after else text[-1]
        if sibling is not None or parent.get("rend") not in ("#b", "#i"):
            break
        element = parent
    return ""


def _md_emphasis(element: _Element, text: str, marker: str) -> str:
    """Wrap the text of an element in a markdown marker, or in an HTML tag where the marker would be literal text:
    between punctuation (inside) and a letter or digit (outside), see the flanking rules of CommonMark."""
    text = remove_control_characters(text)  # as in the final output, they could hide the punctuation
    # the markers of nested bold and italic join the run, so look at the character next to them
    for inner, after in ((text.lstrip(marker)[:1], False), (text.rstrip(marker)[-1:], True)):
        if _is_punctuation(inner):
            outer = _outer_char(element, after)
            if outer and not outer.isspace() and not _is_punctuation(outer):
                tag = MARKER_HTML_TAGS[marker]
                return _md_wrap(text, f"<{tag}>", f"</{tag}>")
    return _md_wrap(text, marker)


def _md_code(text: str) -> str:
    "Wrap text in an inline code span, leaving any flanking whitespace outside it."
    stripped = text.strip()
    return text.replace(stripped, _code_span(stripped), 1) if stripped else text


def _convert_math(text: str) -> str:
    "Convert LaTeX math delimiters to CommonMark $ notation."
    text = _MATH_BLOCK_RE.sub(lambda m: f"\n$$\n{m.group(1).strip()}\n$$\n", text)
    return _MATH_INLINE_RE.sub(lambda m: f"${m.group(1)}$", text)


def _collapse_emphasis(element: _Element, active: frozenset[str] = frozenset()) -> None:
    "Splice out redundant emphasis levels in linear hi chains (nested <font> junk → ***X*** not *******X*******)."
    if element.tag == "hi":
        here = HI_FORMATTING.get(element.get("rend") or "")
        if here:
            active = active | {here}
        while (
            not (element.text or "").strip()
            and len(element) == 1
            and element[0].tag == "hi"
            and not (element[0].tail or "").strip()
            and HI_FORMATTING.get(element[0].get("rend") or "") in active
        ):
            child = element[0]
            element.text = (element.text or "") + (child.text or "")
            element.extend(list(child))
            element.remove(child)
    for child in element:
        _collapse_emphasis(child, active)


def _strip_block_whitespace(element: _Element) -> None:
    "Strip leading/trailing whitespace from p, quote and head text nodes (not meaningful in block markdown)."
    for p in element.iter("p", "quote", "head"):
        if p.text:
            p.text = p.text.lstrip() if len(p) > 0 else p.text.strip()
        if len(p) > 0 and p[-1].tail:
            p[-1].tail = p[-1].tail.rstrip()


def _merge_adjacent_hi(element: _Element) -> None:
    "Merge adjacent <hi> siblings with identical rend into one to avoid **X** **Y** patterns."
    for child in element:
        _merge_adjacent_hi(child)
    # reverse pass: removing nxt never disturbs the pairs still to be visited
    children = list(element)
    for i in range(len(children) - 2, -1, -1):
        curr, nxt = children[i], children[i + 1]
        if (
            curr.tag == "hi"
            and nxt.tag == "hi"
            and curr.get("rend") == nxt.get("rend")
            and curr.get("rend") in MERGEABLE_RENDS
            and len(curr) == 0
            and len(nxt) == 0
            and not (curr.tail or "").strip()
        ):
            curr.text = (curr.text or "") + (curr.tail or "") + (nxt.text or "")
            curr.tail = nxt.tail
            element.remove(nxt)


def _escape_inline_specials(text: str) -> str:
    """Escape literal CommonMark inline-syntax characters so they render as themselves rather than
    emphasis/strikethrough, a code span, link/image brackets or an autolink/raw HTML tag.

    Any backslashes already sitting in front of a target character are doubled (so they still
    render as literal backslashes) before the new escaping backslash is added, which keeps the
    escape correct even if the source text happened to already contain an escaped occurrence.
    """
    if not any(ch in text for ch in _INLINE_SPECIAL_CHARS):
        return text

    def _escape_run(match: "re.Match[str]") -> str:
        run: str = match.group()
        return "\\" * (2 * run.count("\\") + 1) + run[-1]

    for ch in _INLINE_SPECIAL_CHARS:
        if ch in text:
            text = _INLINE_SPECIAL_RUN_RES[ch].sub(_escape_run, text)
    return text


def _escape_and_convert_math(text: str) -> str:
    """Escape the prose and rewrite the formulas in one pass over the text.

    Inside a formula '_', '*', '[', ']', '<', '`' and '~' are LaTeX notation, so a backslash put
    there is read by the math renderer rather than by CommonMark and breaks the formula. The two
    jobs cannot run as separate passes in either order: escaping first turns a literal "[x]" into
    "\\[x\\]", which the math pass then reads as block math, and converting first hands the
    escaping pass a "$...$" span whose LaTeX it mangles ("$a_1$" -> "$a\\_1$"). Split on the math
    delimiters once instead, and give each kind of region the treatment it needs.
    """
    # every math delimiter holds a backslash or a dollar sign
    if "\\" not in text and "$" not in text:
        return _escape_inline_specials(text)
    parts = _MATH_SPAN_RE.split(text)
    # re.split on one capturing group alternates prose, math, prose, ...
    parts[::2] = [_escape_inline_specials(part) for part in parts[::2]]
    parts[1::2] = [_convert_math(part) for part in parts[1::2]]
    return "".join(parts)


def _escape_and_convert_math_tree(element: _Element) -> None:
    "Escape inline-syntax characters and rewrite LaTeX math in text/tails in place, leaving code subtrees untouched (their content is verbatim)."
    # code content is verbatim: skip the whole subtree
    if element.tag == "code" or (element.tag == "hi" and HI_FORMATTING.get(element.get("rend") or "") == "`"):
        return
    if element.text:
        element.text = _escape_and_convert_math(element.text)
    for child in element:
        _escape_and_convert_math_tree(child)
        if child.tail:  # a code element's tail is prose, so it is still escaped and converted
            child.tail = _escape_and_convert_math(child.tail)


def _escape_block_start(text: str) -> str:
    "Escape a leading heading/blockquote/list marker so a fresh paragraph/item line isn't misread as block syntax."
    # necessary condition of every pattern below
    first = text.lstrip(" ")[:1]
    if first not in "#>-+" and not first.isdecimal():
        return text
    for regex in _BLOCK_START_RES:
        match = regex.match(text)
        if match and match.lastindex is not None:  # every _BLOCK_START_RES pattern has a marker group
            pos = match.start(match.lastindex)
            return f"{text[:pos]}\\{text[pos:]}"
    return text


def _last_char(returnlist: list[str]) -> str:
    "Last character emitted so far, or '' if nothing yet."
    return returnlist[-1][-1:] if returnlist else ""


def _list_marker(item: _Element, include_formatting: bool = True, list_positions: dict[_Element, int] | None = None) -> str:
    "Markdown marker of a list item: 'N. ' or '- ' with nesting indent."
    # a nested list starts where the text of its parent item starts (CommonMark):
    # 2 spaces after '- ', but 3 after '1. ' and 4 after '10. '
    if list_positions is None:
        list_positions = {}
    outer = next(item.iterancestors("item"), None)
    if outer is not None:
        indent = " " * len(_list_marker(outer, include_formatting, list_positions))
    else:
        indent = "  " * (sum(1 for _ in item.iterancestors("list")) - 1)
    parent = item.getparent()
    # numbering is markdown-only: in plain text it injects digit tokens, so fall back to '-'
    if include_formatting and parent is not None and parent.get("rend") == "ol":
        # Cache direct item numbers once per list, including those needed for nested markers.
        if item not in list_positions:
            # nested lists restart at 1 to interrupt their item text (CommonMark)
            position = int(parent.get("start", "1")) if outer is None else 1
            for child in parent.iterchildren():
                list_positions[child] = position
                if child.tag == "item":
                    position += 1
        return f"{indent}{list_positions[item]}. "
    if parent is not None and parent.get("rend") == "dl" and (item.get("rend") or "").startswith("dd-"):
        # description list: the definition continues under its term, no bullet (GH #4)
        return f"{indent}  "
    return f"{indent}- "


def _md_dest(url: str) -> str:
    "Format a Markdown link destination, using `<...>` when spaces or parentheses appear."
    if any(c in url for c in " <>()"):
        # angle-bracket destination: backslash-escape \, < and > so a literal
        # bracket in the URL does not terminate the destination early (a bare '>'
        # silently truncated the target, a bare '<' voided the link entirely)
        inner = url.replace("\\", "\\\\").replace("<", "\\<").replace(">", "\\>")
        return f"<{inner}>"
    return url


def _md_link(text: str, url: str | None, image: bool = False) -> str:
    """Markdown link/image with escaped text and a CommonMark-safe target.

    Text coming from the tree-wide escaping pass already has its brackets escaped; only
    brackets not already escaped are touched here, so this is safe to call on both
    pre-escaped and raw text (e.g. link text is linkified even when include_formatting is
    False, in which case the tree-wide pass never ran).
    """
    esc = _UNESCAPED_BRACKET_RE.sub(lambda m: m[1] or f"\\{m[3]}", text)
    prefix = "!" if image else ""
    if url is None:
        return f"{prefix}[{esc}]"
    return f"{prefix}[{esc}]({_md_dest(url)})"


def _consumes_inline_children(element: _Element) -> bool:
    "Whether replace_element_text emits this element's children inline (vs. process_element recursion)."
    return element.tag in INLINE_CONSUMING and len(element) > 0


def _heading_prefix(element: _Element) -> str:
    "Markdown #-marker for a head element, defaulting to level 2."
    level = element.get("rend") or ""
    number = int(level[1]) if level[1:2] in HEADING_LEVELS else 2
    return "#" * number


def _image_markup(element: _Element, include_formatting: bool = True) -> str:
    "Markdown image for a graphic element: ![alt](src)."
    alt = f"{element.get('title', '')} {element.get('alt', '')}".strip()
    # alt/title come from attributes, so the text/tail tree pass never reaches them
    if include_formatting:
        alt = _escape_inline_specials(alt)
    return _md_link(alt, element.get("src", ""), image=True)


def _collect_inline_text(
    element: _Element,
    include_formatting: bool,
    references: dict[str, int] | None = None,
) -> str:
    "Collect text from an element's direct text and inline children (carried INLINE_CARRIED tags)."
    parts: list[str] = [element.text] if element.text else []
    for child in element:
        if child.tag == "graphic":
            parts.append(_image_markup(child, include_formatting))
        elif child.tag == "lb":
            parts.append("\n")
        elif child.tag in INLINE_FORMATTABLE:
            parts.append(replace_element_text(child, include_formatting, references=references))
        elif child.text:  # fallback: e.g. structural tag nested inside inline (malformed input)
            parts.append(child.text)
        if child.tail:
            parts.append(child.tail)
    return "".join(parts)


def _closes_container(element: _Element, tag: str) -> bool:
    "Whether the element carries the trailing content of its enclosing item/cell."
    if element.tag == tag:
        return len(element) == 0
    nxt = element.getnext()
    # a following item closes the current one, any other sibling continues it
    return nxt is None or (tag == "item" and nxt.tag == "item")


def _opens_item(element: _Element) -> bool:
    "Whether nothing in the enclosing item renders before the element."
    while element.tag != "item":
        parent = element.getparent()
        if parent is None or element.getprevious() is not None or text_chars_test(parent.text):
            return False
        element = parent
    return True


def _renders_content(element: _Element) -> bool:
    "Whether the element or its tail renders text or an image."
    # iter() includes the element itself, itertext() excludes its tail
    return (
        text_chars_test("".join(element.itertext()) + (element.tail or "")) or next(element.iter("graphic"), None) is not None
    )


def _item_needs_marker(item: _Element) -> bool:
    "Whether the item renders content of its own before any sublist (whose items carry their markers)."
    if text_chars_test(item.text):
        return True
    for child in item:
        if child.tag == "list":
            return False
        if _renders_content(child):
            return True
    return False


def _is_item_head(element: _Element) -> bool:
    "Whether the element is a heading in a list item, rendered as a line of the item (#1208)."
    parent = element.getparent() if element.tag == "head" else None
    return parent is not None and parent.tag == "item"


def _item_break(item: _Element, list_positions: dict[_Element, int]) -> str:
    "Line break in a list item, indented to the item text."
    return f"\n{' ' * len(_list_marker(item, list_positions=list_positions))}"


def _starts_item_line(element: _Element, returnlist: list[str], list_positions: dict[_Element, int]) -> bool:
    "Whether nothing renders between the element and a line break in its list item."
    item = next(element.iterancestors("item"), None)
    return item is not None and returnlist[-1:] == [_item_break(item, list_positions)]


def _continues_item(element: _Element) -> bool:
    "Whether more item content follows the element, a line break or a sublist start a new line anyway."
    if text_chars_test(element.tail):
        return True
    for sibling in element.itersiblings():
        if sibling.tag in ("lb", "list"):
            return False
        if _renders_content(sibling):
            return True
    return False


def _strip_line_start(element: _Element) -> bool:
    """Strip the whitespace before the first text of the element, its descendants or its tail, in document order.
    Whether that text or an image was reached."""
    if element.tag == "graphic":
        return True
    if text_chars_test(element.text):
        element.text = element.text.lstrip()  # type: ignore[union-attr]
        return True
    element.text = element.text and ""
    for child in element:
        if _strip_line_start(child):
            return True
    if text_chars_test(element.tail):
        element.tail = element.tail.lstrip()  # type: ignore[union-attr]
        return True
    element.tail = element.tail and ""
    return False


def _strip_item_line_start(element: _Element) -> None:
    "Strip the source indentation before the item content that follows a heading, markdown reads it as a code block."
    if text_chars_test(element.tail):
        element.tail = _escape_block_start(element.tail.lstrip())  # type: ignore[union-attr]
        return
    element.tail = element.tail and ""
    for sibling in element.itersiblings():
        if sibling.tag in ("lb", "list") or _strip_line_start(sibling):
            return


def _escape_cell(text: str, in_cell: bool = True) -> str:
    """Escape characters that would break a GFM table row: pipes split columns, newlines split rows.
    Serializer only: replace_element_text also runs tree-level (merge_with_parent)."""
    return text.replace("|", "\\|").replace("\n", " ") if in_cell else text


def replace_element_text(
    element: _Element,
    include_formatting: bool,
    in_cell: bool = False,
    references: dict[str, int] | None = None,
) -> str:
    """Determine element text based on just the text of the element. One must deal with the tail separately."""
    if _consumes_inline_children(element):
        elem_text = _collect_inline_text(element, include_formatting, references)
    else:
        elem_text = element.text or ""
    # a heading in a list item is a line of the item, not a markdown heading
    item_head = include_formatting and not in_cell and _is_item_head(element)
    # a fresh paragraph/list-item/quote line must not start with a marker that reads as block
    # syntax; table cells are inline-only in GFM, so this never applies there
    if include_formatting and elem_text and not in_cell and (element.tag in ("p", "quote", "item") or item_head):
        elem_text = _escape_block_start(elem_text)
    # handle formatting: convert to markdown
    if include_formatting and elem_text:
        if element.tag in ("article", "list", "table"):
            elem_text = elem_text.strip()
        elif element.tag == "head" and not in_cell and not item_head:
            elem_text = f"{_heading_prefix(element)} {elem_text}"
        elif element.tag == "del":
            # the tree-wide pass already escaped every '~' in elem_text, so no literal "~~" survives
            elem_text = _md_emphasis(element, elem_text, "~~")
        elif element.tag == "hi":
            rend = element.get("rend") or ""
            marker = HI_FORMATTING.get(rend)
            if marker == "`":
                elem_text = _md_code(elem_text)  # inline code, flanking whitespace stays outside
            elif marker:
                elem_text = _md_emphasis(element, elem_text, marker)
            elif rend in HI_HTML_TAGS:
                tag = HI_HTML_TAGS[rend]
                elem_text = _md_wrap(elem_text, f"<{tag}>", f"</{tag}>")
        elif element.tag == "code":
            lbs = element.xpath(".//lb")
            if "\n" in elem_text or lbs:  # Handle <br> inside <code>
                # Convert <br> to \n within code blocks
                for lb in lbs:
                    elem_text = f"{elem_text}\n{lb.tail or ''}"
                    lb.getparent().remove(lb)
                fence = _code_fence(elem_text, min_len=3)
                language = element.get("rend") or ""
                elem_text = f"{fence}{language}\n{elem_text}\n{fence}\n"
            else:
                elem_text = _md_code(elem_text)
    # handle links
    if element.tag == "ref":
        stripped = elem_text.strip()
        if stripped:
            target = element.get("target")
            if not target:
                LOGGER.warning("missing link attribute: %s %s'", elem_text, element.attrib)
            if references is not None:
                link_text = (
                    f"{_md_link(stripped, None)}[{references.setdefault(target, len(references) + 1)}]" if target else stripped
                )
            else:
                link_text = _md_link(stripped, target or None)
            elem_text = elem_text.replace(stripped, link_text, 1)
        else:
            LOGGER.warning("empty link: %s %s", elem_text, element.attrib)
    # cells
    if element.tag == "cell":
        elem_text = elem_text.strip()
        # separate the cell's text from its children
        if elem_text and len(element):
            elem_text = f"{elem_text} "

    return elem_text


def _append_spaced(returnlist: list[str], text: str) -> None:
    "Append text, dropping a leading space after a separator."
    if text[:1] == " " and _last_char(returnlist) in SEPARATORS:
        text = text[1:]
    if text:
        returnlist.append(text)


def _append_tail(
    element: _Element,
    returnlist: list[str],
    in_cell: bool,
    in_item: bool,
    include_formatting: bool = False,
    list_positions: dict[_Element, int] | None = None,
) -> None:
    "Append the element's tail."
    tail = element.tail
    if not tail:
        return
    parent = element.getparent()
    if include_formatting and element.tag == "list" and in_item and not in_cell and parent is not None and tail.strip():
        # blank line and parent item indent, else CommonMark continues the last sub-item
        returnlist.append(f"\u2424\n{' ' * len(_list_marker(parent, list_positions=list_positions))}{tail.strip()}")
        return
    if in_cell or in_item or element.tag == "list":
        core = tail.strip()
        # keep the source separators, block elements lost theirs during extraction
        if core and (tail[0].isspace() or element.tag not in INLINE_FORMATTABLE):
            core = f" {core}"
        nxt = element.getnext()
        if tail[-1].isspace() and nxt is not None and nxt.tag in INLINE_CARRIED:
            core += " "
        _append_spaced(returnlist, _escape_cell(core, in_cell))
        return
    if element.tag in NEWLINE_ELEMS:
        # block elements already end on their own line, so source HTML indentation in the tail is noise
        tail = tail.lstrip()
    returnlist.append(tail)


def process_element(
    element: _Element,
    returnlist: list[str],
    include_formatting: bool,
    in_cell: bool = False,
    in_item: bool = False,
    list_positions: dict[_Element, int] | None = None,
    quote_body: bool = False,
    references: dict[str, int] | None = None,
) -> None:
    "Recursively convert a LXML element and its children to a flattened string representation."
    if list_positions is None:
        list_positions = {}
    tag = element.tag
    # only a real quotation gets the '>' marker, not preformatted text (rend="pre")
    if (
        tag == "quote"
        and include_formatting
        and not in_cell
        and not in_item
        and not quote_body
        and element.get("rend") != "pre"
    ):
        _process_quote(element, returnlist, list_positions, references)
        return
    # in_cell/in_item are inherited down the recursion instead of re-walking ancestors at every node
    in_cell = in_cell or tag == "cell"
    in_item = in_item or tag == "item"
    if tag == "cell" and element.getprevious() is None:
        returnlist.append("| ")

    # a heading in a list item gets a line of its own, indented to the item text
    item_head = include_formatting and not in_cell and _is_item_head(element)
    item_break = _item_break(next(element.iterancestors()), list_positions) if item_head else ""
    if item_head:
        if not _opens_item(element) and _last_char(returnlist) != "\n" and returnlist[-1:] != [item_break]:
            returnlist.append(item_break)
    # a block element starts on its own line, not mashed onto preceding loose text (#661)
    elif tag in NEWLINE_ELEMS and not in_cell and not in_item and _last_char(returnlist) not in SEPARATORS:
        returnlist.append("\n")
    # flattened into an item or cell, it still needs a separator
    elif (
        tag in ("head", "p", "quote", "table")
        and not _last_char(returnlist).isspace()
        and _last_char(returnlist) not in SEPARATORS
        and (element.text or len(element) == 0 or element[0].tag != "lb")
    ):
        returnlist.append(" ")

    _consumes_children = _consumes_inline_children(element)
    _renders_inline = bool(element.text) or _consumes_children

    if tag == "item" and not in_cell and _item_needs_marker(element):
        returnlist.append(_list_marker(element, include_formatting, list_positions))

    # whitespace-only item text would split the marker from the content
    if _renders_inline and (tag != "item" or _consumes_children or text_chars_test(element.text)):
        returnlist.append(_escape_cell(replace_element_text(element, include_formatting, in_cell, references), in_cell))
    elif include_formatting and tag == "head" and not in_cell and not item_head and len(element):
        # heading starting with an inline child still needs its # prefix (children render below)
        returnlist.append(f"{_heading_prefix(element)} ")

    # a sublist starts on its own line, not mashed onto the parent item
    if tag == "list" and in_item and _last_char(returnlist) not in ("\n", ""):
        returnlist.append("\n")

    if not _consumes_children:
        for child in element:
            process_element(child, returnlist, include_formatting, in_cell, in_item, list_positions, references=references)

    if not _renders_inline:
        if tag == "graphic":
            returnlist.append(_escape_cell(_image_markup(element, include_formatting), in_cell))
            if element.tail:
                returnlist.append(_escape_cell(f" {element.tail.strip()}", in_cell))
        # newlines for textless elements
        elif tag in NEWLINE_ELEMS:
            # add line after table head
            if tag == "row":
                cells = element.findall("cell")
                # rows are materialized to full width upstream; draw the head separator below
                if any(cell.get("role") == "head" for cell in cells):
                    returnlist.append(f"\n|{'---|' * len(cells)}\n")
            # block elements inside a cell must not inject a row-breaking newline,
            # a leading line break in an item must not split the marker from the text,
            # an empty block after a heading in an item must not leave a blank line that ends the item
            elif (
                not in_cell
                and not (tag == "lb" and in_item and _opens_item(element))
                and not (include_formatting and _starts_item_line(element, returnlist, list_positions))
            ):
                returnlist.append("\n")
        elif tag not in ("cell", "item"):
            # a textless inline element still carries its tail: an empty permalink
            # anchor must not swallow the heading text that follows it (#1024);
            # whitespace-only tails only matter inside cells
            if in_cell or text_chars_test(element.tail):
                _append_tail(element, returnlist, in_cell, in_item, include_formatting, list_positions)
            return

    last_in_item = in_item and _closes_container(element, "item")
    last_in_cell = in_cell and _closes_container(element, "cell")
    if tag in NEWLINE_ELEMS and not in_cell and not in_item:
        returnlist.append("\n\u2424\n" if include_formatting and tag != "row" else "\n")
    elif tag == "cell":
        returnlist.append(" | ")
    elif tag in ("head", "item") and in_cell and not last_in_cell:
        # separate flattened block elements inside a cell (e.g. list items) instead of mashing them
        _append_spaced(returnlist, " ")
    elif tag not in SPECIAL_FORMATTING and not last_in_item and not last_in_cell:
        _append_spaced(returnlist, " ")

    # the rest of the item continues on the next line, whose start must not read as block syntax
    # (xmltotxt works on a copy of the tree)
    if item_head and _continues_item(element):
        returnlist.append(item_break)
        _strip_item_line_start(element)

    if tag != "graphic":  # graphic tail already handled above
        _append_tail(element, returnlist, in_cell, in_item, include_formatting, list_positions)

    # deal with list items alone
    if last_in_item and not in_cell:
        returnlist.append("\n")


def _process_quote(
    element: _Element,
    returnlist: list[str],
    list_positions: dict[_Element, int],
    references: dict[str, int] | None = None,
) -> None:
    "Render a quote on its own and mark each of its lines with '>', its tail stays outside."
    if _last_char(returnlist) not in ("\n", ""):
        returnlist.append("\n")
    tail, element.tail = element.tail, None
    quoted: list[str] = []
    process_element(element, quoted, True, list_positions=list_positions, quote_body=True, references=references)
    element.tail = tail
    # same line rules as sanitize(): empty lines go, a paragraph break becomes a bare '>'
    lines: list[str] = []
    for line in filter(None, "".join(quoted).splitlines()):
        if line.strip("\u2424"):
            lines.append(f"> {line}")
        elif lines and lines[-1] != ">":
            lines.append(">")
    while lines and lines[-1] == ">":
        lines.pop()
    returnlist.append("\n".join(lines))
    returnlist.append("\n\u2424\n")
    _append_tail(element, returnlist, False, False, True, list_positions)


def _unescape_text(text: str) -> str:
    "Decode complete entities without interpreting unknown names as entity prefixes."
    if "&" not in text:
        return text
    return _HTML_ENTITY_RE.sub(
        lambda match: (
            INVALID_XML_CHARS.sub("", unescape(match[0])) if match[1].startswith("#") else html5.get(match[1], match[0])
        ),
        text,
    )


def xmltotxt(xmloutput: _Element | None, include_formatting: bool, references: dict[str, int] | None = None) -> str:
    """Convert to plain text format and optionally preserve formatting as markdown.

    Args:
        xmloutput: Internal XML tree of an extraction.
        include_formatting: Render headings and text formatting as Markdown.
        references: Optional URL-to-number map populated during rendering to emit reference links.
    """
    if xmloutput is None:
        return ""

    returnlist: list[str] = []

    # Decode double-encoded prose before Markdown escaping, preserving URL attributes and the caller's tree.
    xmloutput = deepcopy(xmloutput)
    for element in xmloutput.iter():
        if element.text:
            element.text = _unescape_text(element.text)
        if element.tail:
            element.tail = _unescape_text(element.tail)
        if element.tag == "graphic":
            for attribute in ("title", "alt"):
                if value := element.get(attribute):
                    element.set(attribute, _unescape_text(value))

    if include_formatting:
        _escape_and_convert_math_tree(xmloutput)
        _collapse_emphasis(xmloutput)
        _merge_adjacent_hi(xmloutput)
        _strip_block_whitespace(xmloutput)
    process_element(xmloutput, returnlist, include_formatting, references=references)

    return sanitize("".join(returnlist), True) or ""


def format_references(references: dict[str, int]) -> str:
    "Format numbered Markdown reference link definitions."
    return "\n".join(f"[{num}]: {_md_dest(url)}" for url, num in references.items())


def xmltocsv(document: Document, include_formatting: bool, *, delim: str = "\t", null: str = "null") -> str:
    "Convert the internal XML document representation to a CSV string."
    # preprocessing
    posttext = xmltotxt(document.body, include_formatting) or null
    commentstext = xmltotxt(document.commentsbody, include_formatting) or null

    # output config
    output = StringIO()
    outputwriter = csv.writer(output, delimiter=delim, quoting=csv.QUOTE_MINIMAL)

    # organize fields
    outputwriter.writerow(
        [
            d or null
            for d in (
                document.url,
                document.id,
                document.fingerprint,
                document.hostname,
                document.title,
                document.image,
                document.date,
                posttext,
                commentstext,
                document.license,
                document.pagetype,
                document.author,
                document.description,
                document.sitename,
                ";".join(document.categories or []),
                ";".join(document.tags or []),
                document.language,
                document.filedate,
            )
        ]
    )
    return output.getvalue()


def write_teitree(docmeta: Document) -> _Element:
    """Bundle the extracted post and comments into a TEI tree"""
    teidoc = Element("TEI", xmlns="http://www.tei-c.org/ns/1.0")
    write_fullheader(teidoc, docmeta)
    textelem = SubElement(teidoc, "text")
    textbody = SubElement(textelem, "body")
    for body, kind in ((docmeta.body, "entry"), (docmeta.commentsbody, "comments")):
        clean_attributes(body).tag = "div"
        body.set("type", kind)
        textbody.append(body)
    return teidoc


def _define_publisher_string(docmeta: Document) -> str:
    """Construct a publisher string to include in TEI header"""
    if (
        docmeta.hostname
        and docmeta.sitename
        and docmeta.sitename.strip().lower().removeprefix("www.") != docmeta.hostname.lower().removeprefix("www.")
    ):
        publisher = f"{docmeta.sitename.strip()} ({docmeta.hostname})"
    else:
        publisher = docmeta.hostname or docmeta.sitename or "N/A"
        if publisher == "N/A":
            LOGGER.warning("no publisher for URL %s", docmeta.url)
    return publisher


def write_fullheader(teidoc: _Element, docmeta: Document) -> _Element:
    """Write TEI header based on gathered metadata"""
    header = SubElement(teidoc, "teiHeader")
    filedesc = SubElement(header, "fileDesc")
    bib_titlestmt = SubElement(filedesc, "titleStmt")
    SubElement(bib_titlestmt, "title", type="main").text = docmeta.title
    if docmeta.author:
        SubElement(bib_titlestmt, "author").text = docmeta.author

    publicationstmt_a = SubElement(filedesc, "publicationStmt")
    publisher_string = _define_publisher_string(docmeta)
    # license, if applicable
    if docmeta.license:
        SubElement(publicationstmt_a, "publisher").text = publisher_string
        availability = SubElement(publicationstmt_a, "availability")
        SubElement(availability, "p").text = docmeta.license
    # insert an empty paragraph for conformity
    else:
        SubElement(publicationstmt_a, "p")

    notesstmt = SubElement(filedesc, "notesStmt")
    if docmeta.id:
        SubElement(notesstmt, "note", type="id").text = docmeta.id
    SubElement(notesstmt, "note", type="fingerprint").text = docmeta.fingerprint
    if docmeta.image:
        SubElement(notesstmt, "note", type="image").text = docmeta.image
    if docmeta.pagetype:
        SubElement(notesstmt, "note", type="pagetype").text = docmeta.pagetype

    sourcedesc = SubElement(filedesc, "sourceDesc")
    source_bibl = SubElement(sourcedesc, "bibl")

    sigle = ", ".join(filter(None, [docmeta.sitename, docmeta.date]))
    if not sigle:
        LOGGER.warning("no sigle for URL %s", docmeta.url)
    source_bibl.text = ", ".join(filter(None, [docmeta.title, sigle]))
    SubElement(sourcedesc, "bibl", type="sigle").text = sigle

    biblfull = SubElement(sourcedesc, "biblFull")
    bib_titlestmt = SubElement(biblfull, "titleStmt")
    SubElement(bib_titlestmt, "title", type="main").text = docmeta.title
    if docmeta.author:
        SubElement(bib_titlestmt, "author").text = docmeta.author

    publicationstmt = SubElement(biblfull, "publicationStmt")
    SubElement(publicationstmt, "publisher").text = publisher_string
    if docmeta.url:
        SubElement(publicationstmt, "ptr", type="URL", target=docmeta.url)
    SubElement(publicationstmt, "date").text = docmeta.date

    profiledesc = SubElement(header, "profileDesc")
    abstract = SubElement(profiledesc, "abstract")
    SubElement(abstract, "p").text = docmeta.description

    if docmeta.language:
        langusage = SubElement(profiledesc, "langUsage")
        SubElement(langusage, "language", ident=docmeta.language).text = docmeta.language

    if docmeta.categories or docmeta.tags:
        textclass = SubElement(profiledesc, "textClass")
        keywords = SubElement(textclass, "keywords")
        for category in docmeta.categories or []:
            SubElement(keywords, "term", type="categories").text = category
        for tag in docmeta.tags or []:
            SubElement(keywords, "term", type="tags").text = tag

    creation = SubElement(profiledesc, "creation")
    SubElement(creation, "date", type="download").text = docmeta.filedate

    encodingdesc = SubElement(header, "encodingDesc")
    appinfo = SubElement(encodingdesc, "appInfo")
    application = SubElement(appinfo, "application", version=PKG_VERSION, ident="Trafilatura")
    SubElement(application, "label").text = "Trafilatura"
    SubElement(application, "ptr", target="https://github.com/adbar/trafilatura")

    return header


def _handle_text_content_of_div_nodes(element: _Element) -> None:
    "Wrap loose text in <div> within <p> elements for TEI conformity."
    if element.text and element.text.strip():
        if len(element) > 0 and element[0].tag == "p":
            element[0].text = f"{element.text} {element[0].text or ''}".strip()
        else:
            new_child = Element("p")
            new_child.text = element.text
            element.insert(0, new_child)
        element.text = None

    if element.tail and element.tail.strip():
        if len(element) > 0 and element[-1].tag == "p":
            element[-1].text = f"{element[-1].text or ''} {element.tail}".strip()
        else:
            new_child = Element("p")
            new_child.text = element.tail
            element.append(new_child)
        element.tail = None


def _handle_unwanted_tails(element: _Element) -> None:
    "Handle tail on p and ab elements"
    element.tail = element.tail.strip() if element.tail else None
    if not element.tail:
        return

    if element.tag == "p":
        element.text = " ".join(filter(None, [element.text, element.tail]))
    else:
        new_sibling = Element("p")
        new_sibling.text = element.tail
        element.addnext(new_sibling)
    element.tail = None


def _tei_handle_complex_head(element: _Element) -> _Element:
    "Convert certain child elements to <ab> and <lb>."
    new_element = Element("ab", attrib=element.attrib)
    # a <p> child starts a new line below, the space before an inline child separates two words
    text = element.text or ""
    new_element.text = (text.strip() if element[0].tag == "p" else text.lstrip()) or None
    for child in element.iterchildren():
        if child.tag == "p":
            if len(new_element) > 0 or new_element.text:
                # add <lb> if <ab> has no children or last tail contains text
                if len(new_element) == 0 or new_element[-1].tail:
                    SubElement(new_element, "lb")
                new_element[-1].tail = child.text
            else:
                new_element.text = child.text
        else:
            new_element.append(child)
    tail = element.tail.strip() if element.tail else None
    if tail:
        new_element.tail = tail
    return new_element


def _wrap_unwanted_siblings_of_div(div_element: _Element) -> None:
    "Wrap each run of block siblings following a div element in a new div element."
    # other elements (e.g. <lb/>) end a run, so the order of elements is kept
    runs: list[list[_Element]] = [[]]
    for sibling in div_element.itersiblings():
        if sibling.tag == "div":
            break
        if sibling.tag in TEI_DIV_SIBLINGS:
            runs[-1].append(sibling)
        elif runs[-1]:
            runs.append([])
    for run in filter(None, runs):
        wrapper = Element("div")
        run[0].addprevious(wrapper)
        wrapper.extend(run)


def _move_element_one_level_up(element: _Element) -> None:
    """
    Fix TEI compatibility issues by moving certain p-elems up in the XML tree.
    There is always a n+2 nesting for p-elements with the minimal structure ./TEI/text/body/p
    """
    parent = element.getparent()
    grand_parent = parent.getparent() if parent is not None else None
    if parent is None or grand_parent is None:
        return

    new_elem = Element("p")
    new_elem.extend(list(element.itersiblings()))

    parent.addnext(element)

    tail = element.tail.strip() if element.tail else None
    if tail:
        new_elem.text = tail
        element.tail = None

    tail = parent.tail.strip() if parent.tail else None
    if tail:
        new_elem.tail = tail
        parent.tail = None

    if len(new_elem) > 0 or new_elem.text or new_elem.tail:
        element.addnext(new_elem)

    if len(parent) == 0 and not parent.text:
        grand_parent.remove(parent)
