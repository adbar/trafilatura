# pylint:disable-msg=E0611
"""
X-Path expressions used to extract or filter the main text content,
and to extract metadata.
"""

import re
from collections.abc import Callable
from typing import Any

from lxml.etree import Element, XPath
from lxml.html import HtmlElement

REGEXP_NS = "http://exslt.org/regular-expressions"
# re:test() is a Python callback even on a missing attribute: "(@id and re:test(@id, ...))" skips
# it (up to -30% per expression). Left out where it measured slower (COMMENTS_XPATH[0:2], PRECISION_DISCARD_XPATH[1]).


def _alt(tokens: tuple[str, ...]) -> str:
    "Join concept tokens into a regex alternation; reject an empty group (would match every element)."
    if not tokens:  # not an assert: must hold under python -O
        raise ValueError("empty token group would make re:test(...) match everything")
    return "|".join(tokens)


### 1. CONTENT

# Content-area token vocabulary for BODY_XPATH, grouped per stage, composed via _alt() into the
# re:test(...) alternations below.
_ARTICLE_CONTENT_ID_TOKENS = (
    "(?:entry|article|art)-content",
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
    "post_inner_wrapper",
    "article-?text",
    "articleText",
    "(?:entry|page|text|article|art)-content",
    "article__content",
    "article(?:-|__)?body",
    "articleBody",
    "ArticleContent",
    "body-text",
    "article__container",
)
_STORY_ID_TOKENS = ("^primary", "story-body")
_STORY_CLASS_TOKENS = (
    "^article ",
    "post-bodycopy",
    "story-?content",
    "(?:theme|blog|section|single)-content",
    "single-post",
    "main-column",
    "wpb_text_column",
    "story-body",
    "field-body",
)
_MAIN_CONTENT_ID_TOKENS = ("content-main", "content-body", "contentBody")
_MAIN_CONTENT_CLASS_TOKENS = ("content[-_]main", "content(?:-|__)body")

# Stage 2 of BODY_XPATH, named so that the main extractor can widen it in recall mode (#1245).
ARTICLE_XPATH = XPath("(.//article)[1]")

BODY_XPATH = [
    XPath(
        f"""
        .//*[self::article or self::div or self::main or self::section][
        @class='post' or @class='entry' or
        @itemprop='articleBody' or @id='articleContent' or
        (@id and re:test(@id, '{_alt(_ARTICLE_CONTENT_ID_TOKENS)}')) or
        (@class and re:test(@class, '{_alt(_ARTICLE_CONTENT_CLASS_TOKENS)}'))
        ][1]
        """,
        namespaces={"re": REGEXP_NS},
    ),
    # (…)[1] = first occurrence
    ARTICLE_XPATH,
    XPath(
        f"""
        (.//*[self::article or self::div or self::main or self::section][
        @role='article' or
        @id='article' or @id='story' or
        @class='postarea' or @class='art-postcontent' or @class='text' or @class='cell' or @class='story' or
        (@id and re:test(@id, '{_alt(_STORY_ID_TOKENS)}')) or
        (@class and re:test(@class, 'fulltext', 'i')) or
        (@class and re:test(@class, '{_alt(_STORY_CLASS_TOKENS)}'))
        ])[1]
        """,
        namespaces={"re": REGEXP_NS},
    ),
    XPath(
        f"""
        (.//*[self::article or self::div or self::main or self::section][
        @id='content' or @class='content' or
        (@id and re:test(@id, '{_alt(_MAIN_CONTENT_ID_TOKENS)}')) or
        (@class and re:test(@class, '{_alt(_MAIN_CONTENT_CLASS_TOKENS)}')) or
        contains(translate(@id, 'CM','cm'), 'main-content') or contains(translate(@class, 'CM','cm'), 'main-content') or
        contains(translate(@class, 'CP','cp'), 'page-content')
        ])[1]
        """,
        namespaces={"re": REGEXP_NS},
    ),
    XPath(
        """
        (.//*[self::article or self::div or self::section][
        starts-with(@class, 'main') or starts-with(@id, 'main') or starts-with(@role, 'main')])[1]|(.//main)[1]
        """
    ),
]
# starts-with(@id, "article") or
# or starts-with(@id, "story") or contains(@class, "story")
# starts-with(@class, "content ") or contains(@class, " content")
# '//div[contains(@class, "text") or contains(@class, "article-wrapper") or contains(@class, "content-wrapper")]',
# '//div[contains(@class, "article-wrapper") or contains(@class, "content-wrapper")]',
# |//*[self::article or self::div or self::main or self::section][contains(@class, "article") or contains(@class, "Article")]
# @id="content"or @class="content" or @class="Content"
# or starts-with(@class, 'post ')
# './/span[@class=""]', # instagram?


COMMENTS_XPATH = [
    XPath(
        """
        .//*[self::div or self::list or self::section][
        re:test(@id|@class, 'comment-?list') or
        re:test(@class, 'comment-page|comments-content|post-comments')]
        """,
        namespaces={"re": REGEXP_NS},
    ),
    XPath(
        """
        .//*[self::div or self::section or self::list][
        re:test(@id|@class, '^comment[s-]') or
        re:test(@class, '^Comments|article-comments')]
        """,
        namespaces={"re": REGEXP_NS},
    ),
    XPath(
        """
        .//*[self::div or self::section or self::list][
        (@id and re:test(@id, '^(?:comol|disqus_thread|dsq-comments)'))]
        """,
        namespaces={"re": REGEXP_NS},
    ),
    XPath(
        """
        .//*[self::div or self::section][
        starts-with(@id, 'social') or contains(@class, 'comment')]
        """
    ),
]
# or contains(@class, 'Comments')

_COMMENTS_ID = "[Cc]omment(?!ary)|comol"
_COMMENTS_CLASS = "^[Cc]omment(?!ary)|(?:article|post)-comments"
# a <section> whose class token ends in "-comments" is a comment section ("story-comments"), unless it is a state
# class ("has-comments"); a div or a list may hold the main text or the comments themselves ("columnContainer-comments")
_COMMENTS_SECTION_CLASS = "(?:^|\\s)(?!(?:has|no|with|show|open|closed)-)\\w+-comments(?:\\s|$)"
REMOVE_COMMENTS_XPATH = [
    XPath(
        f"""
        .//*[self::div or self::list or self::section or self::details][
        (@id and re:test(@id, '^(?:{_COMMENTS_ID}|disqus_thread|dsq-comments)')) or
        (@class and re:test(@class, '{_COMMENTS_CLASS}')) or
        (self::section and @class and re:test(@class, '{_COMMENTS_SECTION_CLASS}'))]
        """,
        namespaces={"re": REGEXP_NS},
    )
]
# plus ol/ul comment lists, without the disqus ids, in one tree walk
REMOVE_COMMENTS_AND_LISTS_XPATH = [
    XPath(
        f"""
        .//*[self::div or self::list or self::section or self::details or self::ol or self::ul][
        (@id and re:test(@id, '^(?:{_COMMENTS_ID}|disqus_thread|dsq-comments)')) or
        (@class and re:test(@class, '{_COMMENTS_CLASS}')) or
        (self::section and @class and re:test(@class, '{_COMMENTS_SECTION_CLASS}'))][
        not(self::ol or self::ul) or (@id and re:test(@id, '^(?:{_COMMENTS_ID})')) or (@class and re:test(@class, '{_COMMENTS_CLASS}'))][
        not(.//h1)]
        """,
        namespaces={"re": REGEXP_NS},
    )
]
# or self::span
# or contains(@class, 'comment') or contains(@id, 'comment')

# Raw-tree prune, kept out of OVERALL_DISCARD_XPATH because its over-pruning guard would revert it.
RAW_TREE_PRUNE_XPATH = [
    # Keep an infinite-scroll shell holding an h1, or the first h2 if no h1
    # exists in the document. Always remove Zox News follow-up boxes.
    XPath(
        """
        .//*[self::div or self::section or self::aside][
        (@id and re:test(@id, 'mvp-post-add-(?:box|wrap)|infinite-?scroll')) or
        (@class and re:test(@class, 'mvp-post-add-(?:box|wrap)|infinite-?scroll'))][
        (@id and re:test(@id, 'mvp-post-add-(?:box|wrap)')) or
        (@class and re:test(@class, 'mvp-post-add-(?:box|wrap)')) or
        (not(.//h1) and not(.//h2[not(//h1) and not(preceding::h2)]))]
        """,
        namespaces={"re": REGEXP_NS},
    ),
    # OVERALL_DISCARD_XPATH's "share-" token matches these already, but its "widget" token
    # also matches the article body ("elementor-widget")
    XPath(".//*[self::div or self::section or self::aside][contains(@class, 'elementor-share-buttons')]"),
]


# OVERALL_DISCARD_XPATH boilerplate token vocabulary, grouped by concept, composed via _alt()
# below. _LEGACY_SITE_* = single-site/legacy tokens (provenance + per-token audit in memory).
_SHARE_SOCIAL_ID_CLASS_TOKENS = ("^shar", "social", "viral")
_NEWSLETTER_ID_CLASS_TOKENS = ("newsletter", "syndication")
_CONSENT_ID_CLASS_TOKENS = ("cookie",)
_TAGS_ID_CLASS_TOKENS = ("tags",)
_UI_CHROME_ID_CLASS_TOKENS = ("sidebar", "banner", "bread-?crumb", "button")
_AUTHOR_ID_CLASS_TOKENS = ("author",)

_LEGACY_SITE_ID_TOKENS = ("^(?:jp-|dpsp-content)", "bmdh")
_FOOTER_ID_TOKENS = ("footer", "Footer")
_SHARE_ID_TOKENS = ("share", "Share")
_NAV_ID_TOKENS = ("nav", "Nav", "menu")
_RELATED_ID_TOKENS = ("related",)
_UI_CHROME_ID_TOKENS = ("message-container",)
_PAYWALL_ID_TOKENS = ("premium",)
_AD_ID_TOKENS = ("^ad-",)

_NAV_CLASS_TOKENS = ("^(?:nav|post-nav|ZendeskForm)", "subnav", "avigation", "navbar", "navbox", "menu", "bar")
_AD_CLASS_TOKENS = (
    " ad ",
    "-ad-",
    "(?:^| )ad-",
    "dfp[Aa]d",
    # the class "adv" alone: "advert-placement" wrappers hold the story between their slots
    "(?:^| )adv(?:$| )",
    r"(?:^|\s)(?:js-)?(?:ad-?block|adchecker)(?:-notice|-screen)?(?:\s|$)",
    "outbrain",
    "taboola",
    "criteo",
    "paid-?content",
    "widget",
)
_FOOTER_CLASS_TOKENS = ("footer", "Footer")
_AUTHOR_CLASS_TOKENS = ("byline", "Byline")
_SHARE_CLASS_TOKENS = ("share-", "sociable", "embedded", "embed", "udio-?[Pp]layer")
_TAGS_CLASS_TOKENS = ("tag-list",)
_CONSENT_CLASS_TOKENS = ("consent", "modal-content", "permission")
_RELATED_CLASS_TOKENS = ("elated", "next-", "-stories", "most-popular", "more-on")
_UI_META_CLASS_TOKENS = (
    "meta",
    "rating",
    "attachment",
    "timestamp",
    "user-info",
    "user-profile",
    "-icon",
    "article-infos",
    "message-container",
    "slide",
    "viewport",
    "overlay",
)
_MISC_CLASS_TOKENS = ("options", "expand", "obfuscated", "blurred", r"(?:^|\s)(?:siu-)?preferred-source(?:\s|$)")
_MEDIA_CLASS_TOKENS = ("video-js", "[Nn]ow[-_][Pp]laying|NowPlaying")
_LEGACY_SITE_CLASS_TOKENS = ("mol-factbox", r"\byin", "zlylin", "nfoline", "[_-]dayin")

# id/class concept tokens, checked on BOTH attributes in the xpath below. NOTE re:test(@id|@class,...)
# tests only the SOURCE-FIRST attribute (XPath string(node-set)=first node), so each is applied
# per-attribute. 'cookie' (_CONSENT_ID_CLASS_TOKENS) is deliberately kept first-attr-only (via the
# @id|@class clause): pages ABOUT cookies carry the token on real content, so both-attr over-discards.
_OVERALL_DISCARD_BOTH_TOKENS = (
    _SHARE_SOCIAL_ID_CLASS_TOKENS
    + _NEWSLETTER_ID_CLASS_TOKENS
    + _TAGS_ID_CLASS_TOKENS
    + _UI_CHROME_ID_CLASS_TOKENS
    + _AUTHOR_ID_CLASS_TOKENS
)
_OVERALL_DISCARD_ID_TOKENS = (
    _LEGACY_SITE_ID_TOKENS
    + _FOOTER_ID_TOKENS
    + _SHARE_ID_TOKENS
    + _NAV_ID_TOKENS
    + _RELATED_ID_TOKENS
    + _UI_CHROME_ID_TOKENS
    + _PAYWALL_ID_TOKENS
    + _AD_ID_TOKENS
)
_OVERALL_DISCARD_CLASS_TOKENS = (
    _NAV_CLASS_TOKENS
    + _AD_CLASS_TOKENS
    + _FOOTER_CLASS_TOKENS
    + _AUTHOR_CLASS_TOKENS
    + _SHARE_CLASS_TOKENS
    + _TAGS_CLASS_TOKENS
    + _CONSENT_CLASS_TOKENS
    + _RELATED_CLASS_TOKENS
    + _UI_META_CLASS_TOKENS
    + _MISC_CLASS_TOKENS
    + _MEDIA_CLASS_TOKENS
    + _LEGACY_SITE_CLASS_TOKENS
)

_DISCARD_TAGS = ("div", "item", "list", "p", "section", "span")
_DISCARD_COOKIE_RE = re.compile(_alt(_CONSENT_ID_CLASS_TOKENS))
_DISCARD_ID_RE = re.compile(_alt(_OVERALL_DISCARD_BOTH_TOKENS + _OVERALL_DISCARD_ID_TOKENS))
_DISCARD_CLASS_RE = re.compile(_alt(_OVERALL_DISCARD_BOTH_TOKENS + _OVERALL_DISCARD_CLASS_TOKENS))
_HIDDEN_CLASS_RE = re.compile(
    "^hide-|comments-title|nocomments|-reply-|message|akismet|suggest-links|-hide-|hide-print| hidden| hide|noprint|notloaded"
)


def _first_of(elem: HtmlElement, first: str, first_value: str | None, second: str, second_value: str | None) -> str | None:
    "The value XPath gives to @first|@second: that of whichever attribute comes first in the source."
    if first_value is None or second_value is None:
        return first_value if second_value is None else second_value
    names = elem.keys()
    return first_value if names.index(first) < names.index(second) else second_value


# The two expressions below run on every element of every page. Written as XPath, each re:test()
# is a Python callback per element; testing the attributes in Python selects the same elements in
# a fraction of the time. Class values repeat within a page, so their verdicts are cached per call.
def _discard_boilerplate(tree: HtmlElement) -> list[HtmlElement]:
    "Navigation, ads, share bars, footers and the like: .//*[self::div or ... or self::span][...]"
    found = []
    class_verdicts: dict[str, bool] = {}
    for elem in tree.iterdescendants(_DISCARD_TAGS):
        elem_id, elem_class = elem.get("id"), elem.get("class")
        if elem_class is not None:
            verdict = class_verdicts.get(elem_class)
            if verdict is None:
                verdict = class_verdicts[elem_class] = bool(_DISCARD_CLASS_RE.search(elem_class))
            if verdict:
                found.append(elem)
                continue
        if elem_id is not None and _DISCARD_ID_RE.search(elem_id):
            found.append(elem)
            continue
        role = elem.get("role")
        component = elem.get("data-component")
        if (
            elem.get("data-lp-replacement-content") is not None
            # contains(translate(@role, 'N', 'n'), 'nav')
            or (role is not None and "nav" in role.replace("N", "n"))
            or (component is not None and "MostPopularStories" in component)
            # re:test(@id|@class, 'cookie'): only the attribute written first, see the note above
            or (
                (elem_id is not None or elem_class is not None)
                and _DISCARD_COOKIE_RE.search(_first_of(elem, "id", elem_id, "class", elem_class) or "")
            )
        ):
            found.append(elem)
    return found


def _discard_hidden(tree: HtmlElement) -> list[HtmlElement]:
    "Hidden elements and comment leftovers: .//*[...] on any element"
    found = []
    class_verdicts: dict[str, bool] = {}
    for elem in tree.iterdescendants("*"):
        elem_class = elem.get("class")
        if elem_class is not None:
            verdict = class_verdicts.get(elem_class)
            if verdict is None:
                verdict = class_verdicts[elem_class] = bool(_HIDDEN_CLASS_RE.search(elem_class))
            if verdict:
                found.append(elem)
                continue
        elem_id, style = elem.get("id"), elem.get("style")
        if (
            # starts-with(@id|@class, 'reply-')
            (_first_of(elem, "id", elem_id, "class", elem_class) or "").startswith("reply-")
            # re:test(@id|@style, 'hidden')
            or "hidden" in (_first_of(elem, "id", elem_id, "style", style) or "")
            or (style is not None and ("display:none" in style or "display: none" in style))
            or (elem_id is not None and ("reader-comments" in elem_id or "akismet" in elem_id))
            or elem.get("aria-hidden") == "true"
        ):
            found.append(elem)
    return found


OVERALL_DISCARD_XPATH: list[Callable[[HtmlElement], list[HtmlElement]]] = [_discard_boilerplate, _discard_hidden]

# conflicts:
# contains(@id, "header") or contains(@class, "header") or
# class contains "cats" (categories, also tags?)
# or contains(@class, "hidden ")  or contains(@class, "-hide")
# or contains(@class, "paywall")
# contains(@class, "content-info") or contains(@class, "content-title")
# contains(translate(@class, "N", "n"), "nav") or
# contains(@class, "panel") or
# or starts-with(@id, "comment-")


# the following conditions focus on extraction precision
TEASER_DISCARD_XPATH = [
    XPath(
        """
    .//*[self::div or self::item or self::list or self::p or self::section or self::span][
    contains(translate(@id, 'T', 't'), 'teaser') or contains(translate(@class, 'T', 't'), 'teaser')]
    """
    )
]


PRECISION_DISCARD_XPATH = [
    XPath(""".//header"""),
    # 'link' matched as a whole class token, not a substring (that dropped permalink/headline-link/
    # etc.); still drops class="link" (guarded by test_precision_recall). 'border' = substring.
    # 'bottom' must start or end a token: page-bottom chrome is named 'bottom'/'bottom-bar'/
    # 'article-bottom', whereas a mid-token 'bottom' is a CSS spacing utility
    # ('Padding-bottom-lg-30', 'border-bottom-0') that layout wrappers put on real content.
    XPath(
        r"""
    .//*[self::div or self::item or self::list or self::p or self::section or self::span][
    re:test(@id|@class, '(^|\s)bottom|bottom(\s|$)') or re:test(@id|@class, '(^|\s)link(\s|$)') or
    contains(@style, 'border')]
    """,
        namespaces={"re": REGEXP_NS},
    ),
]
# or contains(@id, "-comments") or contains(@class, "-comments")


DISCARD_IMAGE_ELEMENTS = [
    XPath(
        """
    .//*[self::div or self::item or self::list or self::p or self::section or self::span][
    contains(@id, 'caption') or contains(@class, 'caption')]
    """
    )
]


COMMENTS_DISCARD_XPATH = [
    XPath(""".//*[self::div or self::section][starts-with(@id, 'respond')]"""),
    XPath(""".//cite|.//quote"""),
    XPath(
        """
        .//*[
        @class='comments-title' or
        contains(@style, 'display:none') or
        (@class and re:test(@class, 'comments-title|nocomments|-reply-|message|signin')) or
        ((@id or @class) and re:test(@id|@class, '^reply-|akismet'))]
        """,
        namespaces={"re": REGEXP_NS},
    ),
]


# comment text held directly in divs
COMMENTS_DIV_TEXT_XPATH = XPath(".//div[not(.//div or .//p or .//list)][string-length(normalize-space()) >= 80]")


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
AUTHOR_DISCARD_XPATHS: list[Callable[[HtmlElement], Any]] = [_author_discard, XPath("//time|//figure")]


# links under a block: /descendant::a walks each block once, whereas //a expands to
# descendant-or-self::node()/child::a and libxml2 merges every node with a duplicate check,
# quadratic on pages with many matching blocks (grids of div.row)
CATEGORIES_XPATHS = [
    XPath(
        """
        //div[
        (@class and re:test(@class, '^(?:post-?info|post-?meta|meta|entry-meta|entry-info|entry-utility)')) or
        starts-with(@id, 'postpath')]/descendant::a[@href]
        """,
        namespaces={"re": REGEXP_NS},
    ),
    XPath("""//p[starts-with(@class, 'postmeta') or starts-with(@class, 'entry-categories') or
     @class='postinfo' or @id='filedunder']/descendant::a[@href]"""),
    XPath("""//footer[starts-with(@class, 'entry-meta') or starts-with(@class, 'entry-footer')]/descendant::a[@href]"""),
    XPath("""//*[self::li or self::span][@class='post-category' or @class='postcategory' or
     @class='entry-category' or contains(@class, 'cat-links')]/descendant::a[@href]"""),
    XPath("""//header[@class='entry-header']/descendant::a[@href]"""),
    XPath("""//div[@class='row' or @class='tags']/descendant::a[@href]"""),
]
# "//*[self::div or self::p][contains(@class, 'byline')]",


TAGS_XPATHS = [
    XPath("""//div[@class='tags']/descendant::a[@href]"""),
    XPath("""//p[starts-with(@class, 'entry-tags')]/descendant::a[@href]"""),
    XPath(
        """//div[@class='row' or @class='jp-relatedposts' or @class='entry-utility' or
    (@class and re:test(@class, '^(?:tag|postmeta|meta)'))]/descendant::a[@href]""",
        namespaces={"re": REGEXP_NS},
    ),
    XPath("""//*[@class='entry-meta' or contains(@class, 'topics') or
     contains(@class, 'tags-links')]/descendant::a[@href]"""),
]
# "related-topics"
# https://github.com/grangier/python-goose/blob/develop/goose/extractors/tags.py


TITLE_XPATHS = [
    XPath(
        """
        //*[self::h1 or self::h2][
        (@class and re:test(@class, '(?:post-|entry-|article-|post__)title|headline')) or
        contains(@id, 'headline') or contains(@itemprop, 'headline')]
        """,
        namespaces={"re": REGEXP_NS},
    ),
    XPath("""//*[@class='entry-title' or @class='post-title']"""),
    XPath("""//*[self::h1 or self::h2 or self::h3][
    contains(@class, 'title') or contains(@id, 'title')]"""),
]
# json-ld headline
# '//header/h1',
