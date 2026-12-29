# pylint:disable-msg=W1401
"""
Unit tests for the spidering part of the trafilatura library.
"""

import logging
import sys
from collections import deque
from pathlib import Path
from unittest.mock import patch
from urllib.robotparser import RobotFileParser

import pytest
from courlan import UrlStore

from trafilatura import downloads, settings, spider  # for global variables
from trafilatura.utils import LANGID_FLAG, Response

logging.basicConfig(stream=sys.stdout, level=logging.DEBUG)

pytestmark = pytest.mark.usefixtures("mock_network")


def test_redirections():
    "Test redirection detection."
    _, _, baseurl = spider.probe_alternative_homepage("xyz")
    assert baseurl is None
    _, _, baseurl = spider.probe_alternative_homepage("https://httpbun.com/redirect-to?url=https://example.org")
    assert baseurl == "https://example.org"
    # meta-refresh to an unreachable target -> failed redirect -> all None
    assert spider.probe_alternative_homepage("https://example.com/refresh-home") == (None, None, None)


def test_meta_redirections():
    "Test redirection detection using meta tag."

    tests = [
        # empty
        ('"refresh"', "https://httpbun.com/", "https://httpbun.com/"),
        ("<html></html>", "https://httpbun.com/", "https://httpbun.com/"),
        # unusable
        ("<html>REDIRECT!</html>", "https://httpbun.com/", "https://httpbun.com/"),
        # malformed
        (
            '<html><meta http-equiv="refresh" content="3600\n&lt;meta http-equiv=" content-type=""></html>',
            "https://httpbun.com/",
            "https://httpbun.com/",
        ),
        # wrong URL
        (
            '<html><meta http-equiv="refresh" content="0; url=1234"/></html>',
            "https://httpbun.com/",
            None,
        ),
        # normal
        (
            '<html><meta http-equiv="refresh" content="0; url=https://httpbun.com/html"/></html>',
            "http://test.org/",
            "https://httpbun.com/html",
        ),
        # no "url=" prefix
        (
            '<html><meta http-equiv="refresh" content="0; https://httpbun.com/html"/></html>',
            "http://test.org/",
            "https://httpbun.com/html",
        ),
        # relative URLs, resolved against the page
        (
            '<html><meta http-equiv="refresh" content="0; url=/html"/></html>',
            "https://httpbun.com/status/404",
            "https://httpbun.com/html",
        ),
        (
            '<html><meta http-equiv="refresh" content="0; url=200"/></html>',
            "https://httpbun.com/status/404",
            "https://httpbun.com/status/200",
        ),
    ]

    for htmlstring, homepage, expected_homepage in tests:
        htmlstring2, homepage2 = spider.refresh_detection(htmlstring, homepage)
        assert homepage2 == expected_homepage
        if expected_homepage:
            if expected_homepage == homepage:
                assert htmlstring2 == htmlstring
            else:
                assert htmlstring2 != htmlstring


@pytest.mark.parametrize(
    "htmlstring,homepage,expected_homepage",
    [
        # meta refresh inside <noscript> is ignored
        (
            (Path(__file__).parent / "cache" / "jolie.de.adele.html").read_text(encoding="utf-8"),
            "https://example.org/",
            "https://example.org/",
        ),
        # spaces and capital letters around "url ="
        (
            '<html><head><meta http-equiv="refresh" content="0; URL = /new"></head></html>',
            "https://example.org/",
            "https://example.org/new",
        ),
        # comma instead of semicolon as separator
        (
            '<html><head><meta http-equiv="refresh" content="0, url=/new"></head></html>',
            "https://example.org/",
            "https://example.org/new",
        ),
        # relative URL starting with "http" is not an absolute URL
        (
            '<html><head><meta http-equiv="refresh" content="0; url=http-info.html"></head></html>',
            "https://example.org/",
            "https://example.org/http-info.html",
        ),
        # javascript: targets are skipped
        (
            '<html><head><meta http-equiv="refresh" content="0; url=javascript:void(0)"></head></html>',
            "https://example.org/",
            "https://example.org/",
        ),
        # delay only, no URL to follow
        (
            '<html><head><meta http-equiv="refresh" content="30"></head></html>',
            "https://example.org/",
            "https://example.org/",
        ),
    ],
    ids=["noscript", "spaces", "comma", "http-prefix", "javascript", "delay-only"],
)
def test_meta_refresh_content_parsing(htmlstring, homepage, expected_homepage):
    """Test parsing of meta-refresh content values."""
    with patch.object(
        spider,
        "fetch_response",
        side_effect=lambda url, **kwargs: Response(b"<html></html>", 200, url),
    ):
        htmlstring2, homepage2 = spider.refresh_detection(htmlstring, homepage)
    assert homepage2 == expected_homepage
    if expected_homepage == homepage:
        assert htmlstring2 == htmlstring
    else:
        assert htmlstring2 != htmlstring


@pytest.mark.parametrize(
    "refresh,expected_log,expected_todo",
    [
        # refresh target disallowed by robots.txt is not fetched
        ("0; url=/private/", ["/robots.txt", "wait", "/"], ["https://example.org/a"]),
        # the crawl delay is respected before fetching the refresh target
        ("0; url=/en/", ["/robots.txt", "wait", "/", "wait", "/en/"], ["https://example.org/a"]),
        # a refresh to the page itself does not fetch it again
        ("300; url=/", ["/robots.txt", "wait", "/"], ["https://example.org/a"]),
        # a refresh target redirected to another site: waited for, its links not queued
        ("0; url=/go", ["/robots.txt", "wait", "/", "wait", "/go"], []),
    ],
    ids=["robots-disallowed", "crawl-delay", "self-refresh", "cross-site-redirect"],
)
def test_meta_refresh_on_start_page(refresh, expected_log, expected_todo):
    """A meta refresh on the start page must respect robots.txt and the wait."""

    def crawl(refresh):
        log = []

        def fetch(url, decode=False, **_):
            log.append(url[19:])
            page = (
                "User-agent: *\nDisallow: /private/"
                if "robots" in url
                else f'<meta http-equiv="refresh" content="{refresh}"><a href="/a">a</a>'
            )
            response = Response(page.encode(), 200, "https://other.org/x" if url.endswith("/go") else url)
            response.decode_data(decode)
            return response

        with (
            patch.object(spider, "URL_STORE", UrlStore()),
            patch.object(spider, "fetch_response", side_effect=fetch),
            patch.object(downloads, "fetch_response", side_effect=fetch),
            patch.object(spider, "sleep", side_effect=lambda _: log.append("wait")),
        ):
            todo, _ = spider.focused_crawler("https://example.org", max_seen_urls=1)
        return log, todo

    assert crawl(refresh) == (expected_log, expected_todo)


def test_process_links():
    "Test link extraction procedures."
    base_url = "https://example.org"
    params = spider.CrawlParameters(base_url)
    htmlstring = '<html><body><a href="https://example.org/page1"/><a href="https://example.org/page1/"/><a href="https://test.org/page1"/></body></html>'

    # 1 internal link in total
    spider.process_links(htmlstring, params)
    assert len(spider.URL_STORE.find_known_urls(base_url)) == 1
    assert len(spider.URL_STORE.find_unvisited_urls(base_url)) == 1

    # same with content already seen
    spider.process_links(htmlstring, params)
    assert len(spider.URL_STORE.find_unvisited_urls(base_url)) == 1
    assert len(spider.URL_STORE.find_known_urls(base_url)) == 1

    # test navigation links
    url1 = "https://example.org/tag/number1"
    url2 = "https://example.org/page2"
    htmlstring = f'<html><body><a href="{url1}"/><a href="{url2}"/></body></html>'
    spider.process_links(htmlstring, params)
    todo = spider.URL_STORE.find_unvisited_urls(base_url)
    known_links = spider.URL_STORE.find_known_urls(base_url)
    assert len(known_links) == 3
    assert len(todo) == 3
    assert todo[0] == url1

    # malformed relative link
    spider.process_links('<html><body><a href="//[::1"/></body></html>', params)
    assert len(spider.URL_STORE.find_known_urls(base_url)) == 3

    # test cleaning and language
    url = "https://example.org/en/page1/?"
    target = "https://example.org/en/page1/"
    htmlstring = f'<html><body><p>This is an English page.</p><a href="{url}"/></body></html>'
    params = spider.CrawlParameters(base_url, lang="en")
    spider.process_links(htmlstring, params)
    todo = spider.URL_STORE.find_unvisited_urls(base_url)
    known_links = spider.URL_STORE.find_known_urls(base_url)
    assert len(known_links) == 4
    assert len(todo) == 4
    assert target in todo

    # test rejection of URLs out of scope
    url = "https://example.org/section2/page2"
    htmlstring = f'<html><body><a href="{url}"/></body></html>'
    params = spider.CrawlParameters("https://example.org/section1/")
    spider.process_links(htmlstring, params)
    todo = spider.URL_STORE.find_unvisited_urls(base_url)
    known_links = spider.URL_STORE.find_known_urls(base_url)
    assert url not in todo
    assert len(known_links) == 4

    # wrong language
    url = "https://example.org/en/page2"
    htmlstring = f'<html><body><a href="{url}"/></body></html>'
    params = spider.CrawlParameters(base_url, lang="de")
    spider.process_links(htmlstring, params)
    todo = spider.URL_STORE.find_unvisited_urls(base_url)
    known_links = spider.URL_STORE.find_known_urls(base_url)
    assert url not in todo
    assert len(known_links) == 4

    # invalid links
    params = spider.CrawlParameters(base_url)
    htmlstring = '<html><body><a href="#anchor"/><a href="mailto:user@example.org"/><a href="tel:1234567890"/></body></html>'
    spider.process_links(htmlstring, params)
    assert len(known_links) == 4
    assert len(todo) == 4

    # not crawlable
    htmlstring = '<html><body><a href="https://example.org/login"/></body></html>'
    spider.process_links(htmlstring, params)
    assert len(known_links) == 4
    assert len(todo) == 4

    # test queue evaluation
    todo = deque()
    assert spider.is_still_navigation(todo) is False
    todo.append("https://example.org/en/page1")
    assert spider.is_still_navigation(todo) is False
    todo.append("https://example.org/tag/1")
    assert spider.is_still_navigation(todo) is True


def test_process_links_fragments():
    "Fragment variants identify the same resource without changing query strings."
    base = "https://example.org"
    paths = ["/page", "/page#comments", "/page#top", "/page?item=1#top", "/page?item=2#top", "/page?item=%23top"]
    html = "".join(f'<a href="{path}">link</a>' for path in paths)
    store = UrlStore(compressed=False, strict=False)
    with patch.object(spider, "URL_STORE", store), patch.object(spider, "get_rules", return_value=None):
        params = spider.CrawlParameters(base)
        expected = {base + path for path in ("/page", "/page?item=1", "/page?item=2", "/page?item=%23top")}
        spider.process_links(html, params, base)
        assert set(store.find_unvisited_urls(base)) == expected
        spider.process_links(html, params, base)
        assert set(store.find_unvisited_urls(base)) == expected
        assert len(store.find_unvisited_urls(base)) == len(expected)
        store = UrlStore(compressed=False, strict=False)
        store.add_urls([base + "/page"], visited=True)
        spider.URL_STORE = store
        spider.process_links(html, params, base)
        assert set(store.find_unvisited_urls(base)) == expected - {base + "/page"}


def test_process_links_fragment_navigation():
    "Normalize before validation and navigation prioritization."
    base = "https://example.org"
    html = '<a href="/page">page</a><a href="/tag/topic#top">nav</a><a href="#local">local</a>'
    store = UrlStore(compressed=False, strict=False)
    store.add_urls([base + "/"], visited=True)
    with patch.object(spider, "URL_STORE", store), patch.object(spider, "get_rules", return_value=None):
        params = spider.CrawlParameters(base)
        with patch.object(
            spider.CrawlParameters, "is_valid_link", autospec=True, side_effect=spider.CrawlParameters.is_valid_link
        ) as validate:
            spider.process_links(html, params, base)
        assert all("#" not in call.args[1] for call in validate.call_args_list)
        assert store.find_unvisited_urls(base) == [base + "/tag/topic", base + "/page"]


def test_crawl_page_failed_start():
    "A start page that cannot be fetched is not counted."
    store = UrlStore(compressed=False, strict=False)
    with (
        patch.object(spider, "URL_STORE", store),
        patch.object(spider, "get_rules", return_value=None),
        patch.object(spider, "probe_alternative_homepage", return_value=(None, None, None)),
    ):
        params = spider.CrawlParameters("https://example.org")
        store.add_urls(urls=[params.start], visited=False)
        params = spider.crawl_page(params, initial=True)
    assert params.i == 0


def test_crawl_logic():
    "Test functions related to crawling sequence and consistency."
    url = "https://httpbun.com/html"
    spider.URL_STORE = UrlStore(compressed=False, strict=False)

    # erroneous webpage
    with pytest.raises(ValueError):
        params = spider.CrawlParameters("xyz")
    assert len(spider.URL_STORE.urldict) == 0

    # empty request
    params = spider.CrawlParameters("https://example.org")
    spider.process_response(None, params)
    assert len(spider.URL_STORE.urldict) == 0
    assert params.start == params.base == params.ref == "https://example.org"
    assert params.i == 0
    assert params.known_num == 0
    assert params.is_on
    assert params.lang is None
    assert params.rules is None

    # already visited
    params = spider.init_crawl(url, known=[url])
    assert params.base == "https://httpbun.com"
    assert params.i == 0
    assert params.known_num == 1
    assert not params.is_on
    assert not spider.URL_STORE.find_unvisited_urls(params.base)
    assert spider.URL_STORE.find_known_urls(params.base) == ["https://httpbun.com/html"]

    # normal webpage
    spider.URL_STORE = UrlStore(compressed=False, strict=False)
    params = spider.init_crawl(url)
    assert not spider.URL_STORE.find_unvisited_urls(params.base)
    assert [url] == spider.URL_STORE.find_known_urls(params.base)
    assert params.base == "https://httpbun.com"
    assert params.i == 1
    assert not params.is_on

    # delay between requests
    assert spider.URL_STORE.get_crawl_delay("https://httpbun.com") == 5
    assert spider.URL_STORE.get_crawl_delay("https://httpbun.com", default=2.0) == 2.0

    # existing todo
    params = spider.init_crawl(url, todo=[url, "http://irrelevant.com"])
    assert not spider.URL_STORE.find_unvisited_urls(params.base)
    assert params.base == "https://httpbun.com"
    assert params.i == 0
    assert not params.is_on

    # new todo
    params = spider.init_crawl(url, todo=["https://httpbun.com/links/1/1"])
    assert params.base == "https://httpbun.com"
    assert spider.URL_STORE.find_unvisited_urls(params.base) == ["https://httpbun.com/links/1/1"]
    assert params.i == 0
    assert params.is_on
    assert params.known_num == 2


@pytest.mark.parametrize(
    "start",
    [
        "https://example.org/blog/",
        "https://example.org/blog/index.html",
        "https://example.org/blog/?next=/elsewhere/file",
        "https://example.org/blog/index.html?next=/elsewhere/file#part",
    ],
)
def test_crawl_directory_scope(start):
    "A directory crawl keeps descendants, not siblings or matches in query strings."
    spider.URL_STORE = UrlStore()
    inside = "https://example.org/blog/article"
    outside = "https://example.org/blogger/article"
    html = (
        '<html><body><a href="article">relative</a>'
        f'<a href="{outside}">sibling</a>'
        '<a href="/search?next=https://example.org/blog/article">query</a>'
        '<a href="/outside#https://example.org/blog/article">fragment</a></body></html>'
    )
    requested = []

    def fake_fetch_response(url, **_kwargs):
        requested.append(url)
        return Response(html.encode(), 200, url)

    with patch.object(spider, "fetch_response", fake_fetch_response), patch.object(spider, "get_rules", return_value=None):
        todo, known = spider.focused_crawler(start, max_seen_urls=5)
    assert requested[1:] == [inside]
    assert not todo
    assert outside not in known


@pytest.mark.parametrize(
    "link, expected",
    [
        ("https://example.org/blog", True),
        ("https://example.org/blog/article?page=2#part", True),
        ("https://example.org/blog/nested/article", True),
        ("https://example.org/blogger/article", False),
        ("https://example.org/blog%2Farticle", False),
        ("https://example.org/other?next=https://example.org/blog/article", False),
        ("https://other.org/https://example.org/blog/article", False),
        ("https://example.org.evil/blog/article", False),
        ("https://[::1/blog/article", False),
    ],
)
def test_crawl_resumed_directory_scope(link, expected):
    "Resumed frontier URLs use the same origin and directory boundary as new links."
    with patch.object(spider, "get_rules", return_value=None):
        params = spider.CrawlParameters("https://example.org/blog/")
    assert params.filter_list([link]) == ([link] if expected else [])
    assert params.is_valid_link(link) is expected


def test_crawl_resumed_with_known_links():
    "Todo URLs returned as known links by a previous run are still visited."
    spider.URL_STORE = UrlStore(compressed=False, strict=False)
    todo = ["https://example.org/a", "https://example.org/b"]
    known = ["https://example.org/", *todo]
    params = spider.init_crawl("https://example.org", todo=todo, known=known, rules=spider.parse_robots("", ""))
    assert spider.URL_STORE.find_unvisited_urls(params.base) == todo
    assert spider.URL_STORE.find_known_urls(params.base) == known


@pytest.mark.parametrize(
    "start, todo",
    [
        ("http://example.org", ["https://example.org/a", "https://example.org/b"]),
        ("https://example.org", ["https://www.example.org/a"]),
        ("http://www.example.org", ["https://example.org/a"]),
    ],
)
def test_resume_after_same_site_redirect(start, todo):
    "Resuming a crawl after a same-site redirect keeps the saved todo URLs."
    spider.URL_STORE = UrlStore()
    with patch.object(spider, "get_rules", return_value=None):
        resumed, _known = spider.focused_crawler(start, max_seen_urls=0, todo=todo, rules=spider.parse_robots("", ""))
    assert resumed == todo


def test_resume_after_cross_site_redirect():
    "Todo URLs from another site are still dropped when resuming a crawl."
    spider.URL_STORE = UrlStore()
    with patch.object(spider, "get_rules", return_value=None):
        resumed, _known = spider.focused_crawler(
            "http://example.org",
            max_seen_urls=0,
            todo=["https://other.org/a"],
            rules=spider.parse_robots("", ""),
        )
    assert resumed == []


def test_crawl_page():
    "Test page-by-page processing."
    base_url = "https://httpbun.com"

    spider.URL_STORE = UrlStore(compressed=False, strict=False)
    spider.URL_STORE.add_urls(["https://httpbun.com/links/2/2"])
    params = spider.CrawlParameters(base_url)
    params = spider.crawl_page(params)
    todo = spider.URL_STORE.find_unvisited_urls(base_url)
    known_links = spider.URL_STORE.find_known_urls(base_url)
    assert sorted(todo) == [
        "https://httpbun.com/links/2/0",
        "https://httpbun.com/links/2/1",
    ]
    assert params.i == 1
    assert params.is_on
    assert params.known_num == 3

    # prune path
    spider.URL_STORE = UrlStore(compressed=False, strict=False)
    spider.URL_STORE.add_urls(["https://httpbun.com/links/2/2"])
    params = spider.CrawlParameters(base_url, prune_xpath="//a")
    params = spider.crawl_page(params)
    todo = spider.URL_STORE.find_unvisited_urls(base_url)

    assert len(todo) == 0
    assert params.i == 1

    # prune path with initial page
    spider.URL_STORE = UrlStore(compressed=False, strict=False)
    spider.URL_STORE.add_urls(["https://httpbun.com/links/2/2"])
    params = spider.CrawlParameters(base_url, prune_xpath="//a")
    params = spider.crawl_page(params, initial=True)
    todo = spider.URL_STORE.find_unvisited_urls(base_url)

    assert len(todo) == 0
    assert params.i == 1

    # initial page
    spider.URL_STORE = UrlStore(compressed=False, strict=False)
    spider.URL_STORE.add_urls(["https://httpbun.com/html"])
    params = spider.CrawlParameters(base_url, lang="de")
    # if LANGID_FLAG is True:
    params = spider.crawl_page(params, initial=True)
    todo = spider.URL_STORE.find_unvisited_urls(base_url)
    known_links = spider.URL_STORE.find_known_urls(base_url)
    assert len(todo) == 0
    assert len(known_links) == 1
    assert params.i == 1
    ## TODO: find a better page for language tests


def test_is_target_language():
    "Language check of the crawler, including a language the detector cannot output."
    htmlstring = "<html><body><p>" + "Hier ist ein Text auf Deutsch. " * 20 + "</p></body></html>"
    if LANGID_FLAG is True:
        assert spider.is_target_language(htmlstring, "de") is True
        assert spider.is_target_language(htmlstring, "en") is False
        assert spider.is_target_language(htmlstring, "zz") is True
    else:
        assert spider.is_target_language(htmlstring, "en") is True


def test_error_pages():
    "Links found on responses other than 200 must not reach the crawl frontier."
    spider.URL_STORE = UrlStore()
    base_url = "https://error-pages.org"
    html = b'<html><body><a href="/from-error">x</a></body></html>'
    params = spider.CrawlParameters(base_url)

    for status in (404, 500):
        spider.process_response(Response(html, status, f"{base_url}/missing"), params)
    # the URL of the error page is recorded, its links are not queued
    assert spider.URL_STORE.find_known_urls(base_url) == [f"{base_url}/missing"]
    assert spider.URL_STORE.find_unvisited_urls(base_url) == []

    spider.process_response(Response(html, 200, f"{base_url}/found"), params)
    assert spider.URL_STORE.find_unvisited_urls(base_url) == [f"{base_url}/from-error"]

    # a homepage with an error status counts as unreachable
    with patch.object(spider, "fetch_response", return_value=Response(html, 404, f"{base_url}/")):
        assert spider.probe_alternative_homepage(f"{base_url}/") == (None, None, None)
    with patch.object(spider, "fetch_response", return_value=Response(html, 200, f"{base_url}/")):
        assert spider.probe_alternative_homepage(f"{base_url}/")[2] == base_url


def test_scheme_upgrade():
    "An http crawl of a site redirecting to https must follow the upgrade and keep its links."
    spider.URL_STORE = UrlStore()
    links = "".join(f'<a href="https://scheme-upgrade.org/p{i}.html">x</a>' for i in range(3))
    html = f"<html><body>{links}</body></html>"

    def fake_fetch_response(url, *, decode=False, config=None, **kw):
        return Response(html.encode(), 200, url.replace("http://", "https://"))

    with (
        patch.object(spider, "fetch_response", fake_fetch_response),
        patch.object(spider, "get_rules", lambda *a, **kw: None),
        patch.object(spider, "sleep", lambda s: None),
    ):
        _todo, known_links = spider.focused_crawler("http://scheme-upgrade.org", max_seen_urls=10)
    assert sorted(known_links) == [
        "https://scheme-upgrade.org/",
        "https://scheme-upgrade.org/p0.html",
        "https://scheme-upgrade.org/p1.html",
        "https://scheme-upgrade.org/p2.html",
    ]


def test_host_redirect():
    "A homepage redirecting to another host must not add that page's links to the crawl."
    spider.URL_STORE = UrlStore()
    html = '<html><body><a href="/p1.html">x</a><a href="https://other-host.org/p2.html">y</a></body></html>'

    def fake_fetch_response(url, *, decode=False, config=None, **kw):
        return Response(html.encode(), 200, "https://other-host.org/")

    with (
        patch.object(spider, "fetch_response", fake_fetch_response),
        patch.object(spider, "get_rules", lambda *a, **kw: None),
    ):
        params = spider.init_crawl("http://host-redirect.org")
    assert params.base == "http://host-redirect.org"
    assert spider.URL_STORE.find_unvisited_urls(params.base) == []


@pytest.mark.parametrize(
    ("start", "final_url", "should_queue"),
    [
        ("https://example.org", "https://other.org/landing", False),
        ("https://example.org", "https://example.org.evil/landing", False),
        ("https://example.org", "https://example.org:8443/landing", False),
        ("https://example.org", "http://example.org/landing", False),
        ("https://example.org", "https://example.org/landing", True),
        ("https://example.org", "https://www.example.org/landing", True),
    ],
)
def test_response_redirect_links(start, final_url, should_queue):
    "Only responses from the crawl site may contribute relative links."
    spider.URL_STORE = UrlStore()
    params = spider.CrawlParameters(start, rules=spider.parse_robots("", ""))
    response = Response(b'<a href="/about">About</a>', 200, final_url)

    spider.process_response(response, params)

    expected = [f"{start}/about"] if should_queue else []
    assert spider.URL_STORE.find_unvisited_urls(params.base) == expected
    assert spider.URL_STORE.has_been_visited(final_url)


def test_is_same_site():
    "Besides a scheme upgrade, only a leading www may differ after a redirect."
    assert spider.is_same_site("http://Example.org:8080", "https://www.example.org:8080")
    assert not spider.is_same_site("https://example.org", "https://www2.example.org")
    assert not spider.is_same_site("https://example.org", "https://www.example.org:8443")
    assert not spider.is_same_site("https://example.org", "http://example.org")


def test_blacklist_full_urls():
    "Blacklist entries are compared without protocol and trailing slashes."
    with patch.object(spider, "get_rules", return_value=None):
        params = spider.CrawlParameters("https://example.org/", blacklist={"https://example.org/a/", "example.org/b"})
    assert not params.is_valid_link("https://example.org/a")
    assert not params.is_valid_link("http://example.org/b/")
    assert params.is_valid_link("https://example.org/c")


def test_robots_rules_naming_trafilatura():
    "robots.txt rules naming trafilatura are honored, wildcard rules still apply as fallback."
    rules = spider.parse_robots("", "User-agent: trafilatura\nDisallow: /")
    params = spider.CrawlParameters("https://example.org", rules=rules)
    assert not params.is_valid_link("https://example.org/page")

    rules = spider.parse_robots("", "User-agent: *\nDisallow: /")
    params = spider.CrawlParameters("https://example.org", rules=rules)
    assert not params.is_valid_link("https://example.org/page")

    rules = spider.parse_robots("", "User-agent: googlebot\nDisallow: /")
    params = spider.CrawlParameters("https://example.org", rules=rules)
    assert params.is_valid_link("https://example.org/page")

    rules = spider.parse_robots("", "User-agent: trafilatura\nDisallow: /private")
    params = spider.CrawlParameters("https://example.org", rules=rules)
    assert not params.is_valid_link("https://example.org/private")
    assert params.is_valid_link("https://example.org/public")


def test_www_redirect():
    "A homepage redirect between the bare domain and its www twin moves the crawl to the redirected host."
    for start, homepage in [
        ("https://twin-redirect.org", "https://www.twin-redirect.org/"),
        ("https://www.twin-redirect.org", "https://twin-redirect.org/"),
        ("http://twin-redirect.org", "https://www.twin-redirect.org/"),
        ("http://www.twin-redirect.org", "https://twin-redirect.org/"),
    ]:
        spider.URL_STORE = UrlStore()
        base = homepage.rstrip("/")
        html = f'<html><body><a href="{base}/p1.html">x</a><a href="/p2.html">y</a></body></html>'
        with (
            patch.object(spider, "fetch_response", return_value=Response(html.encode(), 200, homepage)),
            patch.object(spider, "get_rules", return_value=None),
        ):
            params = spider.init_crawl(start)
        assert params.base == params.ref == base
        todo = spider.URL_STORE.find_unvisited_urls(params.base)
        assert f"{base}/p1.html" in todo
        assert f"{base}/p2.html" in todo

    # the crawl stays within the directory of the start URL
    spider.URL_STORE = UrlStore()
    html = '<html><body><a href="https://www.twin-redirect.org/blog/p1.html">x</a><a href="https://www.twin-redirect.org/about">y</a></body></html>'
    with (
        patch.object(
            spider, "fetch_response", return_value=Response(html.encode(), 200, "https://www.twin-redirect.org/blog/")
        ),
        patch.object(spider, "get_rules", return_value=None),
    ):
        params = spider.init_crawl("https://twin-redirect.org/blog/")
    assert params.base == "https://www.twin-redirect.org"
    assert params.ref == "https://www.twin-redirect.org/blog"
    todo = spider.URL_STORE.find_unvisited_urls(params.base)
    assert "https://www.twin-redirect.org/blog/p1.html" in todo
    assert "https://www.twin-redirect.org/about" not in todo


def test_www_redirect_keeps_rules_and_homepage():
    "After a redirect to the www twin, robots.txt rules follow the new base and the homepage is not queued again."
    spider.URL_STORE = UrlStore()
    rules = RobotFileParser()
    rules.parse(["User-agent: *", "Crawl-delay: 7"])
    homepage = "https://www.twin-rules.org/"
    html = f'<html><body><a href="{homepage}p1.html">x</a></body></html>'
    with (
        patch.object(spider, "fetch_response", return_value=Response(html.encode(), 200, homepage)),
        patch.object(spider, "get_rules", return_value=rules),
    ):
        params = spider.init_crawl("https://twin-rules.org")
    assert params.base == "https://www.twin-rules.org"
    assert spider.URL_STORE.get_crawl_delay(params.base) == 7
    assert homepage not in spider.URL_STORE.find_unvisited_urls(params.base)


def test_focused_crawler():
    "Test the whole focused crawler mechanism."
    spider.URL_STORE = UrlStore()
    _todo, known_links = spider.focused_crawler("https://httpbun.com/links/2/2", max_seen_urls=2)
    assert len(known_links) > 0
    ## fails on Github Actions
    # assert sorted(known_links) == ['https://httpbun.com/links/2/0', 'https://httpbun.com/links/2/1', 'https://httpbun.com/links/2/2']
    # assert len(todo) == 1 and todo[0].startswith('https://httpbun.com/links/2')


def test_focused_crawler_independent_calls():
    "Fresh crawls have separate frontiers, even when they share a domain or seed."
    rules = spider.parse_robots("", "User-agent: *\nAllow: /")
    alpha = "https://example.org/alpha/"
    beta = "https://example.org/beta/"
    store = UrlStore()
    queued = "https://other.org/pending"
    store.add_urls([queued])
    requested = []

    def fake_fetch(url, **kwargs):
        requested.append(url)
        link = "child" if url.endswith("/") else "next"
        return Response(f'<a href="{link}">link</a>'.encode(), 200, url)

    with (
        patch.object(spider, "URL_STORE", store),
        patch.object(spider, "fetch_response", side_effect=fake_fetch),
        patch.object(spider, "sleep"),
    ):
        for seed in (alpha, beta, alpha):
            todo, known = spider.focused_crawler(seed, max_seen_urls=1, rules=rules)
            assert todo == [seed + "child"]
            assert set(known) == {seed, seed + "child"}

        todo, known = spider.focused_crawler(alpha, max_seen_urls=1, todo=todo, known_links=known, rules=rules)
        assert todo == [alpha + "next"]
        assert set(known) == {alpha, alpha + "child", alpha + "next"}
        assert spider.URL_STORE is store

    assert requested == [alpha, beta, alpha, alpha + "child"]
    assert store.dump_urls() == [queued]
    assert store.find_unvisited_urls("https://other.org") == [queued]


def test_robots():
    "Test robots.txt parsing"
    assert spider.get_rules("1234") is None

    robots_url = "https://example.org/robots.txt"

    assert spider.parse_robots(robots_url, None) is None
    assert spider.parse_robots(robots_url, 123) is None
    assert spider.parse_robots(robots_url, b"123") is None

    rules = spider.parse_robots(robots_url, "Allow: *")
    assert rules
    assert rules.can_fetch("*", "https://example.org/1")

    rules = spider.parse_robots(robots_url, "User-agent: *\nDisallow: /")
    assert rules
    assert not rules.can_fetch("*", "https://example.org/1")

    rules = spider.parse_robots(robots_url, "User-agent: *\nDisallow: /private")
    assert rules
    assert not rules.can_fetch("*", "https://example.org/private")
    assert rules.can_fetch("*", "https://example.org/public")

    rules = spider.parse_robots(robots_url, "Allow: *\nUser-agent: *\nCrawl-delay: 10")
    assert rules
    assert rules.crawl_delay("*") == 10

    # rules = spider.parse_robots(robots_url, "User-agent: *\nAllow: /public")
    # assert rules is not None and rules.can_fetch("*", "https://example.org/public")
    # assert not rules.can_fetch("*", "https://example.org/private")


REDIRECT_SITE = {  # requested URL: (final URL after HTTP redirects, page content)
    "https://example.org/": ("https://example.org/", '<a href="/a">a</a><a href="/b">b</a>'),
    "https://example.org/a": ("https://example.org/private/a", '<a href="/from-a">a</a>'),
    "https://example.org/b": ("https://example.org/public/b", '<a href="/from-b">b</a>'),
    "https://example.org/start": ("https://example.org/private/start", '<a href="/from-start">s</a>'),
    "https://example.org/refresh": (
        "https://example.org/refresh",
        '<meta http-equiv="refresh" content="0; url=/r"><a href="/from-refresh-page">p</a>',
    ),
    "https://example.org/r": ("https://example.org/private/r", '<a href="/from-r">r</a>'),
}


def fetch_from_redirect_site(url, **_):
    final, content = REDIRECT_SITE.get(url, (url, ""))
    return Response(f"<html><body>{content}</body></html>".encode(), 200, final)


@pytest.mark.parametrize(
    "start, expected",
    [
        # a link redirecting to a disallowed path is not followed, an allowed one is
        ("https://example.org/", ["https://example.org/from-b"]),
        # a start URL redirecting to a disallowed path stops the crawl
        ("https://example.org/start", []),
        # a meta refresh redirecting to a disallowed path keeps the original page
        ("https://example.org/refresh", ["https://example.org/from-refresh-page"]),
    ],
)
def test_robots_after_http_redirect(start, expected):
    "robots.txt applies to the final URL after HTTP redirects"
    rules = RobotFileParser()
    rules.parse(["User-agent: *", "Disallow: /private/"])
    spider.URL_STORE.reset()
    with patch.object(spider, "fetch_response", side_effect=fetch_from_redirect_site), patch.object(spider, "sleep"):
        _, known = spider.focused_crawler(start, rules=rules)
    assert sorted(url for url in known if "/from-" in url) == expected


@pytest.mark.parametrize(
    "robots, todo, expected",
    [
        ("User-agent: *\nDisallow: /", None, ["/robots.txt"]),
        ("User-agent: *\nDisallow: /b", ["https://example.org/b"], ["/robots.txt"]),
        ("", None, ["/robots.txt", "/", "/a"]),
    ],
)
def test_focused_crawler_politeness(robots, todo, expected):
    "The crawler honors robots.txt for the start page and todo URLs, and waits between all requests."
    log = []

    def fake_fetch(url, **_kwargs):
        log.append(url.removeprefix("https://example.org") or "/")
        if url.endswith("robots.txt"):
            return robots
        return Response(b'<html><body><a href="/a">a</a></body></html>', 200, url)

    with (
        patch.object(spider, "URL_STORE", UrlStore()),
        patch.object(spider, "fetch_url", side_effect=fake_fetch),
        patch.object(spider, "fetch_response", side_effect=fake_fetch),
        patch.object(spider, "sleep", side_effect=lambda _: log.append("sleep")),
    ):
        spider.focused_crawler("https://example.org", max_seen_urls=2, todo=todo)

    assert [entry for entry in log if entry != "sleep"] == expected
    requests = "".join("s" if entry == "sleep" else "r" for entry in log)
    assert "rr" not in requests


@pytest.mark.parametrize(
    ("user_agents", "robots", "expected"),
    [
        ("mybot/1.0", "User-agent: mybot\nDisallow: /", False),
        ("mybot/1.0", "User-agent: trafilatura\nDisallow: /", True),
        ("goodbot/1.0\nmybot/1.0", "User-agent: mybot\nDisallow: /", False),
    ],
)
def test_robots_custom_user_agents(user_agents, robots, expected):
    "robots.txt checks apply all configured USER_AGENTS (#1204)."
    config = settings.use_config()
    config["DEFAULT"]["USER_AGENTS"] = user_agents
    rules = spider.parse_robots("https://example.org/robots.txt", robots)
    params = spider.CrawlParameters("https://example.org", rules=rules, config=config)
    url = "https://example.org/page"
    assert params.is_valid_link(url) is expected
    assert spider.is_disallowed_by_robots(rules, "https://example.org", url, config) is (not expected)

    store = UrlStore()
    store.add_urls([url], visited=False)
    with patch.object(spider, "URL_STORE", store), patch.object(spider, "fetch_response", return_value=None) as fetch:
        spider.crawl_page(params)
    assert fetch.called is expected


def test_get_crawl_delay_custom_user_agents():
    "get_crawl_delay picks the longest Crawl-delay across configured USER_AGENTS and falls back to SLEEP_TIME (#1204)."
    robots_url = "https://example.org/robots.txt"

    config = settings.use_config()
    config["DEFAULT"]["SLEEP_TIME"] = "5"
    config["DEFAULT"]["USER_AGENTS"] = "mybot/1.0\notherbot/1.0"
    rules = spider.parse_robots(robots_url, "User-agent: mybot\nCrawl-delay: 3\nUser-agent: *\nCrawl-delay: 1")
    params = spider.CrawlParameters("https://example.org", rules=rules, config=config)
    assert spider.get_crawl_delay(params) == 3.0

    shorter_rules = spider.parse_robots(robots_url, "User-agent: *\nCrawl-delay: 1")
    params.rules = shorter_rules
    assert spider.get_crawl_delay(params) == 1.0

    zero_rules = spider.parse_robots(robots_url, "User-agent: *\nCrawl-delay: 0")
    params.rules = zero_rules
    assert spider.get_crawl_delay(params) == 0.0

    no_delay_rules = spider.parse_robots(robots_url, "User-agent: *\nDisallow: /private")
    params.rules = no_delay_rules
    assert spider.get_crawl_delay(params) == 5.0
