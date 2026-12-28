# pylint:disable-msg=C0301,E0611,I1101
"""
Functions to process nodes in HTML code.
"""

import json
import logging
from collections.abc import Callable, Sequence
from copy import deepcopy
from itertools import chain
from typing import Any

from courlan.filters import extension_filter
from lxml.etree import Element, SubElement, XPath, _Element, strip_elements, strip_tags, tostring
from lxml.html import HtmlElement

from .deduplication import duplicate_test
from .settings import (
    CUT_EMPTY_ELEMS,
    MANUALLY_CLEANED,
    MANUALLY_STRIPPED,
    Document,
    Extractor,
)
from .utils import LINK_FARM_RATIO, image_src, safe_relative_url, text_of, textfilter, trim
from .xml import delete_element, meta_items, remove_empty_elements, separates_inline

LOGGER = logging.getLogger(__name__)

REND_TAG_MAPPING = {
    **dict.fromkeys(("em", "i"), "#i"),
    **dict.fromkeys(("b", "strong"), "#b"),
    "u": "#u",
    **dict.fromkeys(("kbd", "samp", "tt", "var"), "#t"),
    "sub": "#sub",
    "sup": "#sup",
}

HTML_TAG_MAPPING = {v: k for k, v in REND_TAG_MAPPING.items()}

PRESERVE_IMG_CLEANING = {"figure", "picture", "source"}

CODE_INDICATORS = ["{", '("', "('", "\n    "]

# LaTeX source carried by MathML, in order of preference: the annotation holds the
# original markup, alttext a rendering of it. Parsoid/MediaWiki pages have neither:
# the source sits in the data-mw attribute of <math>. local-name() also matches XHTML
# pages where the subtree keeps its MathML namespace.
TEX_ANNOTATION_XPATH = XPath('.//*[local-name()="annotation"][@encoding="application/x-tex"]')


def _data_mw_tex(element: HtmlElement) -> str:
    "LaTeX source Parsoid/MediaWiki keeps as JSON in the data-mw attribute, empty if none."
    raw = element.get("data-mw")
    if not raw:
        return ""
    try:
        source = json.loads(raw)["body"]["extsrc"]
    except (KeyError, TypeError, ValueError, RecursionError):
        return ""
    return source if isinstance(source, str) else ""


def recover_math(tree: HtmlElement) -> HtmlElement:
    "Turn MathML into its LaTeX source so formulas survive the cleaning of <math>."
    for element in tree.iter("math"):
        annotation = TEX_ANNOTATION_XPATH(element)
        if annotation:
            source = annotation[0].text
        elif (source := element.get("alttext")) is None:
            source = _data_mw_tex(element)
        latex = trim(source or "")
        if not latex:
            continue
        # delimiters the Markdown converter understands, see _convert_math()
        opening, closing = ("\\[", "\\]") if element.get("display") == "block" else ("\\(", "\\)")
        # the tail is kept when the element is deleted further down, the subtree is not;
        # restore it if a JSON escape decoded to a character lxml refuses to store
        tail = element.tail
        try:
            element.tail = f"{opening}{latex}{closing}{tail or ''}"
        except ValueError:
            element.tail = tail
    return tree


def _handle_forms(tree: HtmlElement) -> None:
    """Delete <form> elements, keeping those that wrap the page's main content.

    Frameworks like ASP.NET WebForms put the whole document inside a single
    <form id="aspnetForm">, so dropping every form leaves nothing to extract.
    A form holding most of the remaining text is such a layout wrapper and gets
    demoted to a plain container; genuine widgets (search, login, newsletter)
    hold little text and are still removed.
    """
    forms = list(tree.iter("form"))
    if not forms:
        return
    # run after the other elements are gone, so script/head text cannot skew the ratio
    total = len(tree.text_content())
    for form in forms:
        if total and len(form.text_content()) > total / 2:
            form.tag = "div"
        else:
            delete_element(form)


# fallback or embedded copies: paragraphs inside them neither count as removed nor as surviving content
ALTERNATE_CONTENT = {"noscript", "fencedframe"}
# non-content elements (scripts, styles, head, noscript) can never hold swallowed article prose
ALWAYS_CLEANED = {"head", "noscript", "script", "style"}
UNDO_MAX_WORDS = 50


def tree_cleaning(tree: HtmlElement, options: Extractor) -> HtmlElement:
    "Prune the tree by discarding unwanted elements."
    # salvage formulas before <math> is discarded along with its subtree
    recover_math(tree)
    # determine cleaning strategy
    cleaning_list, stripping_list = set(MANUALLY_CLEANED), set(MANUALLY_STRIPPED)
    # forms are handled separately below, once the rest of the noise is gone. MANUALLY_CLEANED is
    # public API users mutate in place, so honour a removed "form" instead of assuming it is there.
    clean_forms = "form" in cleaning_list
    cleaning_list.discard("form")
    if not options.tables:
        cleaning_list |= {"table", "td", "th", "tr"}
    else:
        # figures holding a table (#301) and ARIA layout tables (role=presentation/none)
        for elem in tree.iter("figure", "table"):
            if elem.find(".//table") is not None if elem.tag == "figure" else elem.get("role") in ("presentation", "none"):
                elem.tag = "div"
        # a footer row group may come before the body in the markup but is shown below it, so it is
        # moved last before <tfoot> is stripped: a "Total" row stays under the rows it sums
        for tfoot in list(tree.iter("tfoot")):
            parent = tfoot.getparent()
            if parent is not None and parent.tag == "table":
                parent.append(tfoot)
        # the cells of a head row group are header cells even when written as <td>,
        # which can no longer be told once <thead> is stripped
        for cell in tree.iterfind(".//thead/tr/td"):
            cell.tag = "th"
    if options.images:
        # Many websites have <img> inside <figure> or <picture> or <source> tag
        cleaning_list -= PRESERVE_IMG_CLEANING
        stripping_list.discard("img")
        # <noscript> is removed below: keep its images (the fallback of lazy loading), except
        # tracking pixels and copies of an image already in the same parent
        if "noscript" in cleaning_list:
            # images of each parent, collected once: wrapped lazy-loaded images count too,
            # and pages with many <noscript> copies in one parent stay linear
            seen: dict[Any, set[str | None]] = {}
            for noscript in list(tree.iter("noscript")):
                parent = noscript.getparent()
                if parent not in seen:
                    others = parent.iter("img") if parent is not None else ()
                    seen[parent] = {image_src(i) for i in others if next(i.iterancestors("noscript"), None) is None}
                present = seen[parent]
                for img in list(noscript.iter("img")):
                    src = image_src(img)
                    if src and src not in present and img.get("width") != "1":
                        img.tail = None
                        noscript.addprevious(img)
                        present.add(src)

    # a <template> is inert markup a script may clone and is never shown as it is, unless it is a
    # declarative shadow root, which the browser renders in place (and which stays stripped below)
    for template in [t for t in tree.iter("template") if t.get("shadowrootmode", t.get("shadowroot")) is None]:
        delete_element(template)

    # strip targeted elements
    strip_tags(tree, *stripping_list)

    # remove non-prose elements before snapshotting tcopy so an undo cannot restore scripts/styles (#1231)
    if non_content := cleaning_list & ALWAYS_CLEANED:
        strip_elements(tree, *non_content, with_tail=False)
        cleaning_list -= non_content

    # undo the deletions if they remove every paragraph and leave almost no text, e.g. a page swallowed
    # by an unclosed <aside> or <button> (copy only if none can survive)
    tcopy = None
    survives = (
        "p" not in cleaning_list and next(p.iterancestors(cleaning_list), None) is None
        for p in tree.iter("p")
        if next(p.iterancestors(ALTERNATE_CONTENT), None) is None
    )
    if next(survives, True) is False and not any(survives):
        tcopy = deepcopy(tree)
    strip_elements(tree, *cleaning_list, with_tail=False)
    if tcopy is not None and (options.focus == "recall" or len(" ".join(tree.itertext()).split()) < UNDO_MAX_WORDS):
        tree = tcopy
        # honour tables=False, recall keeps them as before
        if not options.tables and options.focus != "recall":
            strip_tags(tree, "table", "tr", "td", "th")

    if clean_forms:
        _handle_forms(tree)
    # prefixed tags like Word's <o:p> or <fb:like> are not valid element names in the output, keep their text
    # the list keeps the element proxies alive for the walks below
    elems = list(tree.iter("*"))
    if prefixed := {tag for tag in {elem.tag for elem in elems} if isinstance(tag, str) and ":" in tag}:
        strip_tags(tree, *prefixed)

    return prune_html(tree, options.focus)


def prune_html(tree: HtmlElement, focus: str = "balanced") -> HtmlElement:
    "Delete selected empty elements to save space and processing time."
    tails = focus != "precision"
    for element in [e for e in tree.iterdescendants(CUT_EMPTY_ELEMS) if e.text is None and len(e) == 0]:
        delete_element(element, keep_tail=tails)
    return tree


def outer_matches(tree: HtmlElement, nodelist: Sequence[Callable[[HtmlElement], Any]]) -> list[HtmlElement]:
    "Matches of the expressions that are not inside another match."
    matches = dict.fromkeys(elem for expression in nodelist for elem in expression(tree))
    return [elem for elem in matches if not any(a in matches for a in elem.iterancestors())]


def keeps_enough(frame: HtmlElement, elems: Sequence[HtmlElement], full_len: int | None = None) -> bool:
    "Removing the elements leaves more than 1/7 of the frame's text (`full_len`: its length before the main pass)."
    old_len = full_len or len(frame.text_content())
    return old_len - sum(len(elem.text_content()) for elem in elems) > old_len / 7


def prune_unwanted_nodes(
    tree: HtmlElement,
    nodelist: Sequence[Callable[[HtmlElement], Any]],
    with_backup: bool = False,
    full_len: int | None = None,
) -> HtmlElement:
    "Prune the HTML tree by removing unwanted sections, with backup only if enough text is left."
    if not with_backup:
        for expression in nodelist:
            for subtree in expression(tree):
                delete_element(subtree)  # the tail text is preserved
        return tree
    outer = outer_matches(tree, nodelist)
    # todo: adjust for recall and precision settings
    if keeps_enough(tree, outer, full_len):
        for elem in outer:
            delete_element(elem)
    return tree


def link_lengths(links: list[HtmlElement], known: dict[HtmlElement, int] | None = None) -> list[int]:
    "Text lengths of the links that hold text, cached in `known`."
    known = {} if known is None else known
    for elem in links:
        if elem not in known:
            known[elem] = len(trim(text_of(elem)))
    return [length for elem in links if (length := known[elem])]


def is_paragraph_listing(links_xpath: list[HtmlElement]) -> bool:
    "Tell a document listing (every link alone in its paragraph and to a file) from a farm or a headline list."
    for link in links_xpath:
        parent = link.getparent()
        if parent is None or parent.tag != "p" or len(list(parent.iterdescendants("ref"))) > 1:
            return False
        # include_links moves href to target, else target is the HTML attribute (_blank)
        if extension_filter(link.get("href") or link.get("target") or ""):
            return False
    return True


def link_density_test(
    element: HtmlElement,
    favor_precision: bool = False,
    known: dict[HtmlElement, int] | None = None,
    inner: dict[HtmlElement, int] | None = None,
) -> tuple[bool, bool]:
    "Remove sections which are rich in links (probably boilerplate), flag short linked ones."
    links_xpath = list(element.iterdescendants("ref"))
    if not links_xpath:
        return False, False
    lengths = link_lengths(links_xpath, known)
    linklen = sum(lengths)
    # 300 characters or more go only if mostly links: the inner blocks or the start of the text can settle it
    needed = max(300, linklen / LINK_FARM_RATIO + 1)
    inner = {} if inner is None else inner
    if inner.get(element, 0) >= needed:
        return False, False
    content = text_of(element)
    start = len(" ".join(content[: int(2 * needed)].split()))
    inner[element] = max(start, inner.get(element, 0))
    if start >= needed:
        return False, False
    # preserve image containers
    if next(element.iterdescendants("graphic"), None) is not None:
        return False, False
    is_last, elemlen = element.getnext() is None, len(trim(content))
    # shortcut
    if len(links_xpath) == 1 and linklen > (10 if favor_precision else 100) and linklen > elemlen * LINK_FARM_RATIO:
        return True, False
    if elemlen < ((60 if is_last else 30) if element.tag == "p" else (300 if is_last else 100)):
        if not lengths:
            return True, False
        short = sum(length < 10 for length in lengths)
        LOGGER.debug("list link text/total: %s/%s – short elems/total: %s/%s", linklen, elemlen, short, len(lengths))
        return linklen > elemlen * 0.8 or (len(lengths) > 1 and short / len(lengths) > 0.8 and linklen > elemlen * 0.02), True
    # large near-total-link farms ("latest news" sidebars) at/above limitlen, which the size gate
    # above never tests (#584); small farms are already caught there at the plain 0.8 ratio.
    # >4: a farm is MANY links -- a handful of long sentence-links is editorial (knowtechie realworld test)
    if len(links_xpath) > 4:
        # avg link len >= 100 => catalog/listing content (one link per card), not a farm: keep it
        if elemlen * LINK_FARM_RATIO < linklen < 100 * len(lengths) and not is_paragraph_listing(links_xpath):
            return True, False
    return False, False


def link_density_test_tables(element: HtmlElement) -> bool:
    "Remove tables which are rich in links (probably boilerplate)."
    links_xpath = list(element.iterdescendants("ref"))

    if not links_xpath:
        return False

    elemlen = len(trim(element.text_content()))
    if elemlen < 200:
        return False

    # links with no text (e.g. icon/flag links wrapping images) yield linklen 0 -> not boilerplate
    linklen = sum(link_lengths(links_xpath))
    LOGGER.debug("table link text: %s / total: %s", linklen, elemlen)
    return linklen > 0.8 * elemlen if elemlen < 1000 else linklen > 0.5 * elemlen


def delete_by_link_density(
    subtree: HtmlElement,
    tagname: str,
    backtracking: bool = False,
    favor_precision: bool = False,
) -> HtmlElement:
    """Determine the link density of elements with respect to their length,
    and remove the elements identified as boilerplate."""
    deletions = []
    len_threshold = 200 if favor_precision else 100
    depth_threshold = 1 if favor_precision else 3

    known: dict[HtmlElement, int] = {}
    inner: dict[HtmlElement, int] = {}
    for elem in reversed(list(subtree.iter(tagname))):
        result, short_with_links = link_density_test(elem, favor_precision, known, inner)
        if elem in inner:
            outer = next(elem.iterancestors(tagname), None)
            if outer is not None:
                inner[outer] = inner.get(outer, 0) + inner[elem]
        if result or (
            backtracking
            and short_with_links
            and len(elem) >= depth_threshold
            and len(trim(elem.text_content())) < len_threshold
        ):
            # a paragraph that holds the content of a list item is kept: the
            # link density of the whole list is checked separately, and
            # removing it here would leave the item empty (GH #788)
            parent = elem.getparent()
            if tagname == "p" and parent is not None and parent.tag in ("item", "td", "th"):
                continue
            deletions.append(elem)

    for elem in reversed(deletions):
        delete_element(elem)

    return subtree


def handle_textnode(
    elem: _Element,
    options: Extractor,
    comments_fix: bool = True,
    preserve_spaces: bool = False,
) -> _Element | None:
    "Convert, format, and probe potential text elements."
    if elem.tag == "graphic" and image_src(elem) is not None:
        return elem
    if elem.tag == "done" or (
        len(elem) == 0 and not elem.text and not elem.tail and (comments_fix or not separates_inline(elem))
    ):
        return None

    # lb bypass
    if not comments_fix and elem.tag == "lb":
        if not preserve_spaces:
            elem.tail = trim(elem.tail or "") or None
        # no textfilter/dedup for lb, unlike process_node: the two probes are not interchangeable
        return elem

    if not elem.text and len(elem) == 0:
        # try the tail
        elem.text, elem.tail = elem.tail, ""
        # handle differently for br/lb
        if comments_fix and elem.tag == "lb":
            elem.tag = "p"

    # trim
    if not preserve_spaces:
        elem.text = trim(elem.text or "") or None
        if elem.tail:
            elem.tail = trim(elem.tail) or None

    # filter content
    if (not elem.text and textfilter(elem)) or (options.dedup and duplicate_test(elem, options)):
        return None
    return elem


def process_node(elem: _Element, options: Extractor) -> _Element | None:
    "Convert, format, and probe potential text elements (light format)."
    if elem.tag == "done" or (len(elem) == 0 and not elem.text and not elem.tail):
        return None

    # trim
    elem.text, elem.tail = trim(elem.text or "") or None, trim(elem.tail or "") or None

    # adapt content string
    if elem.tag != "lb" and not elem.text and elem.tail and len(elem) == 0:
        elem.text, elem.tail = elem.tail, None

    # content checks
    if elem.text or elem.tail:
        if textfilter(elem) or (options.dedup and duplicate_test(elem, options)):
            return None

    return elem


def _list_start(elem: _Element) -> str | None:
    "Valid start number of an ordered list, None for the default 1."
    # reversed lists count down, which the outputs can't render
    if elem.get("rend") != "ol" or elem.get("reversed") is not None:
        return None
    try:
        start = int(elem.get("start", "").strip())
    except ValueError:
        return None
    # CommonMark takes 0 to 999999999 as list numbers, wrapped and nested items can be numbered too
    last = start + max(sum(1 for _ in elem.iter("item")) - 1, 0)
    return str(start) if start != 1 and start >= 0 and last < 10**9 else None


def convert_lists(elem: _Element) -> None:
    "Convert <ul>, <ol> and <dl> to <list> and their items to <item>, validate the start number."
    if elem.tag != "list":
        elem.set("rend", elem.tag)
        elem.tag = "list"
        i = 1
        for subelem in elem.iter("dd", "dt", "li"):
            # keep track of dd/dt items
            if subelem.tag in ("dd", "dt"):
                subelem.set("rend", f"{subelem.tag!s}-{i}")
                # increment counter after <dd> in description list
                if subelem.tag == "dd":
                    i += 1
            # convert elem tag (needs to happen after the rest)
            subelem.tag = "item"
    start = _list_start(elem)
    elem.attrib.pop("start", None)
    if start:
        elem.set("start", start)


def convert_quotes(elem: _Element) -> None:
    "Convert quoted elements while accounting for nested structures."
    # lang on a blockquote names a natural language (embedded tweets): no code marker or code language
    if elem.tag == "blockquote":
        elem.attrib.pop("lang", None)
    # a pre is code if it wraps a single span, carries highlight.js spans or code-like text
    hljs = elem.xpath(".//span[starts-with(@class,'hljs')]") if elem.tag == "pre" else []
    for subelem in hljs:
        subelem.attrib.clear()
    is_code = elem.tag == "pre" and (
        (len(elem) == 1 and elem[0].tag == "span") or bool(hljs) or any(i in (elem.text or "") for i in CODE_INDICATORS)
    )
    # a quote from a <pre> is preformatted text, not a quotation: keep its origin
    if elem.tag == "pre" and not is_code:
        elem.set("rend", "pre")
    elem.tag = "code" if is_code else "quote"


def convert_line_numbered_code(table: _Element) -> None:
    "Replace a table holding line numbers and code by a code element."
    parent = table.getparent()
    rows = table.xpath("./tr|./tbody/tr")
    cells = rows[0].xpath("./td") if len(rows) == 1 else []
    if parent is None or len(cells) != 2:
        return
    numbers, code_cell = cells
    # the first cell only holds consecutive line numbers, one per code line
    nums = " ".join(numbers.itertext()).split()
    if not nums or not nums[0].isdecimal() or nums != [str(int(nums[0]) + i) for i in range(len(nums))]:
        return
    pre = code_cell.find(".//pre")
    if pre is not None:
        lines = pre.text_content().strip("\n").split("\n")
    else:
        lines = [e.text_content() for e in code_cell.iter("div", "p") if e.find(".//div") is None and e.find(".//p") is None]
    if len(lines) != len(nums):
        return
    code = Element("code")
    code.text = "\n".join(lines)
    code.tail = table.tail if (table.tail or "").strip() else None
    parent.replace(table, code)


PERMALINK_CLASSES = frozenset({"headerlink", "doc-anchor"})


def _is_permalink_anchor(element: _Element) -> bool:
    "Whether an <a> inside a heading is a documentation permalink (Sphinx ¶, rustdoc §)."
    target = element.get("href") or ""
    return (
        target.startswith("#") and len(target) > 1 and not PERMALINK_CLASSES.isdisjoint((element.get("class") or "").split())
    )


def convert_headings(elem: _Element) -> None:
    "Add head tags and delete attributes."
    elem.attrib.clear()
    elem.set("rend", elem.tag)
    elem.tag = "head"


def convert_line_breaks(elem: _Element) -> None:
    "Convert <br> and <hr> to <lb>"
    elem.tag = "lb"


def convert_deletions(elem: _Element) -> None:
    'Convert <del>, <s>, <strike> to <del rend="overstrike">'
    elem.tag = "del"
    elem.set("rend", "overstrike")


def convert_details(elem: _Element) -> None:
    "Handle details and summary."
    elem.tag = "div"
    for subelem in elem.iter("summary"):
        subelem.tag = "head"


CONVERSIONS = {
    **dict.fromkeys(("dl", "list", "ol", "ul"), convert_lists),
    **dict.fromkeys(("h1", "h2", "h3", "h4", "h5", "h6"), convert_headings),
    **dict.fromkeys(("br", "hr"), convert_line_breaks),
    **dict.fromkeys(("blockquote", "pre"), convert_quotes),
    **dict.fromkeys(("del", "s", "strike"), convert_deletions),
    "details": convert_details,
}


def convert_link(elem: HtmlElement, base_url: str | None) -> None:
    "Replace link tags and href attributes, delete the rest."
    elem.tag = "ref"
    target = elem.get("href")  # defaults to None
    elem.attrib.clear()
    # javascript: targets are not URLs, keep the link text only
    if target and not target.lstrip().lower().startswith("javascript:"):
        # convert relative URLs
        if base_url:
            target = safe_relative_url(base_url, target) or target
        elem.set("target", target)


def convert_tags(tree: HtmlElement, options: Extractor, url: str | None = None) -> HtmlElement:
    "Simplify markup and convert relevant HTML tags to an XML standard."
    # Documentation permalinks (Sphinx headerlink ¶, rustdoc doc-anchor §) are decoration,
    # not content: drop them before the <a> pass, while their classes still exist. Only
    # same-page fragments qualify, so anchors with an empty or cross-page target stay in
    # place and keep behaving like the empty-anchor case (#1024).
    for elem in tree.iter("h1", "h2", "h3", "h4", "h5", "h6"):
        for subelem in list(elem.iter("a")):
            if _is_permalink_anchor(subelem):
                parent = subelem.getparent()
                delete_element(subelem)
                # an emptied formatting wrapper must not survive and swallow its tail
                while parent is not None and parent is not elem and not parent.text and len(parent) == 0:
                    wrapper = parent
                    parent = wrapper.getparent()
                    delete_element(wrapper)

    # delete links for faster processing
    if not options.links:
        containers = ("div", "li", "p", "table") if options.tables else ("div", "li", "p")
        # necessary for further detection, the tree root does not count as a container
        for elem in tree.iter("a"):
            # the parent settles it for most links
            parent = elem.getparent()
            direct = parent is not None and parent is not tree and parent.tag in containers
            if direct or next(elem.iterancestors(containers), tree) is not tree:
                elem.tag = "ref"
        # strip the rest
        strip_tags(tree, "a")
    else:
        for elem in tree.iter("a", "ref"):
            convert_link(elem, url)

    # Yoast FAQ blocks: question headers are bold but act as titles (#471)
    for elem in tree.iter("strong"):
        if "schema-faq-question" in elem.get("class", ""):
            elem.attrib.clear()
            elem.set("rend", "h3")
            elem.tag = "head"

    # an empty sup/sub carries nothing to raise or lower, and process_node() would later
    # hand it the following text as its own, so the marker would wrap the wrong words.
    # The tail is kept in every focus mode, unlike the pruning of CUT_EMPTY_ELEMS.
    for elem in tree.iter("sub", "sup"):
        if not elem.text and len(elem) == 0:
            delete_element(elem)

    if options.formatting:
        for elem in tree.iter(REND_TAG_MAPPING.keys()):
            elem.attrib.clear()
            elem.set("rend", REND_TAG_MAPPING[elem.tag])  # type: ignore[index]
            elem.tag = "hi"
    else:
        strip_tags(tree, *REND_TAG_MAPPING.keys())

    # <q> is an inline quotation: unwrapped, it stays in its sentence
    strip_tags(tree, "q")

    # code highlighters (Pygments linenos=table, Crayon/Urvanov) lay out code as
    # a one-row table: line numbers in the first cell, code in the second
    for table in list(tree.iter("table")):
        convert_line_numbered_code(table)

    # iterate over all concerned elements
    for elem in tree.iter(CONVERSIONS.keys()):
        CONVERSIONS[elem.tag](elem)  # type: ignore[index]
    # images
    if options.images:
        for elem in tree.iter("img"):
            # <picture>: lxml nests the <img> in the <source> holding the image URLs,
            # or makes it a sibling when the <source /> is closed
            sources = chain(elem.iterancestors("source"), elem.itersiblings("source", preceding=True))
            if image_src(elem) is None and (source := next(sources, None)) is not None:
                for attr in ("srcset", "data-srcset"):
                    if source.get(attr):
                        elem.set(attr, source.get(attr))
            elem.tag = "graphic"
        # move images out of links to prevent duplication/loss
        if options.links:
            for ref in list(tree.iter("ref")):
                graphics = list(ref.iter("graphic"))
                # addnext() would land after the tail text of the link
                for graphic in graphics:
                    if graphic.tail:  # keep the text where the image was
                        prev, parent = graphic.getprevious(), graphic.getparent()
                        if prev is not None:
                            prev.tail = (prev.tail or "") + graphic.tail
                        elif parent is not None:
                            parent.text = (parent.text or "") + graphic.tail
                        graphic.tail = None
                    ref.addprevious(graphic)
                # remove ref if it only contained images (no text),
                # its leftover children (picture, source) would
                # otherwise trigger justext fallback and lose images
                if graphics and not ref.text_content().strip():
                    delete_element(ref)

    return tree


def _html_item_tag(elem: _Element) -> str:
    "Map an internal <item> to <dt> or <dd> inside a description list, else to <li>."
    # the parent <list> comes first in document order: its tag is already converted
    parent = elem.getparent()
    if parent is None or parent.tag != "dl":
        return "li"
    return "dt" if (elem.get("rend") or "").startswith("dt") else "dd"


HTML_CONVERSIONS = {
    "list": lambda elem: {"ol": "ol", "dl": "dl"}.get(elem.get("rend") or "", "ul"),
    "item": _html_item_tag,
    "code": "pre",
    "quote": "blockquote",
    "head": lambda elem: f"h{int(elem.get('rend', 'h3')[1:])}",
    "lb": "br",
    "graphic": "img",
    "ref": "a",
    "hi": lambda elem: HTML_TAG_MAPPING[elem.get("rend", "#i")],
    "row": "tr",
    "cell": lambda elem: "th" if elem.get("role") == "head" else "td",
}


def convert_to_html(tree: _Element) -> _Element:
    "Convert XML to simplified HTML."
    for elem in tree.iter(HTML_CONVERSIONS.keys()):
        conversion = HTML_CONVERSIONS[str(elem.tag)]
        elem.tag = conversion(elem) if callable(conversion) else conversion  # type: ignore[assignment]
        # handle attributes
        if elem.tag == "a":
            elem.set("href", elem.attrib.pop("target", ""))
        elif elem.tag != "img":  # keep <img> src/alt/title and <ol> start; drop everything else
            start = elem.get("start") if elem.tag == "ol" else None
            elem.attrib.clear()
            if start:
                elem.set("start", start)
    tree.tag = "body"
    root = Element("html")
    root.append(tree)
    return root


def build_html_output(document: Document, with_metadata: bool = False) -> str:
    "Convert the document to HTML and return a string."
    body = remove_empty_elements(deepcopy(document.body))
    comments = remove_empty_elements(deepcopy(document.commentsbody))
    if len(comments) or (comments.text or "").strip():
        comments.tag = "section"
        comments.set("class", "comments")
        body.append(comments)
    html_tree = convert_to_html(body)

    if with_metadata:
        head = Element("head")
        for item, value in meta_items(document):
            SubElement(head, "meta", name=item, content=value)
        html_tree.insert(0, head)

    return tostring(html_tree, pretty_print=True, encoding="unicode").strip()
