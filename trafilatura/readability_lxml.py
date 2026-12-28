# pylint:disable-msg=E0611,I1101
"""Minimalistic fork of readability-lxml code

This is a python port of a ruby port of arc90's readability project

http://lab.arc90.com/experiments/readability/

Given a html document, it pulls out the main body text and cleans it up.

Ruby port by starrhorne and iterationlabs
Python port by gfxmonk

For list of contributors see
https://github.com/timbertson/python-readability
https://github.com/buriy/python-readability

License of forked code: Apache-2.0.
"""

import logging
import re
from math import sqrt
from typing import Any

from lxml.etree import iterwalk, tostring
from lxml.html import HtmlElement, fragment_fromstring

from .settings import CONSENT_TOKENS, COOKIE_CONSENT_RE
from .utils import load_html, lru_cache, text_bound, trim
from .xpaths import _alt

LOGGER = logging.getLogger(__name__)


DOT_SPACE = re.compile(r"\.( |$)")


TAG_SCORES = {
    **dict.fromkeys(("div", "article"), 5),
    **dict.fromkeys(("pre", "td", "blockquote"), 3),
    **dict.fromkeys(("address", "ol", "ul", "dl", "dd", "dt", "li", "form", "aside"), -3),
    **dict.fromkeys(("h1", "h2", "h3", "h4", "h5", "h6", "th", "header", "footer", "nav"), -5),
}

REGEXES = {
    # matched against lowercased attributes
    "unlikelyCandidatesRe": re.compile(
        _alt(
            [
                *"combx comment community disqus extra foot header menu remark rss shoutbox sidebar sponsor ad-break agegate pagination pager popup tweet twitter".split(),
                *CONSENT_TOKENS,
            ]
        )
    ),
    # cookie banners go in any case (#1228)
    "consentRe": re.compile(COOKIE_CONSENT_RE),
    "okMaybeItsACandidateRe": re.compile(r"and|article|body|column|content|main|shadow"),
    "positiveRe": re.compile(_alt("article body content entry hentry main page pagination post text blog story".split())),
    "negativeRe": re.compile(
        _alt(
            "button combx comment com- contact figure foot footer footnote form input masthead media meta outbrain promo related scroll shoutbox sidebar sponsor shopping tags tool widget".split()
        )
    ),
}

# block tag prefixes that keep a div from becoming a <p>, anchors are inline
DIV_TO_P_PREFIXES = ("address", "article", "aside", "audio", "blockquote", "dl", "div", "img", "ol", "p", "table", "ul")

FRAME_TAGS = {"body", "html"}

DROPPED_TAGS = ("script", "style", "fencedframe", "iframe", "embed")


def summary_fits(tree: HtmlElement, limit: float) -> bool:
    "Whether the summary text cannot be longer than the limit, markup read as text may grow by entities."
    return text_bound(tree, DROPPED_TAGS, growth=4, limit=limit) <= limit


def text_length(elem: HtmlElement) -> int:
    "Return the length of the element with all its contents."
    return len(trim(elem.text_content()))


@lru_cache(maxsize=4096)
def _attribute_weight(attribute: str) -> int:
    "Score a class or id value, cached since pages repeat the same values."
    attribute = attribute.lower()
    return (-25 if REGEXES["negativeRe"].search(attribute) else 0) + (25 if REGEXES["positiveRe"].search(attribute) else 0)


class Document:
    """Class to build a etree document out of html."""

    __slots__ = ["doc", "min_text_length"]

    def __init__(self, doc: HtmlElement, min_text_length: int = 25) -> None:
        """Generate the document

        :param doc: parsed HTML tree.
        :param min_text_length: Set to a higher value for more precise detection of longer texts.

        The Document class is not re-enterable.
        It is designed to create a new Document() for each HTML file to process it.

        API method:
        .summary() -- cleaned up content
        """
        self.doc = doc
        self.min_text_length = min_text_length

    def summary(self, limit: float = 0) -> str:
        """
        Given a HTML file, extracts the text of the article.
        Gives up early if the text cannot be longer than the limit.

        Warning: It mutates internal DOM representation of the HTML document,
        so it is better to call other API methods before this one.
        """
        for elem in list(self.doc.iter(DROPPED_TAGS)):
            elem.drop_tree()

        # no retry: it would rerun on the same mutated tree
        self.remove_unlikely_candidates()
        if limit and summary_fits(self.doc, limit):
            return "<div/>"
        self.transform_misused_divs_into_paragraphs()
        scores = self.score_paragraphs()
        if scores:
            article = self.get_article(scores, self.scale_scores(scores))
        else:
            LOGGER.debug("No candidate found, returning raw html")
            body = self.doc.find("body")
            article = body if body is not None else self.doc
        return self.sanitize(article)

    def get_article(self, scores: dict[HtmlElement, float], best: HtmlElement) -> HtmlElement:
        # Now that we have the top candidate, look through its siblings for
        # content that might also be related.
        # Things like preambles, content split by ads that we removed, etc.
        threshold = max(10, scores[best] * 0.2)
        # create a new html document with a div
        output = fragment_fromstring("<div/>")
        parent = best.getparent()
        siblings = list(parent) if parent is not None else [best]
        for sibling in siblings:
            append = sibling is best or (scores.get(sibling, 0) >= threshold)
            if not append and sibling.tag == "p":
                link_density = self.get_link_density(sibling)
                text = sibling.text or ""
                append = link_density < 0.25 if len(text) > 80 else link_density == 0 and bool(DOT_SPACE.search(text))
            if append:
                output.append(sibling)
        return output

    def get_link_density(self, elem: HtmlElement) -> float:
        links = elem.findall(".//a")
        return sum(map(text_length, links)) / (text_length(elem) or 1) if links else 0

    def score_paragraphs(self) -> dict[HtmlElement, float]:
        scores: dict[HtmlElement, float] = {}

        for elem in self.doc.iter("p", "pre", "td"):
            parent_node = elem.getparent()
            if parent_node is None:
                continue

            elem_text = trim(elem.text_content())
            elem_text_len = len(elem_text)

            # discard too short paragraphs
            if elem_text_len < self.min_text_length:
                continue

            score = 2 + elem_text.count(",") + min((elem_text_len / 100), 3)
            for node, share in ((parent_node, score), (parent_node.getparent(), score / 2)):
                if node is not None:
                    if node not in scores:
                        scores[node] = self.class_weight(node) + TAG_SCORES.get(str(node.tag).lower(), 0)
                    scores[node] += share

        return scores

    def scale_scores(self, scores: dict[HtmlElement, float]) -> HtmlElement:
        "Scale the scores by link density and return the best candidate."
        for elem in scores:
            scores[elem] *= 1 - self.get_link_density(elem)
        return max(scores, key=scores.__getitem__)

    def class_weight(self, elem: HtmlElement) -> float:
        return sum(_attribute_weight(attribute) for attribute in filter(None, (elem.get("class"), elem.get("id"))))

    def remove_unlikely_candidates(self) -> None:
        verdicts: dict[str, bool] = {}
        unlikely = []
        walker = iterwalk(self.doc, events=("start",))
        for _, elem in walker:
            attrs = f"{elem.get('class', '')} {elem.get('id', '')}"
            if attrs not in verdicts:
                low = attrs.lower()
                verdicts[attrs] = bool(
                    REGEXES["unlikelyCandidatesRe"].search(low)
                    and (REGEXES["consentRe"].search(low) or not REGEXES["okMaybeItsACandidateRe"].search(low))
                )
            if verdicts[attrs] and elem.tag not in FRAME_TAGS and elem is not self.doc:
                unlikely.append(elem)
                walker.skip_subtree()
        for elem in unlikely:
            elem.drop_tree()

    def transform_misused_divs_into_paragraphs(self) -> None:
        for elem in self.doc.findall(".//div"):
            # a div without block descendants becomes a <p>, a link wrapper only if it has loose text
            if not any(str(e.tag).startswith(DIV_TO_P_PREFIXES) for e in elem.iterdescendants("*")) and (
                elem.find(".//a") is None or elem.xpath("text()[normalize-space()]")
            ):
                elem.tag = "p"

        for elem in self.doc.findall(".//div"):
            if elem.text and elem.text.strip():
                p_elem = fragment_fromstring("<p/>")
                p_elem.text, elem.text = elem.text, None
                elem.insert(0, p_elem)

            for pos, child in reversed(list(enumerate(elem))):
                if child.tail and child.tail.strip():
                    p_elem = fragment_fromstring("<p/>")
                    p_elem.text, child.tail = child.tail, None
                    elem.insert(pos + 1, p_elem)
                if child.tag == "br":
                    child.drop_tree()

    def sanitize(self, node: HtmlElement) -> str:
        "Drop headers and blocks that are mostly links, and blocks with next to no text."
        for header in list(node.iter("h1", "h2", "h3", "h4", "h5", "h6")):
            if self.class_weight(header) < 0 or self.get_link_density(header) > 0.33:
                header.drop_tree()

        for elem in list(node.iter("form", "textarea")):
            elem.drop_tree()

        for elem in reversed(list(node.iter("table", "ul", "div", "aside", "header", "footer", "section"))):
            text = elem.text_content()
            if text.count(",") < 10 and (
                (len(trim(text)) < self.min_text_length and elem.find(".//img") is None)
                or self.get_link_density(elem) > (0.5 if self.class_weight(elem) >= 25 else 0.2)
            ):
                elem.drop_tree()

        return tostring(node, encoding=str, method="xml")


# Port of isProbablyReaderable from mozilla/readability.js to Python.
# https://github.com/mozilla/readability
# License of forked code: Apache-2.0.

REGEXPS = {
    "unlikelyCandidates": re.compile(
        r"-ad-|ai2html|banner|breadcrumbs|combx|comment|community|cover-wrap|disqus|extra|footer|gdpr|header|legends|menu|related|remark|replies|rss|shoutbox|sidebar|skyscraper|social|sponsor|supplemental|ad-break|agegate|pagination|pager|popup|yom-remote"
    ),
}

DISPLAY_NONE = re.compile(r"display:\s*none", re.IGNORECASE)


def is_node_visible(node: HtmlElement) -> bool:
    """
    Checks if the node is visible by considering style, attributes, and class.
    """

    if "style" in node.attrib and DISPLAY_NONE.search(node.get("style", "")):
        return False
    if "hidden" in node.attrib:
        return False
    if node.get("aria-hidden") == "true" and "fallback-image" not in node.get("class", ""):
        return False
    return True


def is_probably_readerable(html: HtmlElement, options: dict[str, Any] | None = None) -> bool:
    """
    Decides whether or not the document is reader-able without parsing the whole thing.
    """
    options = options or {}
    doc = load_html(html)
    if doc is None:
        return False

    min_content_length = options.get("min_content_length", 140)
    min_score = options.get("min_score", 20)
    visibility_checker = options.get("visibility_checker", is_node_visible)

    nodes = set(doc.xpath(".//p | .//pre | .//article"))
    nodes.update(node.getparent() for node in doc.xpath(".//div/br"))

    score = 0.0
    for node in nodes:
        if not visibility_checker(node):
            continue

        class_and_id = f"{node.get('class', '')} {node.get('id', '')}".lower()
        if REGEXPS["unlikelyCandidates"].search(class_and_id) and not REGEXES["okMaybeItsACandidateRe"].search(class_and_id):
            continue

        if node.xpath("./parent::li/p"):
            continue

        text_content_length = len(node.text_content().strip())
        if text_content_length < min_content_length:
            continue

        score += sqrt(text_content_length - min_content_length)
        if score > min_score:
            return True

    return False
