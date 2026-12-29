# pylint:disable-msg=E0611
"""
X-Path expressions used to extract or filter the main text content,
and to extract metadata.
"""

import re
from collections.abc import Callable, Sequence
from functools import lru_cache
from typing import Any

from lxml.etree import Element, XPath
from lxml.html import HtmlElement

REGEXP_NS = "http://exslt.org/regular-expressions"


# zero-width test, first character and rest of a token, "|" only within a group
_TOKEN = re.compile(r"(\^|\\b|\(\?<![^)]*\))?([\w -])(?![?*+{])((?:[^|()]|\([^()]*\))*)")


def _alt(tokens: Sequence[str]) -> str:
    """Join tokens into a regex with one branch per first character, which re searches several times faster.
    A test before the first character moves behind it: ^ab -> a(?<=^a)b."""
    if not tokens:  # not an assert: must hold under python -O
        raise ValueError("empty token group would make re:test(...) match everything")
    branches: dict[str, list[str]] = {}
    for token in tokens:
        parts = _TOKEN.fullmatch(token)
        if parts is None:
            raise ValueError(f"token without a plain first character or with a bare |: {token}")
        test, char, rest = parts.groups()
        branches.setdefault(char, []).append((f"(?<={test}{char})" if test else "") + rest)
    return "|".join(char + (f"(?:{'|'.join(rest)})" if len(rest) > 1 else rest[0]) for char, rest in branches.items())


def _xpath(expression: str) -> XPath:
    "Compile an expression that may use re:test()."
    return XPath(expression, namespaces={"re": REGEXP_NS})


def _first_attr(elem: HtmlElement, *names: str) -> str:
    "XPath string(@a|@b): the value of the attribute written first."
    return next((value for name, value in elem.items() if name in names), "")


def matcher(
    tags: tuple[str, ...],
    id_regex: str = "(?!)",
    class_regex: str = "(?!)",
    *,
    lower: bool = False,
    also: Callable[[HtmlElement], Any] | None = None,
    unless: Callable[[HtmlElement], Any] | None = None,
) -> Callable[..., list[HtmlElement]]:
    """Find descendants by id or class, up to `limit` or only those in `among`. Faster than re:test() in an XPath,
    class values repeat within a page and are tested once."""
    in_id, in_class = re.compile(id_regex).search, re.compile(class_regex).search

    def find(tree: HtmlElement, limit: int | None = None, among: list[HtmlElement] | None = None) -> list[HtmlElement]:
        found, verdicts = [], {"": False}
        for elem in tree.iterdescendants(*tags) if among is None else among:
            if among is not None and (elem.tag not in tags or tree not in elem.iterancestors()):
                continue
            elem_id, elem_class = elem.get("id", ""), elem.get("class", "")
            if elem_class not in verdicts:
                verdicts[elem_class] = bool(in_class(elem_class.lower() if lower else elem_class))
            if (
                verdicts[elem_class]
                or (elem_id and in_id(elem_id.lower() if lower else elem_id))
                or (also is not None and also(elem))
            ) and not (unless is not None and unless(elem)):
                found.append(elem)
                if len(found) == limit:
                    break
        return found

    return find


### 1. CONTENT

# Content-area token vocabulary for BODY_XPATH, grouped per stage, composed via _alt() into the
# re:test(...) alternations below.
_ARTICLE_CONTENT_ID_TOKENS = (
    "entry-content",
    "article-content",
    "art-content",
    "article__content",
    "article(?:-|__)?body",
    "articleBody",
    "body-text",
)
_ARTICLE_CONTENT_CLASS_TOKENS = (
    "post[-_]text",
    "post-body",
    "post-?entry",
    "post[-_]?content",
    "postContent",
    "article-?text",
    "articleText",
    "entry-content",
    "page-content",
    "text-content",
    "article-content",
    "art-content",
    "article__content",
    "article(?:-|__)?body",
    "articleBody",
    "ArticleContent",
    "body-text",
    "article__container",
)
_STORY_ID_TOKENS = ("^primary", "story-body")
_STORY_CLASS_TOKENS = (
    "f(?i:ulltext)",
    "F(?i:ulltext)",
    "^article ",
    "story-?content",
    "theme-content",
    "blog-content",
    "section-content",
    "single-content",
    "single-post",
    "main-column",
    "wpb_text_column",
    "story-body",
    "field-body",
)
_MAIN_CONTENT_ID_TOKENS = ("content-main", "content-body", "contentBody", "main-[Cc]ontent", "Main-[Cc]ontent")
_MAIN_CONTENT_CLASS_TOKENS = ("content[-_]main", "content(?:-|__)body", "main-[Cc]ontent", "Main-[Cc]ontent")

_FRAME_TAGS = ("article", "div", "main", "section")
BODY_XPATH: list[Callable[..., Any]] = [
    matcher(
        _FRAME_TAGS,
        _alt((r"^articleContent\Z", *_ARTICLE_CONTENT_ID_TOKENS)),
        _alt((r"^post\Z", r"^entry\Z", *_ARTICLE_CONTENT_CLASS_TOKENS)),
        also=lambda elem: elem.get("itemprop") == "articleBody",
    ),
    # (…)[1] = first occurrence
    _xpath("(.//article)[1]"),
    matcher(
        _FRAME_TAGS,
        _alt((r"^article\Z", r"^story\Z", *_STORY_ID_TOKENS)),
        _alt((r"^text\Z", r"^story\Z", *_STORY_CLASS_TOKENS)),
        also=lambda elem: elem.get("role") == "article",
    ),
    matcher(
        _FRAME_TAGS,
        _alt((r"^content\Z", *_MAIN_CONTENT_ID_TOKENS)),
        _alt((r"^content\Z", *_MAIN_CONTENT_CLASS_TOKENS)),
    ),
    # not class or id "main...": often a menu or a header, the region frame does better
    _xpath("(.//main|.//*[self::article or self::div or self::section][@role='main'])[1]"),
]


_COMMENT_TAGS = ("div", "list", "section")
_COMMENT_LIST_RE = re.compile("comment-?list")
_COMMENT_START_RE = re.compile("^comment[s-]")
# any of the tokens below: most pages have none
COMMENTS_HINT = matcher(_COMMENT_TAGS, "comment|^(?:comol|disqus_thread)", "omment")
COMMENTS_XPATH = [
    matcher(
        _COMMENT_TAGS,
        class_regex="comment-page|comments-content|post-comments",
        also=lambda elem: _COMMENT_LIST_RE.search(_first_attr(elem, "id", "class")),
    ),
    matcher(
        _COMMENT_TAGS,
        class_regex="^Comments|article-comments",
        also=lambda elem: _COMMENT_START_RE.search(_first_attr(elem, "id", "class")),
    ),
    matcher(_COMMENT_TAGS, "^(?:comol|disqus_thread|dsq-comments)"),
    matcher(("div", "section"), class_regex="comment"),
]

_COMMENTS_ID = "^(?:[Cc]omment(?!ary)|comol|disqus_thread|dsq-comments)"
_COMMENTS_CLASS = _alt(("^comment(?!ary)", "^Comment(?!ary)", "article-comments", "post-comments"))
# a <section> whose class token ends in "-comments" is a comment section ("story-comments"), unless it is a state
# class ("has-comments"); a div or a list may hold the main text or the comments themselves ("columnContainer-comments")
_COMMENTS_SECTION_RE = re.compile(r"(?:^|\s)(?!(?:has|no|with|show|open|closed)-)\w+-comments(?:\s|$)")


def _comments_section(elem: HtmlElement) -> bool:
    return elem.tag == "section" and _COMMENTS_SECTION_RE.search(elem.get("class", "")) is not None


REMOVE_COMMENTS_XPATH = [matcher((*_COMMENT_TAGS, "details"), _COMMENTS_ID, _COMMENTS_CLASS, also=_comments_section)]
# plus ol/ul comment lists
REMOVE_COMMENTS_AND_LISTS_XPATH = [
    matcher(
        (*_COMMENT_TAGS, "details", "ol", "ul"),
        _COMMENTS_ID,
        _COMMENTS_CLASS,
        also=_comments_section,
        unless=lambda elem: elem.find(".//h1") is not None,
    )
]

_ZOX_REGEX = "mvp-post-add-(?:box|wrap)"
# OVERALL_DISCARD_XPATH's "share-" token matches these already, but its "widget" token
# also matches the article body ("elementor-widget")
_SHARE_BUTTONS = "elementor-share-buttons"


def _holds_title(elem: HtmlElement) -> bool:
    "Infinite-scroll shell with an h1, or the first h2 if no h1 exists in the document."
    if re.search(_ZOX_REGEX, elem.get("id", "")) or re.search(f"{_ZOX_REGEX}|{_SHARE_BUTTONS}", elem.get("class", "")):
        return False
    if elem.find(".//h1") is not None:
        return True
    root = elem.getroottree().getroot()
    title = root.find(".//h2")
    return title is not None and elem in title.iterancestors() and root.find(".//h1") is None


# Raw-tree prune, kept out of OVERALL_DISCARD_XPATH because its over-pruning guard would revert it.
# Zox News follow-up boxes and share buttons always go, infinite-scroll shells unless they hold the title.
RAW_TREE_PRUNE_XPATH = [
    matcher(
        ("aside", "div", "section"),
        f"{_ZOX_REGEX}|infinite-?scroll",
        f"{_ZOX_REGEX}|infinite-?scroll|{_SHARE_BUTTONS}",
        unless=_holds_title,
    )
]


# Boilerplate tokens for OVERALL_DISCARD_XPATH, tested on id and class alike.
_DISCARD_BOTH_TOKENS = (
    # share, newsletter, tags
    *("^shar", "social", "newsletter", "syndication", "tags"),
    # interface, author
    *("sidebar", "banner", "bread-?crumb", "button", "footer", "Footer", "author"),
)
_DISCARD_ID_TOKENS = ("share", "Share", "nav", "Nav", "menu", "related", "premium", "^ad-")
_DISCARD_CLASS_TOKENS = (
    # navigation
    *("^nav", "^post-nav", "^ZendeskForm", "subnav", "avigation", "navbox", "menu", "bar"),
    # ads, "adv" alone: "advert-placement" wrappers hold the story between their slots
    *(
        " ad ",
        "-ad-",
        "^ad-",
        " ad-",
        "^adv(?:$| )",
        " adv(?:$| )",
        "outbrain",
        "taboola",
        "criteo",
        "widget",
    ),
    r"(?<!\S)js-ad(?:-?block|checker)(?:-notice|-screen)?(?:\s|$)",
    r"(?<!\S)ad(?:-?block|checker)(?:-notice|-screen)?(?:\s|$)",
    # share, embeds and players, but not Webflow's "w-embed" blocks: custom HTML such as article tables
    *("share-", "sociable", r"(?<!\bw-)embed", "udio-?[Pp]layer", "video-js"),
    *("now[-_][Pp]laying", "Now[-_][Pp]laying", "NowPlaying"),
    # consent, "cookie" not on ids: section anchors on pages about cookies
    *("cookie", "consent", "modal-content", "permission"),
    # related content
    *("elated", "next-", "-stories", "most-popular", "more-on"),
    # metadata
    *("byline", "Byline", "tag-list", "meta", "rating", "attachment", "timestamp", "user-info", "user-profile"),
    # interface
    *("slide", "viewport", "overlay", "options", "obfuscated"),
    r"(?<!\S)preferred-source(?:\s|$)",
    r"(?<!\S)siu-preferred-source(?:\s|$)",
    # single sites
    *("mol-factbox", r"\byin", "zlylin", "nfoline", "_dayin", "-dayin"),
)
_DISCARD_ID_RE = re.compile(_alt(_DISCARD_BOTH_TOKENS + _DISCARD_ID_TOKENS))
_DISCARD_CLASS_RE = re.compile(_alt(_DISCARD_BOTH_TOKENS + _DISCARD_CLASS_TOKENS))
_HIDDEN_CLASS_RE = re.compile(
    _alt(("^reply-", "^hide-", "nocomments", "-reply-", "message", "akismet", "-hide-", " hidden", " hide", "noprint"))
)
_HIDDEN_STYLE_RE = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.IGNORECASE)
_HIDDEN_ID_RE = re.compile("^reply-|reader-comments|akismet|hidden")
# class values repeat within a page
_discard_class = lru_cache(maxsize=4096)(_DISCARD_CLASS_RE.search)
_hidden_class = lru_cache(maxsize=4096)(_HIDDEN_CLASS_RE.search)


_DISCARD_TAGS = ("div", "item", "list", "p", "section", "span")


# In Python because it runs on every element: re:test() is a slow callback.
def _discard(tree: HtmlElement) -> list[HtmlElement]:
    "Navigation, ads, share bars, footers and the like, hidden elements and comment leftovers."
    found = []
    for elem in tree.iterdescendants("*"):
        names = elem.keys()
        if not names:
            continue
        elem_id = elem.get("id") if "id" in names else None
        elem_class = elem.get("class") if "class" in names else None
        if (
            (elem_class and _hidden_class(elem_class))
            or ("aria-hidden" in names and elem.get("aria-hidden") == "true")
            # not overflow:hidden, a layout property
            or ("style" in names and (style := elem.get("style")) and _HIDDEN_STYLE_RE.search(style))
            or (elem_id and _HIDDEN_ID_RE.search(elem_id))
            or (
                elem.tag in _DISCARD_TAGS
                and (
                    (elem_class and _discard_class(elem_class))
                    or (elem_id and _DISCARD_ID_RE.search(elem_id))
                    or ("role" in names and (role := elem.get("role")) and "nav" in role.replace("N", "n"))
                )
            )
        ):
            found.append(elem)
    return found


OVERALL_DISCARD_XPATH: list[Callable[[HtmlElement], list[HtmlElement]]] = [_discard]

# Cookie/consent banners: anchored compounds and CMP vendors. Bare 'cookie'/'consent' also match body
# classes (cookies-not-set) and content about cookies, role/aria-hidden/display:none overfit WCXB dev.
CONSENT_TOKENS = (
    "cookie[-_]?(?:banner|bar|consent|law|notice|policy|description)",
    "notice[-_]{0,2}cookie",
    "consent[-_]?(?:banner|manager|sdk)",
    *("borlabs", "cookiebot", "cmplz", "onetrust", "moove[-_]?gdpr"),
)
COOKIE_CONSENT_RE = _alt(CONSENT_TOKENS)
# baseline()/html2txt() and the justext walker. page_text() also measures the page with it for the
# recall escalation (core.py): re-run the full benchmark suite before changing it.
BASIC_CLEAN_TAGS = ("aside", "fencedframe", "footer", "script", "style", "svg", "template")
BASIC_CLEAN_XPATH = matcher(
    ("*",),
    COOKIE_CONSENT_RE,
    COOKIE_CONSENT_RE,
    lower=True,
    also=lambda elem: elem.tag == "div" and "footer" in _first_attr(elem, "class", "id"),
)


# the following conditions focus on extraction precision
_TEASER, _CAPTION = "teaser|Teaser", "caption"
TEASER_DISCARD_XPATH = [matcher(_DISCARD_TAGS, _TEASER, _TEASER)]


_BOTTOM_LINK_RE = re.compile(_alt((r"(?<!\S)bottom", r"(?<!\S)link(?:\s|$)", r"bottom(?:\s|$)")))
PRECISION_DISCARD_XPATH: list[Callable[[HtmlElement], Any]] = [
    _xpath(""".//header"""),
    # 'link' matched as a whole class token, not a substring (that dropped permalink/headline-link/
    # etc.); still drops class="link" (guarded by test_precision_recall).
    # 'bottom' must start or end a token: page-bottom chrome is named 'bottom'/'bottom-bar'/
    # 'article-bottom', whereas a mid-token 'bottom' is a CSS spacing utility
    # ('Padding-bottom-lg-30', 'border-bottom-0') that layout wrappers put on real content.
    matcher(_DISCARD_TAGS, also=lambda elem: _BOTTOM_LINK_RE.search(_first_attr(elem, "id", "class"))),
]


DISCARD_IMAGE_ELEMENTS = [matcher(_DISCARD_TAGS, _CAPTION, _CAPTION)]
# both in one walk
CAPTION_TEASER_DISCARD_XPATH = [matcher(_DISCARD_TAGS, f"{_CAPTION}|{_TEASER}", f"{_CAPTION}|{_TEASER}")]


_REPLY_RE = re.compile("^reply-|akismet")
COMMENTS_DISCARD_XPATH = [
    matcher(
        ("*",),
        class_regex="comments-title|nocomments|-reply-|message|signin",
        also=lambda elem: (
            elem.tag in ("cite", "quote")
            or _HIDDEN_STYLE_RE.search(elem.get("style", ""))
            or (elem.tag in ("div", "section") and elem.get("id", "").startswith("respond"))
            or _REPLY_RE.search(_first_attr(elem, "id", "class"))
        ),
    )
]


# comment text held directly in divs
COMMENTS_DIV_TEXT_XPATH = _xpath(".//div[not(.//div or .//p or .//list)][string-length(normalize-space()) >= 80]")


### 2. METADATA


# the order or depth of XPaths could be changed after exhaustive testing
# Python ports of the author XPaths (re:test() callbacks are slow).
# Unlike "//" XPaths, they skip document-level siblings of the root.
AUTHOR_DISCARD_ID = re.compile("^comments|comment-?list|ProductReviews")
AUTHOR_DISCARD_CLASS = re.compile(
    "^[Cc]omments|commentlist|comments-list|sidebar|is-hidden|quote|embedly-instagram|"
    "article-(?:share|support)|print|category|meta-date|meta-reviewer"
)
AUTHOR_CLASS_SPECIFIC = re.compile("author[- ]?name|AuthorName|authorName")
AUTHOR_ID_GENERIC = re.compile("author|zuozhe|bianji|xiaobian")
AUTHOR_CLASS_GENERIC = re.compile("author|channel-name|zuozhe|bianji|xiaobian|submitted-by|posted-by|journalist-name")
AUTHOR_ID_ANY = re.compile("[Aa]uthor")
AUTHOR_CLASS_ANY = re.compile("[Aa]uthor|screenname|writer|[Bb]yline")


def _author_specific(tree: HtmlElement) -> list[HtmlElement]:
    "Specific and almost specific author markers."
    return [
        elem
        for elem in tree.iter("a", "address", "div", "link", "p", "span", "strong", "author")
        if elem.tag == "author"
        or elem.get("rel") == "author"
        or elem.get("id") == "author"
        or elem.get("class") == "author"
        or elem.get("itemprop") == "author name"
        or elem.get("data-testid") in ("AuthorCard", "AuthorURL")
        or AUTHOR_CLASS_SPECIFIC.search(elem.get("class", ""))
    ]


def _author_generic(tree: HtmlElement) -> list[HtmlElement]:
    "Almost generic and generic author markers, last ones not common."
    return [
        elem
        for elem in tree.iter("a", "div", "h3", "h4", "p", "span")
        if elem.get("class") in ("byline", "username", "byl", "BBL")
        or "author" in elem.get("itemprop", "")
        or AUTHOR_ID_GENERIC.search(elem.get("id", ""))
        or AUTHOR_CLASS_GENERIC.search(elem.get("class", ""))
    ]


def _author_any(tree: HtmlElement) -> list[HtmlElement]:
    "Last resort: any element."
    return [
        elem
        for elem in tree.iter(Element)
        if "Byline" in elem.get("data-component", "")
        or "author" in elem.get("itemprop", "")
        or AUTHOR_ID_ANY.search(elem.get("id", ""))
        or AUTHOR_CLASS_ANY.search(elem.get("class", ""))
    ]


def _author_discard(tree: HtmlElement) -> list[HtmlElement]:
    "Comments, titles, dates and other sections misleading author detection."
    return [
        elem
        for elem in tree.iter("a", "div", "section", "span")
        if elem.get("class") in ("title", "date")
        or AUTHOR_DISCARD_ID.search(elem.get("id", ""))
        or AUTHOR_DISCARD_CLASS.search(elem.get("class", ""))
        or "Figure" in elem.get("data-component", "")
    ]


AUTHOR_XPATHS: list[Callable[[HtmlElement], list[HtmlElement]]] = [_author_specific, _author_generic, _author_any]
AUTHOR_DISCARD_XPATHS: list[Callable[[HtmlElement], Any]] = [_author_discard, _xpath("//time|//figure")]


# links under a block: /descendant::a walks each block once, whereas //a expands to
# descendant-or-self::node()/child::a and libxml2 merges every node with a duplicate check,
# quadratic on pages with many matching blocks (grids of div.row)
CATEGORIES_XPATHS = [
    _xpath(
        """
        //div[
        (@class and re:test(@class, '^(?:post-?info|post-?meta|meta|entry-meta|entry-info|entry-utility)')) or
        starts-with(@id, 'postpath')]/descendant::a[@href]
        """,
    ),
    _xpath("""//p[starts-with(@class, 'postmeta') or starts-with(@class, 'entry-categories') or
     @class='postinfo' or @id='filedunder']/descendant::a[@href]"""),
    _xpath("""//footer[starts-with(@class, 'entry-meta') or starts-with(@class, 'entry-footer')]/descendant::a[@href]"""),
    _xpath("""//*[self::li or self::span][@class='post-category' or @class='postcategory' or
     @class='entry-category' or contains(@class, 'cat-links')]/descendant::a[@href]"""),
    _xpath("""//header[@class='entry-header']/descendant::a[@href]"""),
    _xpath("""//div[@class='row' or @class='tags']/descendant::a[@href]"""),
]


TAGS_XPATHS = [
    _xpath("""//div[@class='tags']/descendant::a[@href]"""),
    _xpath("""//p[starts-with(@class, 'entry-tags')]/descendant::a[@href]"""),
    _xpath(
        """//div[@class='row' or @class='jp-relatedposts' or @class='entry-utility' or
    (@class and re:test(@class, '^(?:tag|postmeta|meta)'))]/descendant::a[@href]""",
    ),
    _xpath("""//*[@class='entry-meta' or contains(@class, 'topics') or
     contains(@class, 'tags-links')]/descendant::a[@href]"""),
]


TITLE_XPATHS = [
    _xpath(
        """
        //*[self::h1 or self::h2][
        (@class and re:test(@class, '(?:post-|entry-|article-|post__)title|headline')) or
        contains(@id, 'headline') or contains(@itemprop, 'headline')]
        """,
    ),
    _xpath("""//*[@class='entry-title' or @class='post-title']"""),
    _xpath("""//*[self::h1 or self::h2 or self::h3][
    contains(@class, 'title') or contains(@id, 'title')]"""),
]
