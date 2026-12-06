"""
Unit tests for the metadata parts.
"""

import json
import logging
import sys
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from lxml import html
from lxml.etree import XPath

from trafilatura import bare_extraction, extract, html2txt
from trafilatura.metadata import (
    METANAME_AUTHOR,
    METANAME_DESCRIPTION,
    METANAME_IMAGE,
    METANAME_PUBLISHER,
    METANAME_TAG,
    METANAME_TITLE,
    Document,
    check_authors,
    extract_metadata,
    extract_metainfo,
    extract_title,
    extract_url,
    normalize_tags,
)
from trafilatura.settings import Extractor, use_config

logging.basicConfig(stream=sys.stdout, level=logging.DEBUG)


def head_page(head):
    return f"<html><head>{head}</head><body/></html>"


def test_tags_with_complete_opengraph_metadata():
    document = """<html><head>
        <meta property="og:title" content="Example article"/>
        <meta property="og:author" content="Jane Smith"/>
        <meta property="og:url" content="https://example.org/post"/>
        <meta property="og:description" content="Example description"/>
        <meta property="og:site_name" content="Example News"/>
        <meta property="og:image" content="https://example.org/image.jpg"/>
        <meta name="keywords" content="science, research"/>
        <meta property="article:tag" content="astronomy"/>
        <meta name="twitter:title" content="Alternative title"/>
        </head><body><article>Example article content.</article></body></html>"""

    metadata = extract_metadata(document)
    assert metadata.tags == ["science", "research", "astronomy"]
    assert metadata.title == "Example article"
    assert metadata.author == "Jane Smith"
    assert metadata.image == "https://example.org/image.jpg"


@pytest.mark.parametrize(
    ("doc", "expected"),
    [
        ('<html><body><h3 class="title">T</h3><h3 id="title"></h3></body></html>', None),
        (
            '<html><head><title>Test Title</title><meta property="og:title" content=" " /></head><body><h1>First</h1></body></html>',
            "First",
        ),
        (
            '<html><head><title>Test Title</title><meta name="title" content=" " /></head><body><h1>First</h1></body></html>',
            "First",
        ),
        ("<html><head><title>Test Title</title></head><body></body></html>", "Test Title"),
        ("<html><body><h1>First</h1><h1>Second</h1></body></html>", "First"),
        ('<html><body><h1>   </h1><div class="post-title">Test Title</div></body></html>', "Test Title"),
        (
            '<html><body><h2 class="block-title">Main menu</h2><h1 class="article-title">Test Title</h1></body></html>',
            "Test Title",
        ),
        ("<html><body><h2>First</h2><h1>Second</h1></body></html>", "Second"),
        ("<html><body><h2>First</h2><h2>Second</h2></body></html>", "First"),
        ("<html><body><title></title></body></html>", None),
        # head title is preferred over h1s when it exists and is not a domain
        (
            "<html><head><title>Head Title</title></head><body><h1>First</h1><h1>Second</h1></body></html>",
            "Head Title",
        ),
        # domain-like head titles are ignored, falling back to the first h1
        (
            "<html><head><title>example.com</title></head><body><h1>First</h1><h1>Second</h1></body></html>",
            "First",
        ),
        # the first non-empty h1 is used when earlier h1s are blank
        ("<html><body><h1>   </h1><h1>Real Title</h1></body></html>", "Real Title"),
        # all-blank h1s fall through to nothing
        ("<html><body><h1>   </h1><h1>   </h1></body></html>", None),
        (
            r"""<html><body><script type="application/ld+json">{"@context":"https:\/\/schema.org","@type":"Article","name":"Semantic satiation","url":"https:\/\/en.wikipedia.org\/wiki\/Semantic_satiation","sameAs":"http:\/\/www.wikidata.org\/entity\/Q226007","mainEntity":"http:\/\/www.wikidata.org\/entity\/Q226007","author":{"@type":"Organization","name":"Contributors to Wikimedia projects"},"publisher":{"@type":"Organization","name":"Wikimedia Foundation, Inc.","logo":{"@type":"ImageObject","url":"https:\/\/www.wikimedia.org\/static\/images\/wmf-hor-googpub.png"}},"datePublished":"2006-07-12T09:27:14Z","dateModified":"2020-08-31T23:55:26Z","headline":"psychological phenomenon in which repetition causes a word to temporarily lose meaning for the listener"}</script>
<script>(RLQ=window.RLQ||[]).push(function(){mw.config.set({"wgBackendResponseTime":112,"wgHostname":"mw2373"});});</script></html>""",
            "Semantic satiation",
        ),
        ("<html><head><title> - Home</title></head><body/></html>", "- Home"),
        # TODO: and sitename == "My Website"
        ("<html><head><title>My Title » My Website</title></head><body/></html>", "My Title"),
    ],
)
def test_titles(doc, expected):
    """Test the extraction of titles"""
    assert extract_metadata(doc).title == expected


def test_author_blacklist():
    """Filtering of author names against a blacklist"""
    metadata = extract_metadata(
        '<html><head><meta itemprop="author" content="Jenny Smith"/></head><body></body></html>',
        author_blacklist={"Jenny Smith"},
    )
    assert metadata.author is None
    # a JSON-LD author is filtered (first check, before the markup fallback)
    metadata = extract_metadata(
        '<html><body><script type="application/ld+json">{"@context":"https://schema.org","@type":"Article","author":{"name":"Jane Doe"}}</script></body></html>',
        author_blacklist={"Jane Doe"},
    )
    assert metadata.author is None
    # a blacklisted JSON-LD author leaves room for the markup author
    metadata = extract_metadata(
        '<html><body><script type="application/ld+json">{"@context":"https://schema.org","@type":"Article","author":{"name":"Jane Doe"}}</script><a class="author">John Roe</a></body></html>',
        author_blacklist={"Jane Doe"},
    )
    assert metadata.author == "John Roe"
    # a markup-extracted author is filtered on the recheck pass
    metadata = extract_metadata('<html><body><a class="author">Jane Doe</a></body></html>', author_blacklist={"Jane Doe"})
    assert metadata.author is None
    # a single-word meta author is discarded
    assert extract_metadata('<html><head><meta name="author" content="Cher"/></head><body/></html>').author is None
    blacklist = {"A", "b"}
    assert check_authors("a; B; c; d", blacklist) == "c; d"
    assert check_authors("a;B;c;d", blacklist) == "c; d"
    # regression: author_blacklist alone must enable with_metadata
    assert Extractor(config=use_config(), author_blacklist={"X"}).with_metadata is True
    assert Extractor(config=use_config()).with_metadata is False


HEAD_BEGIN, HEAD_END = "<html><head>", "</head><body></body></html>"
BODY_BEGIN, BODY_END = "<html><body>", "</body></html>"


@pytest.mark.parametrize(
    ("doc", "expected"),
    [
        (f'{HEAD_BEGIN}<meta itemprop="author" content="Jenny Smith"/>{HEAD_END}', "Jenny Smith"),
        (
            f'{HEAD_BEGIN}<meta itemprop="author" content="Jenny Smith"/><meta itemprop="author" content="John Smith"/>{HEAD_END}',
            "Jenny Smith; John Smith",
        ),
        (f'{HEAD_BEGIN}<meta itemprop="author" content="Jenny Smith und John Smith"/>{HEAD_END}', "Jenny Smith; John Smith"),
        (
            f'{HEAD_BEGIN}<meta name="author" content="Jenny Smith"/><meta name="author" content="John Smith"/>{HEAD_END}',
            "Jenny Smith; John Smith",
        ),
        (f'{HEAD_BEGIN}<meta name="author" content="Jenny Smith and John Smith"/>{HEAD_END}', "Jenny Smith; John Smith"),
        (f'{HEAD_BEGIN}<meta name="author" content="Jenny Smith"/>{HEAD_END}', "Jenny Smith"),
        (f'{HEAD_BEGIN}<meta name="author" content="Hank O&#39;Hop"/>{HEAD_END}', "Hank O'Hop"),
        (f'{HEAD_BEGIN}<meta name="author" content="Jenny Smith ❤️"/>{HEAD_END}', "Jenny Smith"),
        (
            f'{HEAD_BEGIN}<meta name="citation_author" content="Jenny Smith and John Smith"/>{HEAD_END}',
            "Jenny Smith; John Smith",
        ),
        # one name per citation_author tag, often written as "Last, First"
        (
            f'{HEAD_BEGIN}<meta name="citation_author" content="Smith, Jenny"/><meta name="citation_author" content="Smith, John"/>{HEAD_END}',
            "Jenny Smith; John Smith",
        ),
        (f'{HEAD_BEGIN}<meta name="citation_author" content="van der Berg, Jan"/>{HEAD_END}', "Jan van der Berg"),
        (f'{HEAD_BEGIN}<meta name="citation_author" content="Jenny Smith, John Smith"/>{HEAD_END}', "Jenny Smith; John Smith"),
        (
            f'{HEAD_BEGIN}<meta property="author" content="Jenny Smith"/><meta property="author" content="John Smith"/>{HEAD_END}',
            "Jenny Smith; John Smith",
        ),
        (f'{HEAD_BEGIN}<meta itemprop="author" content="Jenny Smith and John Smith"/>{HEAD_END}', "Jenny Smith; John Smith"),
        (f'{HEAD_BEGIN}<meta name="article:author" content="Jenny Smith"/>{HEAD_END}', "Jenny Smith"),
    ],
)
def test_author_from_meta(doc, expected):
    """Author extraction from <head> meta tags"""
    assert extract_metadata(doc).author == expected


@pytest.mark.parametrize(
    ("doc", "expected"),
    [
        (f'{BODY_BEGIN}<a href="" rel="author">Jenny Smith</a>{BODY_END}', "Jenny Smith"),
        (f'{BODY_BEGIN}<a href="" rel="author">Jenny "The Author" Smith</a>{BODY_END}', "Jenny Smith"),
        (f'{BODY_BEGIN}<span class="author">Jenny Smith</span>{BODY_END}', "Jenny Smith"),
        (f'{BODY_BEGIN}<h4 class="author">Jenny Smith</h4>{BODY_END}', "Jenny Smith"),
        (f'{BODY_BEGIN}<h4 class="author">Jenny Smith — Trafilatura</h4>{BODY_END}', "Jenny Smith"),
        (f'{BODY_BEGIN}<span class="wrapper--detail__writer">Jenny Smith</span>{BODY_END}', "Jenny Smith"),
        (f'{BODY_BEGIN}<span id="author-name">Jenny Smith</span>{BODY_END}', "Jenny Smith"),
        (f'{BODY_BEGIN}<figure data-component="Figure"><div class="author">Jenny Smith</div></figure>{BODY_END}', None),
        (f'{BODY_BEGIN}<div class="sidebar"><div class="author">Jenny Smith</div></figure>{BODY_END}', None),
        (
            f'{BODY_BEGIN}<div class="quote"><p>My quote here</p><p class="quote-author"><span>—</span> Jenny Smith</p></div>{BODY_END}',
            None,
        ),
        (f'{BODY_BEGIN}<span class="author">Jenny Smith and John Smith</span>{BODY_END}', "Jenny Smith; John Smith"),
        (
            f'{BODY_BEGIN}<span class="author-avatar">Photo</span><span class="author name">Jenny Smith</span>{BODY_END}',
            "Jenny Smith",
        ),
        (f'{BODY_BEGIN}<a class="author">Jenny Smith</a>{BODY_END}', "Jenny Smith"),
        (f'{BODY_BEGIN}<a class="author">Jenny Smith <div class="title">Editor</div></a>{BODY_END}', "Jenny Smith"),
        (f'{BODY_BEGIN}<a class="author">Jenny Smith from Trafilatura</a>{BODY_END}', "Jenny Smith"),
        (
            f'{BODY_BEGIN}<meta itemprop="author" content="Fake Author"/><a class="author">Jenny Smith from Trafilatura</a>{BODY_END}',
            "Jenny Smith",
        ),
        (f'{BODY_BEGIN}<a class="username">Jenny Smith</a>{BODY_END}', "Jenny Smith"),
        (f'{BODY_BEGIN}<div class="submitted-by"><a>Jenny Smith</a></div>{BODY_END}', "Jenny Smith"),
        (
            f'{BODY_BEGIN}<div class="byline-content"><div class="byline"><a>Jenny Smith</a></div><time>July 12, 2021 08:05</time></div>{BODY_END}',
            "Jenny Smith",
        ),
        (f'{BODY_BEGIN}<h3 itemprop="author">Jenny Smith</h3>{BODY_END}', "Jenny Smith"),
        (
            f'{BODY_BEGIN}<div class="article-meta article-meta-byline article-meta-with-photo article-meta-author-and-reviewer" itemprop="author" itemscope="" itemtype="http://schema.org/Person"><span class="article-meta-photo-wrap"><img src="" alt="Jenny Smith" itemprop="image" class="article-meta-photo"></span><span class="article-meta-contents"><span class="article-meta-author">By <a href="" itemprop="url"><span itemprop="name">Jenny Smith</span></a></span><span class="article-meta-date">May 18 2022</span><span class="article-meta-reviewer">Reviewed by <a href="">Robert Smith</a></span></span></div>{BODY_END}',
            "Jenny Smith",
        ),
        (f'{BODY_BEGIN}<div data-component="Byline">Jenny Smith</div>{BODY_END}', "Jenny Smith"),
        (f'{BODY_BEGIN}<span id="author">Jenny Smith</span>{BODY_END}', "Jenny Smith"),
        (f'{BODY_BEGIN}<span id="author">Jenny Smith – The Moon</span>{BODY_END}', "Jenny Smith"),
        (f'{BODY_BEGIN}<span id="author">Jenny_Smith</span>{BODY_END}', "Jenny Smith"),
        (
            f'{BODY_BEGIN}<span itemprop="author name">Shannon Deery, Mitch Clarke, Susie O’Brien, Laura Placella, Kara Irving, Jordy Atkinson, Suzan Delibasic</span>{BODY_END}',
            "Shannon Deery; Mitch Clarke; Susie O’Brien; Laura Placella; Kara Irving; Jordy Atkinson; Suzan Delibasic",
        ),
        (f'{BODY_BEGIN}<address class="author">Jenny Smith</address>{BODY_END}', "Jenny Smith"),
        (f"{BODY_BEGIN}<author>Jenny Smith</author>{BODY_END}", "Jenny Smith"),
        (
            f'<html><head><meta data-rh="true" property="og:author" content="By &lt;a href=&quot;/profiles/amir-vera&quot;&gt;Amir Vera&lt;/a&gt;, Seán Federico O&#x27;Murchú, &lt;a href=&quot;/profiles/tara-subramaniam&quot;&gt;Tara Subramaniam&lt;/a&gt; and Adam Renton, CNN"/></head><body>{BODY_END}',
            "Amir Vera; Seán Federico O'Murchú; Tara Subramaniam; Adam Renton; CNN",
        ),
        (
            f'{BODY_BEGIN}<div class="author"><span class="profile__name"> Jenny Smith </span> <a href="https://twitter.com/jenny_smith" class="profile__social" target="_blank"> @jenny_smith </a> <span class="profile__extra lg:hidden"> 11:57AM </span> </div>{BODY_END}',
            "Jenny Smith",
        ),
        (
            f'{BODY_BEGIN}<p class="author-section byline-plain">By <a class="author" rel="nofollow">Jenny Smith For Daily Mail Australia</a></p>{BODY_END}',
            "Jenny Smith",
        ),
        (
            f'{BODY_BEGIN}<div class="o-Attribution__a-Author"><span class="o-Attribution__a-Author--Label">By:</span><span class="o-Attribution__a-Author--Prefix"><span class="o-Attribution__a-Name"><a href="//web.archive.org/web/20210707074846/https://www.discovery.com/profiles/ian-shive">Ian Shive</a></span></span></div>{BODY_END}',
            "Ian Shive",
        ),
        (
            f'{BODY_BEGIN}<div class="ArticlePage-authors"><div class="ArticlePage-authorName" itemprop="name"><span class="ArticlePage-authorBy">By&nbsp;</span><a aria-label="Ben Coxworth" href="https://newatlas.com/author/ben-coxworth/"><span>Ben Coxworth</span></a></div></div>{BODY_END}',
            "Ben Coxworth",
        ),
        (
            f'{BODY_BEGIN}<div><strong><a class="d1dba0c3091a3c30ebd6" data-testid="AuthorURL" href="/by/p535y1">AUTHOR NAME</a></strong></div>{BODY_END}',
            "AUTHOR NAME",
        ),
    ],
)
def test_author_from_markup(doc, expected):
    """Author extraction from body markup"""
    assert extract_metadata(doc).author == expected


@pytest.mark.parametrize(
    ("head", "default_url"),
    [
        ('<meta property="og:url" content="https://example.org"/>', None),
        ('<link rel="canonical" href="https://example.org"/>', None),
        ('<meta name="twitter:url" content="https://example.org"/>', None),
        ('<link rel="alternate" hreflang="x-default" href="https://example.org"/>', None),
        ('<link rel="canonical" href="/article/medical-record"/>', "https://example.org"),
        ('<base href="https://example.org" target="_blank"/>', None),
        # the first og:url wins
        (
            (
                '<meta property="og:url" content="https://example.org"/>'
                '<meta property="og:url" content="https://example.org/b"/>'
            ),
            None,
        ),
    ],
)
def test_url(head, default_url):
    """Test URL extraction"""
    assert extract_metadata(head_page(head), default_url).url == "https://example.org"


@pytest.mark.parametrize(
    ("head", "expected"),
    [
        # relative canonical joined via a twitter:url or og:url base
        (
            '<link rel="canonical" href="/article/medical-record"/><meta name="twitter:url" content="https://example.org"/>',
            "https://example.org/article/medical-record",
        ),
        (
            '<link rel="canonical" href="/p"/><meta property="og:url" content="https://example.org"/>',
            "https://example.org/p",
        ),
        # malformed base skipped
        (
            '<link rel="canonical" href="/p"/><meta property="og:url" content="//[::1"/><meta name="twitter:url" content="https://example.org"/>',
            "https://example.org/p",
        ),
        # protocol-relative canonical keeps its own host
        ('<link rel="canonical" href="//example.org/p"/>', "https://example.org/p"),
        (
            '<link rel="canonical" href="//example.org/p"/><meta property="og:image" content="https://cdn.example.net/i.png"/>',
            "https://example.org/p",
        ),
    ],
)
def test_extract_url(head, expected):
    assert extract_url(html.fromstring(head_page(head))) == expected


URL = "https://example.org/?region=us&section=2&times=3&literal=&amp;copy;"


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        # URL fields keep entity-like query parameters
        (
            {"url": f"  {URL}\n", "image": URL, "description": "  Tom &amp; Jerry\n"},
            {"url": URL, "image": URL, "description": "Tom & Jerry"},
        ),
        # lists are deduplicated
        ({"tags": ["a", " a ", "", "b", "a"], "categories": ["x", "x\n"]}, {"tags": ["a", "b"], "categories": ["x"]}),
        # JSON-LD lists and objects in string fields are reduced to their first string, list fields accept a string
        (
            {"title": [None, " ", "A", "B"], "author": {"name": "x"}, "tags": "t"},
            {"title": "A", "author": None, "tags": ["t"]},
        ),
        # author lists are normalized and joined
        (
            {"author": ["Jane Doe", " ", "John Smith jsmith@example.org", "Jane Doe"]},
            {"author": "Jane Doe; John Smith"},
        ),
    ],
)
def test_clean_and_trim(fields, expected):
    metadata = Document.from_dict(fields)
    metadata.clean_and_trim()
    assert {key: getattr(metadata, key) for key in expected} == expected


def test_description():
    """Test the extraction of descriptions"""
    metadata = extract_metadata('<html><head><meta itemprop="description" content="Description"/></head><body></body></html>')
    assert metadata.description == "Description"
    metadata = extract_metadata(
        '<html><head><meta property="og:description" content="&amp;#13; A Northern Territory action plan, which includes plans to support development and employment on Aboriginal land, has received an update. &amp;#13..." /></head><body></body></html>'
    )
    assert (
        metadata.description
        == "A Northern Territory action plan, which includes plans to support development and employment on Aboriginal land, has received an update. ..."
    )
    # escaped markup is removed as in the other meta tags
    metadata = extract_metadata(
        head_page(
            '<meta property="og:description" content="&lt;p&gt;I did &lt;a href=&quot;/x&quot;&gt;this&lt;/a&gt;&lt;/p&gt;"/>'
        )
    )
    assert metadata.description == "I did this"


@pytest.mark.parametrize(
    ("doc", "expected", "extensive"),
    [
        (
            '<html><head><meta property="og:published_time" content="2017-09-01"/></head><body></body></html>',
            "2017-09-01",
            False,
        ),
        (
            '<html><head><meta property="og:url" content="https://example.org/2017/09/01/content.html"/></head><body></body></html>',
            "2017-09-01",
            False,
        ),
        ("<html><body><p>Veröffentlicht am 1.9.17</p></body></html>", "2017-09-01", True),
        ("<html><body><p>Veröffentlicht am 1.9.17</p></body></html>", "2017-09-01", False),
    ],
)
def test_dates(doc, expected, extensive):
    """Simple tests for date extraction (most of the tests are carried out externally for htmldate module)"""
    assert extract_metadata(doc, extensive=extensive).date == expected


APP_NAME = '<meta name="twitter:app:name:iphone" content="App - Free Care"/>'


@pytest.mark.parametrize(
    ("head", "expected"),
    [
        ('<meta name="article:publisher" content="@"/>', None),
        ('<meta name="article:publisher" content="The Newspaper"/>', "The Newspaper"),
        ('<meta property="article:publisher" content="The Newspaper"/>', "The Newspaper"),
        ("<title>sitemaps.org - Home</title>", "sitemaps.org"),
        ("<title>Hello World | example.com</title>", "example.com"),
        # a title segment with a dot is only a site name if it looks like a host name
        ("<title>Mr. Smith goes to Washington | Example News</title>", None),
        ("<title>Version 2.0 released - Foo Project</title>", None),
        ("<title>Foo Project - v2.0</title>", None),
        ("<title>Made in the U.S.A | Foo Project</title>", None),
        ("<title>Hello World | example.xn--p1ai</title>", "example.xn--p1ai"),
        # fallback: derive the site name from the URL host
        ('<meta property="og:url" content="https://www.example.org/article"/>', "example.org"),
        # backup site name from application-name
        ('<meta name="application-name" content="MySite"/>', "MySite"),
        # a no-dot lowercase publisher is title-cased
        ('<meta name="article:publisher" content="newspaper"/>', "Newspaper"),
        # Twitter and app names are backups after JSON-LD, ranked application-name > twitter:site > twitter:app:name
        (
            (
                '<meta name="twitter:site" content="Twitter Account Name"/>'
                '<script type="application/ld+json">{"@context":"https://schema.org","@type":"NewsArticle",'
                '"publisher":{"@type":"Organization","name":"Publisher"}}</script>'
            ),
            "Publisher",
        ),
        (APP_NAME, "App - Free Care"),
        (f'<meta name="twitter:site" content="@site"/>{APP_NAME}', "Site"),
        (
            (f'<meta name="twitter:site" content="@site"/>{APP_NAME}<meta name="application-name" content="App Name"/>'),
            "App Name",
        ),
        # a WebPage name ranks below the backups
        (
            (
                '<meta name="twitter:site" content="@ExampleNews"/>'
                '<script type="application/ld+json">{"@context":"https://schema.org","@type":"WebPage",'
                '"name":"My Story about things"}</script>'
            ),
            "ExampleNews",
        ),
        # also when the WebPage comes in another script block
        (
            (
                '<meta name="twitter:site" content="@ExampleNews"/>'
                '<script type="application/ld+json">{"@context":"https://schema.org","@type":"NewsArticle",'
                '"headline":"My Story"}</script>'
                '<script type="application/ld+json">{"@context":"https://schema.org","@type":"WebPage",'
                '"name":"My Story about things"}</script>'
            ),
            "ExampleNews",
        ),
        # a name starting with "http" is no URL
        ('<meta name="application-name" content="HTTP Toolkit"/>', "HTTP Toolkit"),
        # capitalize lowercase names only, keep mixed-case brands
        ('<meta property="og:site_name" content="nytimes"/>', "Nytimes"),
        ('<meta property="og:site_name" content="eBay"/>', "eBay"),
        ('<meta property="og:site_name" content="公視新聞網"/>', "公視新聞網"),
        # a URL is no sitename: fall back to the hostname
        (
            (
                '<meta property="og:url" content="https://www.example.org/a"/>'
                '<meta property="article:publisher" content="https://www.facebook.com/example"/>'
            ),
            "example.org",
        ),
        # a URL sitename also hides the backups, the hostname is preferred to Twitter handles
        (
            (
                '<meta property="og:url" content="https://www.example.org/a"/>'
                '<meta property="article:publisher" content="https://www.facebook.com/example"/>'
                '<meta name="twitter:site" content="@example1"/>'
            ),
            "example.org",
        ),
    ],
)
def test_sitename(head, expected):
    """Test extraction of site name"""
    assert extract_metadata(head_page(head)).sitename == expected


def test_meta():
    """Test extraction out of meta-elements"""
    doc = html.fromstring("<html><p class='test'>a</p><p class='other'>b</p><p type='this'>cde</p></html>")
    assert extract_metainfo(doc, [XPath(".//p[@class]")]) is None
    assert extract_metainfo(doc, [XPath(".//p[@type]")]) == "cde"

    metadata = extract_metadata(
        '<html><head><meta property="og:title" content="Open Graph Title"/><meta property="og:author" content="Jenny Smith"/><meta property="og:description" content="This is an Open Graph description"/><meta property="og:site_name" content="My first site"/><meta property="og:url" content="https://example.org/test"/><meta property="og:type" content="Open Graph Type"/></head><body><a rel="license" href="https://creativecommons.org/">Creative Commons</a></body></html>'
    )
    assert metadata.pagetype == "open graph type"
    assert metadata.title == "Open Graph Title"
    assert metadata.author == "Jenny Smith"
    assert metadata.description == "This is an Open Graph description"
    assert metadata.sitename == "My first site"
    assert metadata.url == "https://example.org/test"
    assert metadata.license == "Creative Commons"

    # all OpenGraph fields present
    metadata = extract_metadata(
        '<html><head><meta property="og:title" content="T"/><meta property="og:author" content="A B"/><meta property="og:url" content="https://e.org"/><meta property="og:description" content="D"/><meta property="og:site_name" content="S"/><meta property="og:image" content="https://e.org/i.jpg"/></head><body/></html>'
    )
    assert metadata.title == "T"
    assert metadata.image == "https://e.org/i.jpg"

    metadata = extract_metadata(
        '<html><head><meta name="dc.title" content="Open Graph Title"/><meta name="dc.creator" content="Jenny Smith"/><meta name="dc.description" content="This is an Open Graph description"/></head><body></body></html>'
    )
    assert metadata.title == "Open Graph Title"
    assert metadata.author == "Jenny Smith"
    assert metadata.description == "This is an Open Graph description"

    metadata = extract_metadata('<html><head><meta itemprop="headline" content="Title"/></head><body></body></html>')
    assert metadata.title == "Title"

    # catch errors
    metadata = extract_metadata("")
    target_slots = set(metadata.__slots__) - {"body", "commentsbody"}
    assert all(getattr(metadata, a) is None for a in target_slots)
    metadata = extract_metadata("<html><title></title></html>")
    assert metadata.sitename is None
    metadata = extract_metadata("<html><head><title>" + "AAA" * 10000 + "</title></head></html>")
    assert metadata.title.endswith("…")
    assert len(metadata.title) == 10000
    assert extract_metadata('<html><head><meta otherkey="example" content="Unknown text"/></head></html>').title is None
    assert extract_metadata("<html><head><title></title><title></title><title></title></head></html>").title is None
    assert extract_metadata('<html><body><script type="application/ld+json"></script></body></html>').title is None


def test_normalize_tags():
    assert normalize_tags("   ") == ""
    assert normalize_tags(" 1 &amp; 2 ") == "1 & 2"


@pytest.mark.parametrize(
    ("doc", "attr", "expected"),
    [
        (
            '<html><body><p class="entry-categories"><a href="https://example.org/category/cat1/">Cat1</a>, <a href="https://example.org/category/cat2/">Cat2</a></p></body></html>',
            "categories",
            ["Cat1", "Cat2"],
        ),
        (
            '<html><body><div class="postmeta"><a href="https://example.org/category/cat1/">Cat1</a></div></body></html>',
            "categories",
            ["Cat1"],
        ),
        (
            '<html><body><p class="entry-tags"><a href="https://example.org/tags/tag1/">Tag1</a>, <a href="https://example.org/tags/tag2/">Tag2</a></p></body></html>',
            "tags",
            ["Tag1", "Tag2"],
        ),
        (
            '<html><head><meta name="keywords" content="sodium, salt, paracetamol, blood, pressure, high, heart, &amp;quot, intake, warning, study, &amp;quot, medicine, dissolvable, cardiovascular" /></head></html>',
            "tags",
            "sodium, salt, paracetamol, blood, pressure, high, heart, intake, warning, study, medicine, dissolvable, cardiovascular".split(
                ", "
            ),
        ),
        # plural "/categories/" in the href must be recognised
        (
            '<html><body><p class="entry-categories"><a href="https://example.org/categories/cat1/">Cat1</a></p></body></html>',
            "categories",
            ["Cat1"],
        ),
        # article:tag meta -> tags
        ('<html><head><meta property="article:tag" content="Sports"/></head><body/></html>', "tags", ["Sports"]),
        # article:tag holds one tag, keywords split on every comma
        ('<html><head><meta property="article:tag" content="Smith, John"/></head><body/></html>', "tags", ["Smith, John"]),
        (
            '<html><head><meta name="keywords" content="2019,2020,elections"/></head><body/></html>',
            "tags",
            ["2019", "2020", "elections"],
        ),
        ('<html><head><meta name="keywords" content="1, 2"/></head><body/></html>', "tags", ["1", "2"]),
        # category fallback via article:section meta (no category links)
        ('<html><head><meta property="article:section" content="Politics"/></head><body/></html>', "categories", ["Politics"]),
        # article:section is no tag
        ('<html><head><meta property="article:section" content="Politics"/></head><body/></html>', "tags", []),
        # the first selector with results wins
        (
            '<html><body><p class="entry-categories"><a href="https://example.org/category/cat1/">Cat1</a></p><div class="postmeta"><a href="https://example.org/category/cat2/">Cat2</a></div></body></html>',
            "categories",
            ["Cat2"],
        ),
    ],
)
def test_catstags(doc, attr, expected):
    """Test extraction of categories and tags"""
    assert getattr(extract_metadata(doc), attr) == expected


@pytest.mark.parametrize(
    "block,attr,href",
    [
        ("div class='row'", "tags", "/tag/"),
        ("div class='entry-meta'", "categories", "/category/"),
    ],
)
def test_catstags_nested_blocks(block, attr, href):
    "links under many nested matching blocks: each one once, in document order"
    tag = block.split()[0]
    rows = "".join(
        f"<{block}><{block}><a href='{href}t{i}/'>T{i}</a></{tag}><a href='{href}u{i}/'>U{i}</a></{tag}>" for i in range(1000)
    )
    expected = [name for i in range(1000) for name in (f"T{i}", f"U{i}")]
    assert getattr(extract_metadata(f"<html><body><{block}>{rows}</{tag}></body></html>"), attr) == expected


def ld_keywords(keywords):
    schema = {"@context": "https://schema.org", "@type": "Article", "keywords": keywords}
    return f'<script type="application/ld+json">{json.dumps(schema)}</script>'


@pytest.mark.parametrize(
    "head,body,tags,categories",
    [
        ("", '<a href="/t/lxml" rel="tag">lxml</a>', ["lxml"], []),
        ("", '<a href="/c/news" rel="category tag">News</a>', [], ["News"]),
        (ld_keywords("lxml, html"), "", ["lxml", "html"], []),
        ('<meta property="article:tag" content="lxml,html,xml">', "", ["lxml", "html", "xml"], []),
        ('<meta name="keywords" content="lxml, LXML">', "", ["lxml"], []),
        ('<meta name="keywords" content=",">', '<div class="tags"><a href="/tag/lxml">lxml</a></div>', ["lxml"], []),
        # a single article:tag with two parts can be a name
        ('<meta property="article:tag" content="Smith, John">', "", ["Smith, John"], []),
        # several article:tag values stay as they are
        (
            '<meta property="article:tag" content="lxml, html, xml"><meta property="article:tag" content="Smith, John">',
            "",
            ["lxml, html, xml", "Smith, John"],
            [],
        ),
        # tag links come before JSON-LD keywords
        (ld_keywords("lxml, html"), '<div class="tags"><a href="/tag/xml">xml</a></div>', ["xml"], []),
        # a category link is no tag
        (ld_keywords("lxml, html"), '<a href="/c/news" rel="category tag">News</a>', ["lxml", "html"], ["News"]),
        # JSON-LD keywords without URLs and overlong lists
        (ld_keywords(["lxml", "https://example.org/tag/html"]), "", ["lxml"], []),
        (ld_keywords(", ".join(f"word{i}" for i in range(51))), "", [], []),
    ],
)
def test_tags_and_categories_sources(head, body, tags, categories):
    "Meta tags, links and JSON-LD keywords, see #1175."
    metadata = extract_metadata(f"<html><head>{head}</head><body>{body}</body></html>")
    assert (metadata.tags, metadata.categories) == (tags, categories)


def breadcrumbs(*crumbs):
    "A BreadcrumbList of (name, link) pairs, None for no link."
    items = [
        {"@type": "ListItem", "position": i, "name": name, **({"item": link} if link else {})}
        for i, (name, link) in enumerate(crumbs, 1)
    ]
    return {"@type": "BreadcrumbList", "itemListElement": items}


def ld_script(schema):
    return f'<script type="application/ld+json">{json.dumps({"@context": "https://schema.org", **schema})}</script>'


NEWS = breadcrumbs(("Home", "https://www.example.org/"), ("News", "https://www.example.org/news/"), ("A title", None))
WORLD = breadcrumbs(("World", "/world/"), ("Europe", "/world/europe/"), ("Article", None))


@pytest.mark.parametrize(
    "head,body,categories",
    [
        (ld_script(NEWS), "", ["News"]),
        # in position order
        (ld_script(WORLD), "", ["World", "Europe"]),
        (ld_script({**WORLD, "itemListElement": WORLD["itemListElement"][::-1]}), "", ["World", "Europe"]),
        # no home entries, site name, hostname or title
        (
            ld_script(
                breadcrumbs(("Home", "/start/"), ("Example News", "/en/"), ("example.org", "/org/"), ("News", "/news/"))
            ),
            "",
            ["News"],
        ),
        (ld_script(breadcrumbs(("A title", "/a-title/"), ("News", "/news/"))), "", ["News"]),
        *(
            (ld_script(breadcrumbs((home, "/start/"), ("News", "/news/"))), "", ["News"])
            for home in ("Home page", "Inicio", "Portada", "Главная страница")
        ),
        # no links to the root path or to the page itself
        (
            ld_script(breadcrumbs(("Start", "https://www.example.org"), ("News", "/news/"), ("Article", "/news/a-title"))),
            "",
            ["News"],
        ),
        # the last entry stays when it has a link and is not part of the title
        (ld_script(breadcrumbs(("News", "/news/"), ("title", "/news/title/"))), "", ["News"]),
        (ld_script(breadcrumbs(("News", "/news/"), ("Politics", "/news/politics/"))), "", ["News", "Politics"]),
        # the item may be an object
        (
            ld_script({"@type": "BreadcrumbList", "itemListElement": [{"item": {"@id": "/news/", "name": "News"}}]}),
            "",
            ["News"],
        ),
        # nested lists, the first one counts
        (ld_script({"@graph": [{"@type": "WebPage", "breadcrumb": {"@id": "#breadcrumb"}}, NEWS]}), "", ["News"]),
        (ld_script({"@type": "WebPage", "breadcrumb": NEWS}), ld_script(breadcrumbs(("Sport", "/sport/"))), ["News"]),
        # empty or malformed lists
        (ld_script(breadcrumbs()), "", []),
        (ld_script({"@type": "BreadcrumbList", "itemListElement": "Home > News"}), "", []),
        (ld_script({"@type": "BreadcrumbList", "itemListElement": ["Home", {"position": 2, "name": 3}]}), "", []),
        (ld_script(breadcrumbs(("News", "/news/"), ("Bad", "http://[::1"), ("Sport", "/sport/"))), "", ["News", "Sport"]),
        # only schema.org lists, the next script is tried after a malformed or unrelated one
        (f'<script type="application/ld+json">{json.dumps(NEWS)}</script>', "", []),
        (
            '<script type="application/ld+json">{"BreadcrumbList": </script>'
            + ld_script({"@type": "WebPage", "name": "BreadcrumbList"})
            + ld_script(NEWS),
            "",
            ["News"],
        ),
        # articleSection and category links come first
        (ld_script({"@type": "Article", "articleSection": "Sport"}) + ld_script(NEWS), "", ["Sport"]),
        (ld_script(NEWS), '<a href="/c/sport" rel="category">Sport</a>', ["Sport"]),
    ],
)
def test_breadcrumb_categories(head, body, categories):
    "JSON-LD breadcrumbs as the last source of categories, see #1182."
    page = (
        '<html><head><title>A title</title><link rel="canonical" href="https://www.example.org/news/a-title">'
        f'<meta property="og:site_name" content="Example News">{head}</head><body>{body}</body></html>'
    )
    assert extract_metadata(page).categories == categories


def test_date_config():
    "A user date_config without 'max_date' must not raise, and must not be mutated."
    cfg = {"original_date": True, "extensive_search": False}
    doc = "<html><head><title>T</title></head><body><p>x</p></body></html>"
    assert extract_metadata(doc, date_config=cfg) is not None
    assert "url" not in cfg
    # partial parameters keep the defaults
    page = head_page(
        '<meta property="article:published_time" content="2020-01-01"/><meta property="article:modified_time" content="2023-05-05"/>'
    )
    metadata = extract_metadata(page, date_config={"max_date": "2030-01-01"})
    assert (metadata.date, metadata.filedate) == ("2020-01-01", "2030-01-01")
    assert Extractor(date_params={"max_date": "2030-01-01"}).date_params["original_date"] is True


@pytest.mark.parametrize(
    ("max_date", "published", "expected"),
    [
        ("2026-12-01", "2026-12-01T18:00:00", "2026-12-01 18:00:00"),
        ("2026-12-01", "2026-12-01T23:30:00", "2026-12-01 23:30:00"),
        ("2026-12-01", "2026-11-30T12:00:00+00:00", "2026-11-30 12:00:00+0000"),
        ("2026-12-01T20:00:00", "2026-12-01T18:00:00", "2026-12-01 18:00:00"),
    ],
)
def test_date_only_max_date_keeps_the_time(max_date, published, expected):
    "A date-only max_date covers its whole day, so a time later that day is not cut off."
    head = f'<script type="application/ld+json">{{"@type": "NewsArticle", "datePublished": "{published}"}}</script>'
    config = {"max_date": max_date, "outputformat": "%Y-%m-%d %H:%M:%S%z"}
    metadata = extract_metadata(head_page(head), date_config=config)
    assert (metadata.date, metadata.filedate) == (expected, max_date)


def test_extract_title_fallbacks():
    "Fallback titles are trimmed; nothing found returns None."
    assert extract_title(html.fromstring("<html><body><h1>  A  </h1><h1>B</h1></body></html>")) == "A"
    assert extract_title(html.fromstring("<html><body><p>x</p></body></html>")) is None
    # regression #400: an empty single <h1> must not block a non-empty <h2>
    assert extract_title(html.fromstring("<html><body><h1></h1><h2>Real Title</h2></body></html>")) == "Real Title"


@pytest.mark.parametrize(
    ("doc", "expected"),
    [
        (
            '<html><body><a href="https://example.org/terms" rel="license noopener">Publication terms</a></body></html>',
            "Publication terms",
        ),
        (
            '<html><body><a href="https://example.org/terms" rel="noopener license noreferrer">Publication terms</a></body></html>',
            "Publication terms",
        ),
        (
            '<html><body><a href="https://example.org/terms" rel="LICENSE">Publication terms</a></body></html>',
            "Publication terms",
        ),
        (
            '<html><body><a href="https://example.org/terms" rel="\tlicense\nnoopener">Publication terms</a></body></html>',
            "Publication terms",
        ),
        # the rel token must be complete
        ('<html><body><a href="https://example.org/terms" rel="not-license">Publication terms</a></body></html>', None),
        # a rel
        (
            '<html><body><p><a href="https://creativecommons.org/licenses/by-sa/4.0/" rel="license">CC BY-SA</a></p></body></html>',
            "CC BY-SA 4.0",
        ),
        (
            '<html><body><p><a href="https://licenses.org/unknown" rel="license">Unknown</a></p></body></html>',
            "Unknown",
        ),
        # footer
        (
            '<html><body><footer><a href="https://creativecommons.org/licenses/by-sa/4.0/">CC BY-SA</a></footer></body></html>',
            "CC BY-SA 4.0",
        ),
        # footer: netzpolitik.org
        (
            """<html><body>
<div class="footer__navigation">
<p class="footer__licence">
            <strong>Lizenz: </strong>
            Die von uns verfassten Inhalte stehen, soweit nicht anders vermerkt, unter der Lizenz
            <a href="http://creativecommons.org/licenses/by-nc-sa/4.0/">Creative Commons BY-NC-SA 4.0.</a>
        </p>
    </div>
</body></html>""",
            "CC BY-NC-SA 4.0",
        ),
        # this is not a license
        (
            """<html><body><footer class="entry-footer">
	<span class="cat-links">Posted in <a href="https://sallysbakingaddiction.com/category/seasonal/birthday/" rel="category tag">Birthday</a></span>
	</footer></body></html>""",
            None,
        ),
        # this is a license
        (
            """<html><body><footer class="entry-footer">
	<span>The license is <a href="https://example.org/1">CC BY-NC</a></span>
	</footer></body></html>""",
            "CC BY-NC",
        ),
        # license text wrapped in nested markup (text_content, not .text)
        (
            '<html><body><footer><a href="/x"><span>CC BY-SA 4.0</span></a></footer></body></html>',
            "CC BY-SA 4.0",
        ),
        # a rel=license link with no href/text cue yields no license
        (
            '<html><body><p><a rel="license" href="/x"></a></p></body></html>',
            None,
        ),
    ],
)
def test_license(doc, expected):
    """Test extraction of licenses"""
    assert extract_metadata(doc).license == expected


@pytest.mark.parametrize(
    ("doc", "expected"),
    [
        (
            '<html><head><meta property="image" content="https://example.org/example.jpg"></html>',
            "https://example.org/example.jpg",
        ),
        ('<html><head><meta property="og:image:url" content="example.jpg"></html>', "example.jpg"),
        (
            '<html><head><meta property="og:image" content="https://example.org/example-opengraph.jpg" /><body/></html>',
            "https://example.org/example-opengraph.jpg",
        ),
        (
            '<html><head><meta property="twitter:image" content="https://example.org/example-twitter.jpg"></html>',
            "https://example.org/example-twitter.jpg",
        ),
        ('<html><head><meta property="twitter:image:src" content="example-twitter.jpg"></html>', "example-twitter.jpg"),
        (
            '<html><head><meta name="twitter:image" content="https://example.org/example-name.jpg"></html>',
            "https://example.org/example-name.jpg",
        ),
        (
            '<html><head><meta name="robots" content="index, follow, max-image-preview:large, max-snippet:-1, max-video-preview:-1" /></html>',
            None,
        ),
    ],
)
def test_images(doc, expected):
    """Image extraction from meta SEO tags"""
    assert extract_metadata(doc).image == expected


def test_document_as_dict():
    """Tests that the dict serialization works and preserves data."""

    htmldoc = """
    <html>
    <head>
        <title>Test Title</title>
        <meta itemprop="author" content="Jenny Smith" />
        <meta property="og:url" content="https://example.org" />
        <meta itemprop="description" content="Description" />
        <meta property="og:published_time" content="2017-09-01" />
        <meta name="article:publisher" content="The Newspaper" />
        <meta property="image" content="https://example.org/example.jpg" />
    </head>
    <body>
        <p class="entry-categories">
        <a href="https://example.org/category/cat1/">Cat1</a>,
        <a href="https://example.org/category/cat2/">Cat2</a>
        </p>
        <p>
        <a href="https://creativecommons.org/licenses/by-sa/4.0/" rel="license"
            >CC BY-SA</a
        >
        </p>
    </body>
    </html>
    """

    document = extract_metadata(htmldoc)
    dict_ = document.as_dict()
    assert dict_["title"] == "Test Title"
    assert dict_["author"] == "Jenny Smith"
    assert dict_["url"] == "https://example.org"
    assert dict_["description"] == "Description"
    assert dict_["sitename"] == "The Newspaper"
    assert dict_["date"] == "2017-09-01"
    assert dict_["categories"] == ["Cat1", "Cat2"]
    assert dict_["license"] == "CC BY-SA 4.0"
    assert dict_["image"] == "https://example.org/example.jpg"


def test_block_boundaries_not_fused():
    "block children must not fuse on a minified page (GH #896); inline children must stay joined"
    title = extract_metadata("<html><body><h1><div>Kicker</div><div>Main headline</div></h1></body></html>")
    assert title.title == "Kicker Main headline"

    cats = extract_metadata(
        '<html><body><h1>T</h1><p class="entry-categories">'
        '<a href="/category/local"><div>Local</div><div>News</div></a></p></body></html>'
    )
    assert cats.categories == ["Local News"]

    lic = extract_metadata(
        '<html><body><h1>T</h1><footer><a rel="license" href="/legal">'
        "<div>Content</div><div>under our terms</div></a></footer></body></html>"
    )
    assert lic.license == "Content under our terms"

    inline = extract_metadata("<html><body><h1>Hyper<span>link</span>ed</h1></body></html>")
    assert inline.title == "Hyperlinked"


def test_tei_publisher_from_hostname():
    "No duplicated hostname in the TEI publisher when the sitename comes from the URL."
    page = f"<html><body><article><p>{'Some article text here. ' * 30}</p></article></body></html>"
    result = extract(page, url="https://example.org/page", output_format="xmltei", with_metadata=True)
    assert "<publisher>example.org</publisher>" in result
    page = f'<html><head><meta property="og:site_name" content="Example.org"/></head>{page[6:]}'
    result = extract(page, url="https://www.example.org/page", output_format="xmltei", with_metadata=True)
    assert "<publisher>example.org</publisher>" in result


@pytest.mark.parametrize(
    ("title", "sitename", "url", "expected"),
    [
        ("Best Tutors | Bold.org", "Bold.org", None, "Best Tutors"),
        ("Best Tutors | Guide", "Bold.org", None, "Best Tutors | Guide"),
        ("Bold.org", "Bold.org", None, "Bold.org"),
        # a last segment inside the site name needs more than 3 characters
        ("Best Tutors | Bold", "Bold.org", None, "Best Tutors"),
        ("Best Tutors | Bol", "Bold.org", None, "Best Tutors | Bol"),
        # separator characters belonging to the title stay
        ("Who is A* | Bold.org", "Bold.org", None, "Who is A*"),
        ("Arrow -> | Bold.org", "Bold.org", None, "Arrow ->"),
        # the host, its subdomain or its registered domain name the site
        ("Release notes - Example", None, "https://www.example.org/a", "Release notes"),
        ("Release notes - Example", None, "https://example.blog.org/a", "Release notes"),
        ("Release notes - Example", None, "https://edition.example.org/a", "Release notes"),
        # a short last segment found inside the hostname is not a site name
        ("Fast and Furious - X", None, "https://example.com/a", "Fast and Furious - X"),
        # a host label inside the segment or the segment inside a host label
        ("Azure Functions | Microsoft Azure", None, "https://azure.microsoft.com/a", "Azure Functions"),
        ("Hooks at a Glance – React", None, "https://legacy.reactjs.org/a", "Hooks at a Glance"),
        # a generic first host label does not name the site
        ("Election results - live news", None, "https://news.bbc.co.uk/a", "Election results - live news"),
        ("Election results - live news", None, "https://NEWS.bbc.co.uk/a", "Election results - live news"),
        ("Election results - BBC", None, "https://news.bbc.co.uk/a", "Election results"),
        # the site name plus a short word names the site, plus more words it does not
        ("Release notes - Example Blog", "Example", None, "Release notes"),
        ("Release notes - Example Media", "Example", None, "Release notes - Example Media"),
        ("Python 3.14 - What is new in Python", "Python", None, "Python 3.14 - What is new in Python"),
    ],
)
def test_title_site_suffix(title, sitename, url, expected):
    "A last title segment naming the site is removed, other segments stay."
    site = f'<meta property="og:site_name" content="{sitename}"/>' if sitename else ""
    assert (
        extract_metadata(head_page(f'<meta property="og:title" content="{title}"/>{site}'), default_url=url).title == expected
    )


@pytest.mark.parametrize(
    ("title", "body", "expected"),
    [
        # what follows the page's headline is branding, whether or not it names the site
        (
            "Mayor opens new library | The Express | Regional news",
            "<h1>Mayor opens new library</h1>",
            "Mayor opens new library",
        ),
        (
            "Tomaten richtig schneiden - Tipps & Tricks - kochbar.de",
            "<h1>Tomaten richtig schneiden</h1>",
            "Tomaten richtig schneiden",
        ),
        (
            "Bridge opens next month – Local news",
            '<div><meta itemprop="headline" content="Bridge opens next month"/></div>',
            "Bridge opens next month",
        ),
        ("1000 Euro Kredit » 1000 EUR sofort aufs Konto", "<h1>1000 Euro Kredit</h1>", "1000 Euro Kredit"),
        ("Laufen im Winter › Nordish by Nature", "<h1>Laufen im Winter</h1>", "Laufen im Winter"),
        (
            "So viel Regen gab es lange nicht : 31.10.2023",
            "<h1>So viel Regen gab es lange nicht</h1>",
            "So viel Regen gab es lange nicht",
        ),
        ("Pferdesport bei Olympia dabei -", "<h1>Pferdesport bei Olympia dabei</h1>", "Pferdesport bei Olympia dabei"),
        (
            "Lions club’s gift funds fire fighting unit | The District Advertiser | Local News for the district",
            "<h1>Lions club’s gift funds fire fighting unit</h1>",
            "Lions club’s gift funds fire fighting unit",
        ),
        # words without a separator may go on with the headline
        ("Chapel of Expiation in Paris", "<h1>Chapel of Expiation</h1>", "Chapel of Expiation in Paris"),
        # a kicker before the headline
        ("Chronik: Lotte Tobisch ist tot", "<h1>Lotte Tobisch ist tot</h1>", "Lotte Tobisch ist tot"),
        ("Pressemitteilung | Endlich mehr Wind wagen!", "<h1>Endlich mehr Wind wagen!</h1>", "Endlich mehr Wind wagen!"),
        (
            "Faith for Today: Love and obedience go hand-in-hand",
            "<h1>Love and obedience go hand-in-hand</h1>",
            "Love and obedience go hand-in-hand",
        ),
        # the longest headline goes first, whatever form matches it
        (
            "Fachmeldungen - Verkündung des Tabaksteuermodernisierungsgesetzes",
            "<h1>Zoll</h1><h1>Fachmeldungen</h1><h1>Verkündung des Tabaksteuermodernisierungsgesetzes</h1>",
            "Verkündung des Tabaksteuermodernisierungsgesetzes",
        ),
        # a heading after the title's last separator is the site's logo, not the headline
        (
            "Water Supply Update - Glen Innes Bulletin",
            "<h1>Glen Innes Bulletin</h1>",
            "Water Supply Update - Glen Innes Bulletin",
        ),
        # the same title in the page's quotes and dashes
        ("&quot;Welches Europa wir wollen&quot;", "<h1>„Welches Europa wir wollen“</h1>", "„Welches Europa wir wollen“"),
        ("Editor's Letter: bye, hi Baby!", "<h1>Editor’s Letter: bye, hi Baby!</h1>", "Editor’s Letter: bye, hi Baby!"),
        # letter case is the title's own
        ("ARE PROTEIN SHAKES GOOD FOR YOU?", "<h1>Are protein shakes good for you?</h1>", "ARE PROTEIN SHAKES GOOD FOR YOU?"),
        # entities and spacing do not hide the headline
        ("Mayor opens new&nbsp;library  |  The Express", "<h1>Mayor opens new library</h1>", "Mayor opens new library"),
        # a colon right after the headline opens a subtitle
        (
            "Mayor opens new library: what it holds",
            "<h1>Mayor opens new library</h1>",
            "Mayor opens new library: what it holds",
        ),
        # the headline inside a longer word, and a short headline, stay
        ("Mayor opens new libraryCafe", "<h1>Mayor opens new library</h1>", "Mayor opens new libraryCafe"),
        ("Weather - Regional news", "<h1>Weather</h1>", "Weather - Regional news"),
        # a title that is a headline stays, the longest headline goes first
        (
            "Bhindi masala (okra stir fry)",
            "<h1>Bhindi masala</h1><h1>Bhindi masala (okra stir fry)</h1>",
            "Bhindi masala (okra stir fry)",
        ),
        (
            "Bhindi masala (okra stir fry) - recipe",
            "<h1>Bhindi masala</h1><h1>Bhindi masala (okra stir fry)</h1>",
            "Bhindi masala (okra stir fry)",
        ),
        # another headline
        (
            "Bridge opens next month | Regional news",
            "<h1>Mayor opens new library</h1>",
            "Bridge opens next month | Regional news",
        ),
        ("Bridge opens next month", "<p>no heading</p>", "Bridge opens next month"),
    ],
)
def test_title_from_headline(title, body, expected):
    "a title holding the page's own headline whole, with more around it, is the headline"
    page = f'<html><head><meta property="og:title" content="{title}"/></head><body>{body}</body></html>'
    assert extract_metadata(page, default_url="https://www.example.org/a").title == expected


def test_title_from_headline_skips_the_site_name():
    "a heading that is the site name is the logo, not the headline"
    head = '<meta property="og:title" content="Example Gazette | Rain expected across the region"/>'
    head += '<meta property="og:site_name" content="Example Gazette"/>'
    page = f"<html><head>{head}</head><body><h1>Example Gazette</h1></body></html>"
    title = extract_metadata(page, default_url="https://www.example.org/a").title
    assert title == "Example Gazette | Rain expected across the region"


def test_title_adjacent_separators():
    metadata = extract_metadata(head_page("<title>C++ - | Site.com</title>"))
    assert (metadata.title, metadata.sitename) == ("C++", "Site.com")


def test_meta_name_sets_disjoint():
    "A meta name in two sets would silently change which field it fills."
    sets = [METANAME_AUTHOR, METANAME_DESCRIPTION, METANAME_IMAGE, METANAME_PUBLISHER, METANAME_TAG, METANAME_TITLE]
    assert sum(map(len, sets)) == len(set().union(*sets))


@pytest.mark.parametrize(
    ("image", "url", "expected"),
    [
        ("/img/share.png", None, "/img/share.png"),
        ("/img/share.png", "https://example.org/a/b", "https://example.org/img/share.png"),
        ("../x.png", "https://example.org/a/b", "https://example.org/x.png"),
        ("//cdn.example.org/x.png", "https://example.org/a/b", "https://cdn.example.org/x.png"),
        ("share", "https://example.org/a/b", "https://example.org/a/share"),
        # host-like and bare values stay as they are
        ("cdn.example.org/x.png", "https://example.org/a/b", "cdn.example.org/x.png"),
        ("x.png", "https://example.org/a/b", "x.png"),
        ("data:image/png;base64,AAAA", "https://example.org/a/b", "data:image/png;base64,AAAA"),
    ],
)
def test_relative_meta_image(image, url, expected):
    "Relative meta images are resolved against the page URL."
    assert extract_metadata(head_page(f'<meta property="og:image" content="{image}"/>'), default_url=url).image == expected


# author markers per selector tier, each listed with a decoy matched by the next tier only
AUTHOR_MARKERS = {
    '<h3 class="byline">John Doe</h3>': [
        '<a rel="author">',
        '<address id="author">',
        '<div class="author">',
        '<span itemprop="author name">',
        '<p data-testid="AuthorCard">',
        '<span data-testid="AuthorURL">',
        '<strong class="the-author-name">',
        '<span class="author name">',
        '<strong class="xAuthorName">',
        '<strong class="authorName">',
        "<author>",
    ],
    '<i class="writer">John Doe</i>': [
        '<h3 class="byline">',
        '<h4 class="username">',
        '<p class="byl">',
        '<span class="BBL">',
        '<div itemprop="authors">',
        '<span id="my-author">',
        '<span class="my-author">',
        *(f'<span id="{x}1">' for x in ("zuozhe", "bianji", "xiaobian")),
        *(
            f'<a class="x-{x}">'
            for x in ("channel-name", "zuozhe", "bianji", "xiaobian", "submitted-by", "posted-by", "journalist-name")
        ),
    ],
    "": [
        '<b data-component="ArticleByline">',
        '<em itemprop="xauthor">',
        '<em id="Author">',
        *(f'<i class="{x}">' for x in ("Author", "screenname", "writer", "Byline")),
    ],
}
AUTHOR_DISCARD_MARKERS = [
    *(f'<div id="{x}">' for x in ("comments", "comment-list", "commentlist", "ProductReviews")),
    *(
        f'<section class="{x}">'
        for x in (
            "comments",
            "Comments",
            "x-commentlist",
            "x-comments-list",
            "sidebar",
            "is-hidden",
            "quote",
            "embedly-instagram",
            "article-share",
            "article-support",
            "print",
            "category",
            "meta-date",
            "meta-reviewer",
            "title",
            "date",
        )
    ),
    '<span data-component="MainFigure">',
    '<a class="print">',
]


def wrap(marker, inner):
    return f"<html><body>{marker}{inner}</{marker[1:-1].split()[0]}></body></html>"


@pytest.mark.parametrize(("decoy", "marker"), [(decoy, m) for decoy, markers in AUTHOR_MARKERS.items() for m in markers])
def test_author_markers(decoy, marker):
    "Each author marker is found by its own selector, before a decoy of the next one."
    assert extract_metadata(wrap(marker, "Jenny Smith").replace("<body>", f"<body>{decoy}")).author == "Jenny Smith"


@pytest.mark.parametrize("marker", AUTHOR_DISCARD_MARKERS)
def test_author_discard_markers(marker):
    "Authors inside discarded sections are ignored."
    assert extract_metadata(wrap(marker, '<span class="author">Jenny Smith</span>')).author is None


LANG_LD = (
    '<script type="application/ld+json">{"@context": "https://schema.org", "@type": "Article", "inLanguage": "es-ES"}</script>'
)


@pytest.mark.parametrize(
    ("page", "expected"),
    [
        ('<html lang="en-US"><head></head></html>', "en"),
        ('<html><head><meta http-equiv="Content-Language" content="de, en"></head></html>', "de"),
        ('<html><head><meta property="og:locale" content="fr_FR"></head></html>', "fr"),
        (f"<html><head>{LANG_LD}</head></html>", "es"),
        ('<html lang="utf-8"><head></head></html>', None),
        # an invalid value falls through to the next source
        ('<html lang="eng"><head><meta property="og:locale" content="fr_FR"></head></html>', "fr"),
        # the markup comes before JSON-LD
        (f'<html lang="it"><head>{LANG_LD}</head></html>', "it"),
    ],
)
def test_markup_language(page, expected):
    "The language declared in the markup fills the metadata, the text is not analyzed here (#1183)."
    assert extract_metadata(page).language == expected


@pytest.mark.parametrize("early", ["", '<img src="/pixel.gif">', "<span>x</span>"])
def test_early_head_closure_metadata(early):
    "Head metadata after elements that close <head> early is still recovered without promoting body microdata (#1205)."
    doc = (
        f"<html><head>{early}"
        "<title>Article title</title>"
        '<meta name="description" content="Article description">'
        '<link rel="canonical" href="https://example.org/article">'
        "</head><body><p>Body text</p></body></html>"
    )
    meta = extract_metadata(doc)
    assert meta.title == "Article title"
    assert meta.description == "Article description"
    assert meta.url == "https://example.org/article"

    alt_doc = (
        f"<html><head>{early}"
        '<meta property="og:title" content="OG title">'
        '<link rel="alternate" hreflang="x-default" href="https://example.org/alt">'
        "</head><body>"
        '<meta itemprop="author" content="Fake Author">'
        '<link rel="canonical" itemprop="url" href="https://example.org/itemprop">'
        '<a class="author">Jenny Smith</a>'
        "</body></html>"
    )
    alt_meta = extract_metadata(alt_doc)
    assert alt_meta.title == "OG title"
    assert alt_meta.url == "https://example.org/alt"
    assert alt_meta.author == "Jenny Smith"


def test_early_head_closure_body_text():
    "Restoring stranded metadata preserves tail text and leaves non-metadata links in <body> (#1205)."
    doc = (
        "<html><body><title>First title</title>Lead sentence in body."
        "<p>First paragraph.</p>"
        '<meta name="description" content="Article description">Second sentence after meta.'
        '<base href="https://example.org/base/">Third sentence after base.'
        '<link rel="stylesheet" href="https://example.org/style.css">Fourth sentence after stylesheet.'
        "</body></html>"
    )
    meta = extract_metadata(doc)
    assert meta.title == "First title"
    assert meta.description == "Article description"
    assert meta.url == "https://example.org/base/"

    text = html2txt(doc)
    assert "First title" not in text
    assert "Lead sentence in body." in text
    assert "First paragraph." in text
    assert "Second sentence after meta." in text
    assert "Third sentence after base." in text
    assert "Fourth sentence after stylesheet." in text


def test_extractor_date_params_fresh_max_date():
    "Extractor.date_params leaves max_date unset so extraction uses the current day (#1209)."
    body = f"<p>{'Some text for the article body. ' * 15}</p>"
    page = (
        '<html><head><title>Title</title><meta property="article:published_time" content="2025-03-10"/></head>'
        f"<body>{body}</body></html>"
    )
    with patch("trafilatura.settings.datetime") as clock:
        clock.now.return_value = datetime(2024, 1, 1, tzinfo=timezone.utc)
        options = Extractor(with_metadata=True)
        explicit = Extractor(with_metadata=True, date_params={"max_date": "2024-06-01"})

    assert "max_date" not in options.date_params
    assert options.date_params["original_date"] is True

    today = datetime.now().astimezone().strftime("%Y-%m-%d")
    doc = bare_extraction(page, options=options)
    assert doc is not None
    assert doc.date == "2025-03-10"
    assert doc.filedate == today

    ctrl = bare_extraction(page, options=explicit)
    assert ctrl is not None
    assert ctrl.date is None
    assert ctrl.filedate == "2024-06-01"


@pytest.mark.parametrize(
    ("attr", "value"),
    [
        ("only_with_metadata", True),
        ("url_blacklist", {"https://example.org/page"}),
    ],
)
def test_extractor_with_metadata_mutated_filters(attr, value):
    "Enabling metadata filters on an existing Extractor activates metadata extraction (#1209)."
    body = f"<p>{'Some text for the article body. ' * 15}</p>"
    page = f"<html><head><title>Title</title></head><body><article>{body}</article></body></html>"
    url = "https://example.org/page"
    assert extract(page, url=url, options=Extractor()) is not None

    options = Extractor()
    setattr(options, attr, value)
    assert options.with_metadata is True
    assert extract(page, url=url, options=options) is None


def test_extractor_with_metadata_mutated_other_options():
    "Mutating author_blacklist, format='xmltei', or with_metadata updates Extractor.with_metadata (#1209)."
    body = f"<p>{'Some text for the article body. ' * 15}</p>"
    url = "https://example.org/page"

    author_page = f'<html><head><meta name="author" content="Jane Doe"/></head><body><article>{body}</article></body></html>'
    baseline = bare_extraction(author_page, options=Extractor(with_metadata=True))
    assert baseline is not None
    assert baseline.author == "Jane Doe"

    options = Extractor()
    options.author_blacklist = {"Jane Doe"}
    assert options.with_metadata is True
    filtered = bare_extraction(author_page, options=options)
    assert filtered is not None
    assert filtered.author is None

    tei_page = (
        '<html><head><title>Title</title><meta property="article:published_time" content="2025-03-10"/></head>'
        f"<body><article>{body}</article></body></html>"
    )
    tei_options = Extractor()
    tei_options.format = "xmltei"
    assert tei_options.with_metadata is True
    tei = extract(tei_page, url=url, options=tei_options)
    assert tei is not None
    assert "<teiHeader>" in tei
    assert "Title" in tei
    assert "2025-03-10" in tei

    ctrl = Extractor(with_metadata=True)
    assert ctrl.with_metadata is True
    ctrl.only_with_metadata = True
    ctrl.only_with_metadata = False
    assert ctrl.with_metadata is True
    ctrl.with_metadata = False
    assert ctrl.with_metadata is False
