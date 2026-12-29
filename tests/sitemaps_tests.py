"""
Unit tests for sitemaps parsing.
"""

import gzip
import logging
import os
import sys
from configparser import ConfigParser
from unittest.mock import call, patch

import pytest
from courlan import get_hostinfo

import trafilatura
from trafilatura import downloads, sitemaps
from trafilatura.deduplication import is_similar_domain
from trafilatura.settings import DEFAULT_CONFIG
from trafilatura.utils import Response, decode_file

logging.basicConfig(stream=sys.stdout, level=logging.DEBUG)

pytestmark = pytest.mark.usefixtures("mock_network")

TEST_DIR = os.path.abspath(os.path.dirname(__file__))
RESOURCES_DIR = os.path.join(TEST_DIR, "resources")


def test_search():
    """Test search for sitemaps"""
    assert not sitemaps.sitemap_search("12345")
    assert not sitemaps.sitemap_search("12345.xml.gz")
    assert not sitemaps.sitemap_search("https://1.net/sitemap.xml.gz")
    assert not sitemaps.sitemap_search("https://bogusdomain.net/")


@pytest.mark.parametrize(("nested", "plain_text"), [(False, False), (True, False), (False, True)])
def test_search_returns_sorted_unique_urls(monkeypatch, nested, plain_text):
    root = "https://example.org/sitemap.xml" if nested or not plain_text else "https://example.org/sitemap"
    first = ["https://example.org/b", "https://example.org/a", "https://example.org/b"]
    second = ["https://example.org/b", "https://example.org/c"]

    def content(urls):
        if plain_text:
            return "\n".join(urls)
        return "<urlset>" + "".join(f"<url><loc>{url}</loc></url>" for url in urls) + "</urlset>"

    pages = {root: content(first)}
    expected = ["https://example.org/a", "https://example.org/b"]
    if nested:
        first_url = "https://example.org/sitemap-a.xml"
        second_url = "https://example.org/sitemap-b.xml"
        pages = {
            root: (
                "<sitemapindex>"
                f"<sitemap><loc>{first_url}</loc></sitemap>"
                f"<sitemap><loc>{second_url}</loc></sitemap>"
                "</sitemapindex>"
            ),
            first_url: content(first),
            second_url: content(second),
        }
        expected.append("https://example.org/c")
    monkeypatch.setattr(sitemaps, "fetch_url", lambda url, **kwargs: pages.get(url))
    monkeypatch.setattr(sitemaps, "is_live_page", lambda url, config: True)
    monkeypatch.setattr(sitemaps, "sleep", lambda seconds: None)

    assert sitemaps.sitemap_search(root) == expected


@pytest.mark.parametrize(
    ("size", "config_max", "expected"),
    [
        # within the sitemap size limit, above the general download cap
        (7_500, None, 100),
        # above the sitemap size limit: still rejected
        (15_000, None, 0),
        # a lower configured cap is raised to the sitemap limit
        (7_500, 1_000, 100),
        # a higher configured cap is kept
        (15_000, 20_000, 100),
    ],
)
def test_sitemap_size_limit(monkeypatch, size, config_max, expected):
    """Sitemaps up to MAX_SITEMAP_SIZE uncompressed are read, larger ones are rejected."""
    url = "https://example.org/sitemap.xml.gz"
    # shrink the limits to a few KB so the test stays small and fast:
    # general download cap (MAX_FILE_SIZE) 5 KB, sitemap limit 10 KB
    monkeypatch.setattr(sitemaps, "MAX_SITEMAP_SIZE", 10_000)
    config = ConfigParser()
    config.read_dict(DEFAULT_CONFIG)
    config.set("DEFAULT", "MAX_FILE_SIZE", str(config_max if config_max is not None else 5_000))
    # 100 URLs padded to reach roughly the target uncompressed size
    padding = max((size - 100 * 45) // 100, 0)
    xml = (
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + "".join(f"<url><loc>https://example.org/{i}-{'a' * padding}</loc></url>" for i in range(100))
        + "</urlset>"
    )
    assert len(xml.encode()) >= size
    payload = gzip.compress(xml.encode())
    monkeypatch.setattr(downloads, "HAS_PYCURL", False)
    monkeypatch.setattr(downloads, "_send_urllib_request", lambda u, no_ssl, cfg, method: Response(payload, 200, u))
    monkeypatch.setattr(sitemaps, "is_live_page", lambda u, config: True)
    assert len(sitemaps.sitemap_search(url, config=config)) == expected
    # the caller's config is never mutated by the raised limit
    assert config.getint("DEFAULT", "MAX_FILE_SIZE") == (config_max if config_max is not None else 5_000)
    assert DEFAULT_CONFIG.getint("DEFAULT", "MAX_FILE_SIZE") == 20000000


@pytest.mark.parametrize("namespace", ["", ' xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"'])
@pytest.mark.parametrize("index", [False, True])
def test_location_kind_comes_from_xml_structure(monkeypatch, namespace, index):
    root = "https://example.org/sitemap.xml"
    page = "https://example.org/article.xml"
    nested = "https://example.org/custom-map"
    page_map = f"<urlset{namespace}><url><loc>{page}</loc></url></urlset>"
    if index:
        pages = {
            root: f"<sitemapindex{namespace}><sitemap><loc>{nested}</loc></sitemap></sitemapindex>",
            nested: page_map,
        }
    else:
        pages = {root: page_map}
    fetched = []

    def fetch(url, **kwargs):
        fetched.append(url)
        return pages.get(url)

    monkeypatch.setattr(sitemaps, "fetch_url", fetch)
    monkeypatch.setattr(sitemaps, "is_live_page", lambda url, config: True)
    monkeypatch.setattr(sitemaps, "sleep", lambda seconds: None)

    assert sitemaps.sitemap_search(root) == [page]
    assert fetched == ([root, nested] if index else [root])


def test_parse_sitemap_without_fetching(monkeypatch):
    def unexpected_request(*args, **kwargs):
        pytest.fail("Parsing supplied sitemap text must not make network requests")

    monkeypatch.setattr(sitemaps, "fetch_url", unexpected_request)
    monkeypatch.setattr(sitemaps, "is_live_page", unexpected_request)
    url = "https://example.org/sitemap.xml"
    content = (
        "\ufeff \n<urlset>"
        "<url><loc>https://example.org/en/a</loc></url>"
        "<url><loc>https://example.org/de/b</loc></url>"
        "<url><loc>https://example.org/en/a</loc></url>"
        "<url><loc>https://otherdomain.net/en/c</loc></url></urlset>"
    )
    assert sitemaps.parse_sitemap(content, url) == ["https://example.org/de/b", "https://example.org/en/a"]
    assert sitemaps.parse_sitemap(content, url, target_lang="en", external=True) == [
        "https://example.org/en/a",
        "https://otherdomain.net/en/c",
    ]
    index = "<sitemapindex><sitemap><loc>https://example.org/part.xml</loc></sitemap></sitemapindex>"
    assert sitemaps.parse_sitemap(index, url) == ["https://example.org/part.xml"]
    assert sitemaps.parse_sitemap("https://example.org/a", "https://example.org/sitemap.txt") == ["https://example.org/a"]


@pytest.mark.parametrize("prefix", ["\n", "  \r\n", "\ufeff", "\ufeff\n"])
def test_leading_whitespace_before_sitemap(monkeypatch, prefix):
    url = "https://example.org/sitemap.xml"
    content = (
        prefix
        + '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>https://example.org/a</loc></url></urlset>'
    )
    assert sitemaps.is_plausible_sitemap(url, content) is True
    assert sitemaps.is_plausible_sitemap(url, prefix + "<!DOCTYPE html><html><body/></html>") is False

    monkeypatch.setattr(sitemaps, "fetch_url", lambda u, **kwargs: content if u == url else None)
    monkeypatch.setattr(sitemaps, "is_live_page", lambda u, config: True)
    monkeypatch.setattr(sitemaps, "sleep", lambda seconds: None)
    assert sitemaps.sitemap_search(url) == ["https://example.org/a"]


def test_plain_text_sitemap_html_and_quotes():
    # an HTML page whose <html> tag comes after a long comment is not a TXT sitemap
    html = "<!DOCTYPE html>\n<!-- " + "x" * 150 + " -->\n<html><body><a href='https://example.org/page'>Page</a></body></html>"
    assert sitemaps.is_plausible_sitemap("https://example.org/sitemap", html) is False
    assert sitemaps.is_plausible_sitemap("https://example.org/sitemap", html.lower()) is False
    assert sitemaps.parse_sitemap(html, "https://example.org/sitemap") == []
    # closing single quotes are not part of the link, inner apostrophes are kept
    url = "https://example.org/sitemap.txt"
    assert sitemaps.parse_sitemap("'https://example.org/page'", url) == ["https://example.org/page"]
    assert sitemaps.parse_sitemap("https://example.org/it's-here\n", url) == ["https://example.org/it%27s-here"]


@pytest.mark.parametrize(
    "url",
    [
        "https://example.org/sitemap.xml?page=1",
        "https://example.org/sitemap.xml/",
        "https://example.org/sitemap/index",
        "https://example.org/sitemap.txt",
    ],
)
def test_explicit_sitemap_urls(monkeypatch, url):
    if url.endswith(".txt"):
        content = "https://example.org/a\n"
    else:
        content = (
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>https://example.org/a</loc></url></urlset>'
        )
    monkeypatch.setattr(sitemaps, "fetch_url", lambda u, **kwargs: content if u == url else None)
    monkeypatch.setattr(sitemaps, "is_live_page", lambda u, config: True)
    monkeypatch.setattr(sitemaps, "sleep", lambda seconds: None)
    assert sitemaps.sitemap_search(url) == ["https://example.org/a"]


def test_parse_sitemap_invalid_input():
    url = "https://example.org/sitemap.xml"
    with pytest.raises(TypeError, match="content must be a string"):
        sitemaps.parse_sitemap(b"<urlset/>", url)
    assert sitemaps.parse_sitemap("<urlset><url><loc>https://example.org/a</loc></url></urlset>", "invalid-url") == []
    assert sitemaps.parse_sitemap("<urlset>\ud800</urlset>", url) == []


HREFLANG_ENTRY = (
    "<url><loc>https://example.org/en/a</loc>"
    '<xhtml:link rel="alternate" hreflang="en" href="https://example.org/en/a"/>'
    '<xhtml:link rel="alternate" hreflang="en-gb" href="https://example.org/en-gb/a"/>'
    '<xhtml:link rel="alternate" hreflang="de" href="https://example.org/de/a"/>'
    '<xhtml:link rel="alternate" hreflang="x-default" href="https://example.org/a"/>'
    "</url>"
)


@pytest.mark.parametrize(
    ("entries", "root", "target_lang", "expected"),
    [
        (
            HREFLANG_ENTRY + "<url><loc>https://example.org/news/b</loc></url>",
            "urlset",
            "en",
            ["https://example.org/en/a", "https://example.org/news/b"],
        ),
        (
            HREFLANG_ENTRY + "<url><loc>https://example.org/news/b</loc></url>",
            "urlset",
            "de",
            ["https://example.org/de/a", "https://example.org/news/b"],
        ),
        (
            (
                "<url><loc>https://example.org/c</loc>"
                '<xhtml:link rel="alternate" hreflang="x-default" href="https://example.org/c"/>'
                '<xhtml:link rel="alternate" hreflang="EN_GB" href="https://example.org/en-gb/c"/>'
                "</url>"
            ),
            "urlset",
            "en",
            ["https://example.org/en-gb/c"],
        ),
        (
            (
                "<url><loc>https://example.org/fr/d</loc>"
                '<xhtml:link rel="alternate" hreflang="fr" href="https://example.org/fr/d"/>'
                '<xhtml:link rel="alternate" hreflang="x-default" href="https://example.org/d"/>'
                "</url>"
            ),
            "urlset",
            "en",
            ["https://example.org/d"],
        ),
        (
            (
                "<sitemap><loc>https://example.org/sitemap-en.xml</loc>"
                '<xhtml:link rel="alternate" hreflang="de" href="https://example.org/sitemap-de.xml"/>'
                "</sitemap>"
            ),
            "sitemapindex",
            "de",
            ["https://example.org/sitemap-de.xml"],
        ),
    ],
)
def test_parse_sitemap_hreflang_one_link_per_entry(entries, root, target_lang, expected):
    content = (
        f'<{root} xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:xhtml="http://www.w3.org/1999/xhtml">'
        f"{entries}</{root}>"
    )
    assert sitemaps.parse_sitemap(content, "https://example.org/sitemap.xml", target_lang=target_lang) == expected


@pytest.mark.parametrize(
    ("entries", "target_lang", "expected"),
    [
        (
            (
                "<url><loc>https://example.org/a</loc>"
                '<xhtml:link rel="alternate" hreflang="fr" href="https://other-site.fr/a"/>'
                '<xhtml:link rel="alternate" hreflang="x-default" href="https://example.org/a"/>'
                "</url>"
            ),
            "fr",
            ["https://example.org/a"],
        ),
        (
            (
                "<url><loc>https://example.org/b</loc>"
                '<xhtml:link rel="alternate" hreflang="fr" href="https://other-site.fr/b"/>'
                '<xhtml:link rel="alternate" hreflang="x-default" href="https://third-site.net/b"/>'
                "</url>"
            ),
            "fr",
            ["https://example.org/b"],
        ),
        (
            (
                "<url><loc>https://example.org/en/c</loc>"
                '<xhtml:link rel="alternate" hreflang="fr" href="https://example.org/de/c"/>'
                '<xhtml:link rel="alternate" hreflang="x-default" href="https://example.org/c"/>'
                "</url>"
            ),
            "fr",
            ["https://example.org/c"],
        ),
        (
            (
                "<url><loc>https://open.example.org/track/1</loc>"
                '<xhtml:link rel="alternate" hreflang="fr" href="https://open.example.org/intl-fr/track/1"/>'
                '<xhtml:link rel="alternate" hreflang="x-default" href="https://open.example.org/track/1"/>'
                "</url>"
            ),
            "fr",
            ["https://open.example.org/intl-fr/track/1"],
        ),
        (
            (
                "<url><loc>https://example.org/en/e</loc>"
                '<xhtml:link rel="alternate" hreflang="fr" href=""/>'
                '<xhtml:link rel="alternate" hreflang="x-default" href="https://example.org/e"/>'
                "</url>"
            ),
            "fr",
            ["https://example.org/e"],
        ),
    ],
)
def test_parse_sitemap_hreflang_fallback(entries, target_lang, expected):
    content = (
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:xhtml="http://www.w3.org/1999/xhtml">'
        f"{entries}</urlset>"
    )
    assert sitemaps.parse_sitemap(content, "https://example.org/sitemap.xml", target_lang=target_lang) == expected


def test_parse_sitemap_loc_outside_entry():
    content = "<urlset><loc>https://example.org/a</loc></urlset>"
    assert sitemaps.parse_sitemap(content, "https://example.org/sitemap.xml") == ["https://example.org/a"]


def test_extraction():
    """Test simple link extraction"""
    # link handling
    url, domain, baseurl = "https://www.sitemaps.org/sitemap.xml", "sitemaps.org", "https://www.sitemaps.org"
    sitemap = sitemaps.SitemapObject(baseurl, domain, [])
    sitemap.handle_link(url)
    assert len(sitemap.sitemap_urls) == 1
    assert not sitemap.urls

    # same URL
    url, domain, baseurl = "https://www.sitemaps.org/sitemap.xml", "sitemaps.org", "https://www.sitemaps.org"
    sitemap = sitemaps.SitemapObject(baseurl, domain, [url])
    sitemap.current_url = url
    sitemap.handle_link(url)
    assert len(sitemap.sitemap_urls) == 1
    assert not sitemap.urls

    # malformed link
    sitemap = sitemaps.SitemapObject("https://example.org", "example.org", ["https://example.org/sitemap.xml"])
    sitemap.handle_link("http://[::1")
    assert len(sitemap.sitemap_urls) == 1
    assert not sitemap.urls

    sitemap = sitemaps.SitemapObject("https://example.org", "example.org", ["https://example.org/sitemap.xml"])
    sitemap.handle_link("https://mydomain")
    assert len(sitemap.sitemap_urls) == 1
    assert not sitemap.urls

    sitemap = sitemaps.SitemapObject("https://example.org", "example.org", ["https://example.org/sitemap.xml"])
    sitemap.handle_link("https://mydomain.wordpress.com/1")
    assert len(sitemap.sitemap_urls) == 1
    assert sitemap.urls == ["https://mydomain.wordpress.com/1"]

    sitemap = sitemaps.SitemapObject("https://programtalk.com", "programtalk.com", ["https://programtalk.com/sitemap.xml"])
    sitemap.handle_link(
        "http://programtalk.com/java-api-usage-examples/org.apache.xml.security.stax.securityEvent.SecurityEvent"
    )
    assert len(sitemap.sitemap_urls) == 1
    assert sitemap.urls == [
        "http://programtalk.com/java-api-usage-examples/org.apache.xml.security.stax.securityEvent.SecurityEvent"
    ]

    # similar domain names
    assert not is_similar_domain("kleins-weindepot.de", "eurosoft.net")
    assert is_similar_domain("kleins-weindepot.de", "weindepot.info")
    assert is_similar_domain("airport-frankfurt.de", "frankfurt-airport.com")

    # subdomain vs. domain: de.sitemaps.org / sitemaps.org
    url = "https://de.sitemaps.org/1"
    sitemap_url = "https://de.sitemaps.org/sitemap.xml"
    domain, baseurl = get_hostinfo(sitemap_url)
    sitemap = sitemaps.SitemapObject(baseurl, domain, [])
    sitemap.handle_link(url)
    assert not sitemap.sitemap_urls
    assert sitemap.urls == [url]

    # diverging domains
    url = "https://www.software.info/1"
    sitemap_urls = ["https://example.org/sitemap.xml"]
    domain, baseurl = get_hostinfo(sitemap_urls[0])
    sitemap = sitemaps.SitemapObject(baseurl, domain, sitemap_urls)
    sitemap.handle_link(url)
    assert len(sitemap.sitemap_urls) == 1
    assert not sitemap.urls

    # don't take this one?
    # url = 'https://subdomain.sitemaps.org/1'
    # sitemap_url = 'https://www.sitemaps.org/sitemap.xml'
    # domain, baseurl = get_hostinfo(sitemap_url)
    # sitemap.handle_link(url)  #  (url, '0')

    # safety belts
    assert sitemaps.is_plausible_sitemap("http://example.org/sitemap.xml.gz", None) is False
    assert sitemaps.is_plausible_sitemap("http://example.org/sitemap.xml.gz", b"\x1f\x8bABC") is False
    assert sitemaps.is_plausible_sitemap("http://example.org/sitemap.xml", "ABC") is False
    assert sitemaps.is_plausible_sitemap("http://test.org/sitemap.xml", "<!DOCTYPE html><html><body/></html>") is False
    assert sitemaps.is_plausible_sitemap("http://test.org/sitemap", "<!DOCTYPE html><html><body/></html>") is False
    # invalid
    sitemap = sitemaps.SitemapObject(baseurl, domain, [])
    sitemap.content = "<html>\n</html>"
    sitemap.extract_sitemap_links()
    assert not sitemap.sitemap_urls
    assert not sitemap.urls

    # parsing a file
    url, domain, baseurl = "http://www.sitemaps.org/sitemap.xml", "sitemaps.org", "http://www.sitemaps.org"
    filepath = os.path.join(RESOURCES_DIR, "sitemap.xml")
    with open(filepath, encoding="utf-8") as f:
        teststring = f.read()
    assert sitemaps.is_plausible_sitemap("http://sitemaps.org/sitemap.xml", teststring) is True
    sitemap = sitemaps.SitemapObject(baseurl, domain, [])
    sitemap.content = teststring
    sitemap.extract_sitemap_links()
    assert not sitemap.sitemap_urls
    assert len(sitemap.urls) == 84

    # nested sitemaps
    url, domain, baseurl = "http://www.example.com/sitemap.xml", "example.com", "http://www.example.com"
    filepath = os.path.join(RESOURCES_DIR, "sitemap2.xml")
    with open(filepath, encoding="utf-8") as f:
        teststring = f.read()
    sitemap = sitemaps.SitemapObject(baseurl, domain, [url])
    sitemap.content = teststring
    sitemap.extract_sitemap_links()
    assert sitemap.sitemap_urls == [
        "http://www.example.com/sitemap.xml",
        "http://www.example.com/sitemap1.xml.gz",
        "http://www.example.com/sitemap2.xml.gz",
    ]
    assert not sitemap.urls

    # hreflang
    sitemap = sitemaps.SitemapObject("https://test.org/", "test.org", [], "en")
    sitemap.content = (
        '<?xml version="1.0" encoding="UTF-8"?><urlset><url><loc>http://www.test.org/english/page.html</loc></url></urlset>'
    )
    sitemap.process()
    assert (sitemap.sitemap_urls, sitemap.urls) == ([], ["http://www.test.org/english/page.html"])
    filepath = os.path.join(RESOURCES_DIR, "sitemap-hreflang.xml")
    with open(filepath, encoding="utf-8") as f:
        teststring = f.read()
    sitemap = sitemaps.SitemapObject(baseurl, domain, [], "de")
    sitemap.current_url = url
    sitemap.content = teststring
    sitemap.process()
    assert sitemap.sitemap_urls == ["http://www.example.com/sitemap-de.xml.gz"]
    assert len(sitemap.urls) > 0
    assert "http://www.example.com/english/page.html" not in sitemap.urls

    sitemap = sitemaps.SitemapObject(baseurl, domain, [], "de)|(.")
    sitemap.current_url = url
    sitemap.content = teststring
    sitemap.process()
    assert sitemap.sitemap_urls == ["http://www.example.com/sitemap2.xml.gz"]

    # GZ-compressed sitemaps
    url, domain, baseurl = "https://www.sitemaps.org/sitemap.xml", "sitemaps.org", "https://www.sitemaps.org"
    filepath = os.path.join(RESOURCES_DIR, "sitemap.xml.gz")
    with open(filepath, "rb") as f:
        teststring = f.read()
    teststring = decode_file(teststring)
    assert sitemaps.is_plausible_sitemap("http://example.org/sitemap.xml.gz", teststring) is True
    sitemap = sitemaps.SitemapObject(baseurl, domain, [url])
    sitemap.content = teststring
    sitemap.extract_sitemap_links()
    assert len(sitemap.sitemap_urls) == 1
    assert len(sitemap.urls) == 84

    # check contents
    assert sitemaps.is_plausible_sitemap("http://example.org/sitemap.xml.gz?value=1", teststring) is True

    # TXT links
    content = "Tralala\nhttps://test.org/1\nhttps://test.org/2"
    assert sitemaps.is_plausible_sitemap("http://example.org/sitemap", content) is True
    sitemap = sitemaps.SitemapObject("https://test.org/", "test.org", [])
    sitemap.content = "Tralala\nhttps://test.org/1\nhttps://test.org/2"
    sitemap.process()
    assert (sitemap.sitemap_urls, sitemap.urls) == ([], ["https://test.org/1", "https://test.org/2"])

    # TXT links + language
    sitemap = sitemaps.SitemapObject("https://test.org/", "test.org", [], "en")
    sitemap.content = "Tralala\nhttps://test.org/en/1\nhttps://test.org/en/2\nhttps://test.org/es/3"
    sitemap.process()
    assert (sitemap.sitemap_urls, sitemap.urls) == ([], ["https://test.org/en/1", "https://test.org/en/2"])

    # XML sitemap with matching hreflang links: return after the langlink pass
    sitemap = sitemaps.SitemapObject("https://example.org", "example.org", [], "de")
    sitemap.current_url = "https://example.org/sitemap.xml"
    sitemap.content = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:xhtml="http://www.w3.org/1999/xhtml">'
        "<url><loc>https://example.org/page</loc>"
        '<xhtml:link rel="alternate" hreflang="de" href="https://example.org/de/page"/>'
        "</url></urlset>"
    )
    sitemap.process()
    assert sitemap.urls == ["https://example.org/de/page"]


def test_robotstxt():
    """Check if sitemaps can be found over robots.txt"""
    assert not sitemaps.find_robots_sitemaps("https://http.org")
    baseurl = "https://httpbun.com"
    assert not sitemaps.find_robots_sitemaps(baseurl)
    assert not sitemaps.extract_robots_sitemaps("# test", baseurl)
    assert not sitemaps.extract_robots_sitemaps("# test" * 10000, baseurl)
    assert sitemaps.extract_robots_sitemaps("sitemap: https://example.org/sitemap.xml", baseurl) == [
        "https://example.org/sitemap.xml"
    ]
    assert sitemaps.extract_robots_sitemaps("sitemap: http://[::1\nsitemap: /sitemap.xml", baseurl) == [
        "https://httpbun.com/sitemap.xml"
    ]
    # robots.txt files above 10000 characters are still read
    long_robots = "User-agent: *\n" + "Disallow: /private/\n" * 600 + "Sitemap: https://example.org/sitemap.xml\n"
    assert len(long_robots) > 10000
    assert sitemaps.extract_robots_sitemaps(long_robots, baseurl) == ["https://example.org/sitemap.xml"]


def test_sitemap_index_with_target_lang():
    "Regression: with target_lang, sitemaps processed while others are queued must keep their links."
    pages = {
        "https://example.org/robots.txt": "Sitemap: https://example.org/sitemap_index.xml\n",
        "https://example.org/sitemap_index.xml": (
            '<?xml version="1.0" encoding="UTF-8"?><sitemapindex>'
            "<sitemap><loc>https://example.org/sub1.xml</loc></sitemap>"
            "<sitemap><loc>https://example.org/sub2.xml</loc></sitemap>"
            "</sitemapindex>"
        ),
        "https://example.org/sub1.xml": (
            '<?xml version="1.0" encoding="UTF-8"?><urlset>'
            "<url><loc>https://example.org/de/a1.html</loc></url>"
            "<url><loc>https://example.org/de/a2.html</loc></url></urlset>"
        ),
        "https://example.org/sub2.xml": (
            '<?xml version="1.0" encoding="UTF-8"?><urlset>'
            "<url><loc>https://example.org/de/b1.html</loc></url>"
            "<url><loc>https://example.org/de/b2.html</loc></url></urlset>"
        ),
    }
    expected = [
        "https://example.org/de/a1.html",
        "https://example.org/de/a2.html",
        "https://example.org/de/b1.html",
        "https://example.org/de/b2.html",
    ]
    with (
        patch.object(sitemaps, "fetch_url", lambda url, *a, **kw: pages.get(url)),
        patch.object(sitemaps, "is_live_page", lambda u, c: True),
        patch.object(sitemaps, "sleep", lambda s: None),
    ):
        assert sorted(sitemaps.sitemap_search("https://example.org")) == expected
        assert sorted(sitemaps.sitemap_search("https://example.org", target_lang="de")) == expected


@pytest.mark.parametrize("search_url", ["https://example.org/blog", "http://example.org/blog", "https://www.example.org/blog"])
@pytest.mark.parametrize("sitemap_host", ["https://example.org", "https://www.example.org", "http://www.example.org"])
def test_subpage_filter_ignores_scheme_and_www(monkeypatch, search_url, sitemap_host):
    "regression #1011: the subpage filter must not depend on how the sitemap spells scheme and host"
    wanted = [f"{sitemap_host}/blog/a", f"{sitemap_host}/blog/sub/b"]
    body = "<urlset>" + "".join(f"<url><loc>{u}</loc></url>" for u in [*wanted, f"{sitemap_host}/news/c"]) + "</urlset>"
    # no robots.txt, the standard sitemap location is tried
    monkeypatch.setattr(sitemaps, "fetch_url", lambda url, **kwargs: body if url.endswith("/sitemap.xml") else None)
    monkeypatch.setattr(sitemaps, "is_live_page", lambda url, config: True)
    monkeypatch.setattr(sitemaps, "sleep", lambda seconds: None)
    assert sitemaps.sitemap_search(search_url) == wanted


def test_subpage_filter_keeps_other_hosts_out(monkeypatch):
    "With external links allowed, only the requested host and path are kept."
    urls = [
        "https://www.example.org/blog/a",
        "https://other.org/blog/b",
        "https://notexample.org/blog/c",
        "https://blog.example.org/blog/d",
    ]
    body = "<urlset>" + "".join(f"<url><loc>{u}</loc></url>" for u in urls) + "</urlset>"
    monkeypatch.setattr(sitemaps, "fetch_url", lambda url, **kwargs: body if url.endswith("/sitemap.xml") else None)
    monkeypatch.setattr(sitemaps, "is_live_page", lambda url, config: True)
    monkeypatch.setattr(sitemaps, "sleep", lambda seconds: None)
    assert sitemaps.sitemap_search("https://example.org/blog", external=True) == ["https://www.example.org/blog/a"]


def test_lang_filter_before_cleaning():
    "Language-root URLs with trailing slashes must be filtered even if cleaning strips the slash."
    sitemap = sitemaps.SitemapObject("https://www.sitemaps.org", "sitemaps.org", [], target_lang="de")
    sitemap.handle_link("https://www.sitemaps.org/da/")
    sitemap.handle_link("https://www.sitemaps.org/da/faq.html")
    assert not sitemap.urls
    sitemap.handle_link("https://www.sitemaps.org/de/faq.html")
    assert sitemap.urls == ["https://www.sitemaps.org/de/faq.html"]


def test_guess_order():
    "Without robots.txt hints, the most common sitemap location must be tried first."
    fetched = []

    def fake_fetch(url, *a, **kw):
        fetched.append(url)

    with (
        patch.object(sitemaps, "fetch_url", fake_fetch),
        patch.object(sitemaps, "is_live_page", lambda u, c: True),
        patch.object(sitemaps, "sleep", lambda s: None),
    ):
        sitemaps.sitemap_search("https://example.org")
    assert fetched[0] == "https://example.org/robots.txt"
    assert fetched[1] == "https://example.org/sitemap.xml"


@pytest.mark.parametrize(
    ("start", "maps", "fetched", "expected"),
    [
        ("", {"sitemap.xml": ["a"], "sitemap.xml.gz": ["b"]}, ["sitemap.xml"], ["a"]),
        ("", {"sitemap.xml.gz": ["b"]}, ["sitemap.xml", "sitemap.xml.gz"], ["b"]),
        (
            "",
            {"sitemap.xml": ["part-a.xml", "part-b.xml"], "part-a.xml": ["a"], "part-b.xml": ["b"]},
            ["sitemap.xml", "part-b.xml", "part-a.xml"],
            ["a", "b"],
        ),
        (
            "",
            {"sitemap.xml": ["sitemap.xml.gz"], "sitemap": ["a"]},
            ["sitemap.xml", "sitemap.xml.gz", "sitemap"],
            ["a"],
        ),
        (
            "/blog",
            {"sitemap.xml": ["news/a"], "sitemap.xml.gz": ["blog/b"]},
            ["sitemap.xml", "sitemap.xml.gz"],
            ["blog/b"],
        ),
    ],
)
def test_stop_guessing_after_a_sitemap_yields_links(monkeypatch, start, maps, fetched, expected):
    base = "https://example.org"

    def fetch(url, **kwargs):
        entries = maps.get(url.removeprefix(f"{base}/"))
        if not entries:
            return None
        root, tag = ("sitemapindex", "sitemap") if entries[0].endswith((".xml", ".xml.gz")) else ("urlset", "url")
        locations = "".join(f"<{tag}><loc>{base}/{entry}</loc></{tag}>" for entry in entries)
        return f"<{root}>{locations}</{root}>"

    monkeypatch.setattr(sitemaps, "is_live_page", lambda url, config: True)
    monkeypatch.setattr(sitemaps, "find_robots_sitemaps", lambda url, config: [])
    with patch.object(sitemaps, "fetch_url", side_effect=fetch) as request, patch.object(sitemaps, "sleep") as wait:
        assert sitemaps.sitemap_search(f"{base}{start}", sleep_time=0.25) == [f"{base}/{page}" for page in expected]

    assert [args[0] for args, _ in request.call_args_list] == [f"{base}/{path}" for path in fetched]
    assert wait.call_args_list == [call(0.25)] * (len(fetched) - 1)


def test_whole():
    "Test whole process."
    results = sitemaps.sitemap_search("https://www.sitemaps.org", target_lang="de", max_sitemaps=1)
    assert len(results) == 8

    trafilatura.settings.MAX_SITEMAPS_SEEN = 1
    results = sitemaps.sitemap_search("https://www.sitemaps.org", target_lang="de")
    assert len(results) == 8


@pytest.mark.parametrize("prefix", ["", "sm:", "site-map:"])
@pytest.mark.parametrize("declaration", ["", '<?xml version="1.0" encoding="UTF-8"?>'])
@pytest.mark.parametrize("index", [False, True])
def test_sitemap_namespaces(prefix, declaration, index):
    """Namespace prefixes do not change page or nested sitemap discovery."""
    root, child = ("sitemapindex", "sitemap") if index else ("urlset", "url")
    namespace = f'xmlns{":" + prefix[:-1] if prefix else ""}="http://www.sitemaps.org/schemas/sitemap/0.9"'
    url = "https://example.org/nested.xml" if index else "https://example.org/page"
    sitemap = sitemaps.SitemapObject("https://example.org", "example.org", [])
    sitemap.current_url = "https://example.org/sitemap.xml"
    sitemap.content = (
        f"{declaration}<{prefix}{root} {namespace}>"
        f"<{prefix}{child}><{prefix}loc><![CDATA[{url}]]></{prefix}loc></{prefix}{child}>"
        f"</{prefix}{root}>"
    )
    sitemap.process()
    assert (sitemap.sitemap_urls, sitemap.urls) == (([url], []) if index else ([], [url]))


def test_sitemap_namespace_scope():
    """Ignore extension locations even when a prefix is rebound locally."""
    sitemap = sitemaps.SitemapObject("https://example.org", "example.org", [])
    sitemap.current_url = "https://example.org/sitemap.xml"
    sitemap.content = (
        '<s:urlset xmlns:s="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:image="urn:image">'
        "<s:url><s:loc>https://example.org/page</s:loc>"
        "<image:loc>https://example.org/image</image:loc>"
        '<s:loc xmlns:s="urn:other">https://example.org/other</s:loc>'
        "</s:url></s:urlset>"
    )
    sitemap.process()
    assert sitemap.urls == ["https://example.org/page"]


@pytest.mark.parametrize(
    "namespace",
    [
        "http://www.google.com/schemas/sitemap/0.84",
        "https://www.sitemaps.org/schemas/sitemap/0.9",
        "http://www.sitemaps.org/schemas/sitemap/0.9/",
        "http://www.sitemaps.org/schemas/sitemap/0.90",
    ],
)
@pytest.mark.parametrize("prefix", ["", "sm:"])
@pytest.mark.parametrize("index", [False, True])
def test_sitemap_namespace_variants(namespace, prefix, index):
    """Legacy, https and trailing-slash sitemap namespaces are accepted, extension locations are not."""
    root, child = ("sitemapindex", "sitemap") if index else ("urlset", "url")
    url = "https://example.org/nested.xml" if index else "https://example.org/page"
    sitemap = sitemaps.SitemapObject("https://example.org", "example.org", [])
    sitemap.current_url = "https://example.org/sitemap.xml"
    sitemap.content = (
        f'<{prefix}{root} xmlns{":" + prefix[:-1] if prefix else ""}="{namespace}"'
        ' xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">'
        f"<{prefix}{child}><{prefix}loc>{url}</{prefix}loc>"
        "<image:image><image:loc>https://example.org/image.jpg</image:loc></image:image>"
        f"</{prefix}{child}></{prefix}{root}>"
    )
    sitemap.process()
    assert (sitemap.sitemap_urls, sitemap.urls) == (([url], []) if index else ([], [url]))


@pytest.mark.parametrize("location", ["&external;", "https://example.org/&external;", "https://example.org/<nested/>"])
def test_sitemap_locations_do_not_expand_entities(location):
    """Location extraction does not resolve entities or concatenate child markup."""
    sitemap = sitemaps.SitemapObject("https://example.org", "example.org", [])
    sitemap.content = (
        '<!DOCTYPE urlset [<!ENTITY external SYSTEM "file:///not-a-sitemap-resource">]>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"<url><loc>{location}</loc></url></urlset>"
    )
    sitemap.extract_sitemap_links()
    assert not sitemap.urls


@pytest.mark.parametrize("index", [False, True])
@pytest.mark.parametrize(
    "location",
    ["\n    {url}\n  ", " {url}", "{url}\t", "\n  <![CDATA[{url}]]>\n"],
)
def test_sitemap_locations_ignore_surrounding_whitespace(location, index):
    """Pretty-printed locations are not dropped because of their indentation."""
    root, child = ("sitemapindex", "sitemap") if index else ("urlset", "url")
    url = "https://example.org/nested.xml" if index else "https://example.org/page"
    sitemap = sitemaps.SitemapObject("https://example.org", "example.org", [])
    sitemap.content = (
        f'<{root} xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"<{child}><loc>{location.format(url=url)}</loc></{child}></{root}>"
    )
    sitemap.extract_sitemap_links()
    assert (sitemap.sitemap_urls, sitemap.urls) == (([url], []) if index else ([], [url]))


def test_sitemap_namespace_link_limit(monkeypatch):
    """Namespaced extraction keeps the existing maximum-location bound."""
    monkeypatch.setattr(sitemaps, "MAX_LINKS", 1)
    sitemap = sitemaps.SitemapObject("https://example.org", "example.org", [])
    sitemap.content = (
        '<s:urlset xmlns:s="http://www.sitemaps.org/schemas/sitemap/0.9">'
        "<s:url><s:loc>https://example.org/first?a=1&amp;b=2</s:loc></s:url>"
        "<s:url><s:loc>https://example.org/second</s:loc></s:url></s:urlset>"
    )
    sitemap.extract_sitemap_links()
    assert sitemap.urls == ["https://example.org/first?a=1&b=2"]


@pytest.mark.parametrize("content", ["", "not an XML document"])
def test_sitemap_xml_without_a_root_is_ignored(content):
    """Malformed input cannot yield a sitemap location."""
    sitemap = sitemaps.SitemapObject("https://example.org", "example.org", [])
    sitemap.content = content
    sitemap.extract_sitemap_links()
    assert sitemap.urls == []
    assert sitemap.sitemap_urls == []


def test_sleep_time_defaults_to_config(monkeypatch):
    """Without an explicit sleep_time, the wait comes from SLEEP_TIME in the config."""
    config = ConfigParser()
    config.read_dict(DEFAULT_CONFIG)
    config.set("DEFAULT", "SLEEP_TIME", "10")
    robots = ["https://example.org/a.xml", "https://example.org/b.xml"]
    monkeypatch.setattr(sitemaps, "find_robots_sitemaps", lambda url, config: list(robots))
    monkeypatch.setattr(sitemaps, "is_live_page", lambda url, config: True)
    monkeypatch.setattr(sitemaps, "fetch_url", lambda url, **kwargs: None)

    with patch.object(sitemaps, "sleep") as mock_sleep:
        sitemaps.sitemap_search("https://example.org", config=config)
    assert mock_sleep.call_args_list == [call(10.0)]

    with patch.object(sitemaps, "sleep") as mock_sleep:
        sitemaps.sitemap_search("https://example.org", sleep_time=0.5, config=config)
    assert mock_sleep.call_args_list == [call(0.5)]


def dated_entries(tag, entries, prefix=""):
    "Sitemap entries as (location, lastmod) pairs, lastmod None for an undated entry."
    return "".join(
        f"<{prefix}{tag}><{prefix}loc>{location}</{prefix}loc>"
        + (f"<{prefix}lastmod>{lastmod}</{prefix}lastmod>" if lastmod is not None else "")
        + f"</{prefix}{tag}>"
        for location, lastmod in entries
    )


DATED = [
    ("old", "2023-11-26"),
    ("new", "2026-11-20T12:47:21+00:00"),
    ("same-day", "2026-11-01"),
    ("undated", None),
    ("unreadable", "last week"),
    ("partial", "2026-11"),
]


@pytest.mark.parametrize(
    ("namespace", "prefix"),
    [
        ("", ""),
        (' xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"', ""),
        (' xmlns:sm="http://www.google.com/schemas/sitemap/0.84"', "sm:"),
    ],
)
@pytest.mark.parametrize("index", [False, True])
def test_parse_sitemap_since(namespace, prefix, index):
    """Entries modified before `since` are skipped, undated and unreadable ones are kept."""
    root, tag, ext = ("sitemapindex", "sitemap", ".xml") if index else ("urlset", "url", "")
    entries = [(f"https://example.org/{name}{ext}", lastmod) for name, lastmod in DATED]
    content = f"<{prefix}{root}{namespace}>{dated_entries(tag, entries, prefix)}</{prefix}{root}>"
    url = "https://example.org/sitemap.xml"

    assert sitemaps.parse_sitemap(content, url, since="2026-11-01") == [
        f"https://example.org/{name}{ext}" for name in ("new", "partial", "same-day", "undated", "unreadable")
    ]
    assert len(sitemaps.parse_sitemap(content, url)) == len(DATED)


@pytest.mark.parametrize(
    ("lastmod", "target_lang", "expected"),
    [
        ("2026-11-20", "de", ["https://example.org/de/a"]),
        ("2026-11-20", None, ["https://example.org/en/a"]),
        ("2023-11-26", "de", []),
        ("2023-11-26", None, []),
    ],
)
def test_parse_sitemap_since_applies_to_hreflang_links(lastmod, target_lang, expected):
    entry = HREFLANG_ENTRY.replace("</url>", f"<lastmod>{lastmod}</lastmod></url>")
    content = (
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:xhtml="http://www.w3.org/1999/xhtml">'
        f"{entry}</urlset>"
    )
    url = "https://example.org/sitemap.xml"
    assert sitemaps.parse_sitemap(content, url, target_lang=target_lang, since="2026-11-01") == expected


def test_parse_sitemap_since_keeps_txt_and_loose_locations():
    txt = "https://example.org/a\nhttps://example.org/b"
    assert sitemaps.parse_sitemap(txt, "https://example.org/sitemap.txt", since="2026-11-01") == [
        "https://example.org/a",
        "https://example.org/b",
    ]
    loose = "<urlset><loc>https://example.org/loose</loc><lastmod>2020-01-01</lastmod></urlset>"
    assert sitemaps.parse_sitemap(loose, "https://example.org/sitemap.xml", since="2026-11-01") == [
        "https://example.org/loose"
    ]


@pytest.mark.parametrize("since", ["01/11/2026", "2026-11", "", "yesterday"])
def test_since_must_be_an_iso_date(monkeypatch, since):
    def unexpected_request(*args, **kwargs):
        raise AssertionError("no request expected")

    monkeypatch.setattr(sitemaps, "fetch_url", unexpected_request)
    monkeypatch.setattr(sitemaps, "is_live_page", unexpected_request)
    with pytest.raises(ValueError):
        sitemaps.parse_sitemap("<urlset/>", "https://example.org/sitemap.xml", since=since)
    with pytest.raises(ValueError):
        sitemaps.sitemap_search("https://example.org", since=since)


@pytest.mark.parametrize(
    ("start", "maps", "fetched", "expected"),
    [
        # old child sitemaps of an index are not downloaded
        (
            "",
            {"sitemap.xml": [("part-a.xml", "2023-11-26"), ("part-b.xml", "2026-11-20")], "part-b.xml": [("b", None)]},
            ["sitemap.xml", "part-b.xml"],
            ["b"],
        ),
        # a guessed sitemap with old entries only counts as found
        ("", {"sitemap.xml": [("a", "2023-11-26")], "sitemap.xml.gz": [("b", None)]}, ["sitemap.xml"], []),
        # old entries outside the subpage do not count, a later guess has a recent one inside
        (
            "/blog",
            {"sitemap.xml": [("news/a", "2023-11-26")], "sitemap.xml.gz": [("blog/b", "2026-11-20")]},
            ["sitemap.xml", "sitemap.xml.gz"],
            ["blog/b"],
        ),
        # old entries inside the subpage do count
        (
            "/blog",
            {"sitemap.xml": [("blog/a", "2023-11-26")], "sitemap.xml.gz": [("blog/b", "2026-11-20")]},
            ["sitemap.xml"],
            [],
        ),
    ],
)
def test_sitemap_search_since(monkeypatch, start, maps, fetched, expected):
    base = "https://example.org"

    def fetch(url, **kwargs):
        entries = maps.get(url.removeprefix(f"{base}/"))
        if not entries:
            return None
        root, tag = ("sitemapindex", "sitemap") if entries[0][0].endswith(".xml") else ("urlset", "url")
        return f"<{root}>{dated_entries(tag, [(f'{base}/{loc}', lastmod) for loc, lastmod in entries])}</{root}>"

    monkeypatch.setattr(sitemaps, "is_live_page", lambda url, config: True)
    monkeypatch.setattr(sitemaps, "find_robots_sitemaps", lambda url, config: [])
    monkeypatch.setattr(sitemaps, "sleep", lambda seconds: None)
    with patch.object(sitemaps, "fetch_url", side_effect=fetch) as request:
        assert sitemaps.sitemap_search(f"{base}{start}", since="2026-11-01") == [f"{base}/{page}" for page in expected]

    assert [args[0] for args, _ in request.call_args_list] == [f"{base}/{path}" for path in fetched]


URLSET = '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>https://example.org/a</loc></url></urlset>'
RSS_FEED = (
    '<rss version="2.0"><channel><title>Example</title><link>https://example.org/</link>'
    "<item><title>Post</title><link>https://example.org/b</link>"
    "<description>https://example.org/ignore</description></item></channel></rss>"
)
ATOM_FEED = (
    '<feed xmlns="http://www.w3.org/2005/Atom"><title>Example</title>'
    '<link href="https://example.org/feed/atom" rel="self"/>'
    "<entry><title>Post</title>"
    '<link href="https://example.org/b" rel="alternate"/>'
    '<link rel="replies" href="https://example.org/b/comments"/>'
    "</entry></feed>"
)
RDF_FEED = (
    '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns="http://purl.org/rss/1.0/">'
    '<channel rdf:about="https://example.org/feed.rdf"><title>Example</title><link>https://example.org/</link>'
    "<description>https://example.org/ignore</description>"
    '<items><rdf:Seq><rdf:li rdf:resource="https://example.org/skip"/></rdf:Seq></items></channel>'
    '<item rdf:about="https://example.org/b"><title>Post</title><link>https://example.org/b</link></item>'
    "</rdf:RDF>"
)
PREFIXES = ["\ufeff", "<!-- generator -->", "\ufeff<!-- generator -->"]


@pytest.mark.parametrize("prefix", PREFIXES)
def test_leading_comment_before_sitemap(prefix):
    "A comment or a BOM before the root element does not make an XML sitemap implausible."
    assert sitemaps.parse_sitemap(prefix + URLSET, "https://example.org/sitemap.xml") == ["https://example.org/a"]
    index = "<sitemapindex><sitemap><loc>https://example.org/part.xml</loc></sitemap></sitemapindex>"
    assert sitemaps.parse_sitemap(prefix + index, "https://example.org/sitemap.xml") == ["https://example.org/part.xml"]


@pytest.mark.parametrize("body", [RSS_FEED, ATOM_FEED, RDF_FEED], ids=["rss", "atom", "rdf"])
@pytest.mark.parametrize("prefix", PREFIXES)
def test_feed_listed_as_sitemap(body, prefix):
    "RSS, Atom and RDF documents listed as sitemaps yield their page links."
    assert sitemaps.parse_sitemap(prefix + body, "https://example.org/feed.xml") == ["https://example.org/b"]


def test_html_page_after_long_comment_is_not_a_sitemap():
    "An HTML page stays rejected when a long comment hides the <html> tag from the first 150 characters."
    page = "<!-- " + "x" * 200 + " --><html><body><a href='https://example.org/a'>x</a></body></html>"
    assert sitemaps.parse_sitemap(page, "https://example.org/sitemap") == []


@pytest.mark.parametrize(
    "robots",
    [
        "\ufeffSitemap: https://example.org/s.xml",
        "\ufeffsitemap: /s.xml",
        "\ufeffSitemap: https://example.org/s.xml # note\r\n",
    ],
)
def test_robots_leading_bom(robots):
    "A leading BOM does not hide a Sitemap line."
    assert sitemaps.extract_robots_sitemaps(robots, "https://example.org") == ["https://example.org/s.xml"]


def test_downloaded_sitemap_with_leading_comment(monkeypatch):
    "sitemap_search keeps a sitemap whose download starts with a comment."
    url = "https://example.org/sitemap.xml"
    content = "<!-- generator -->" + URLSET

    monkeypatch.setattr(sitemaps, "fetch_url", lambda fetched, **kwargs: content if fetched == url else None)
    monkeypatch.setattr(sitemaps, "is_live_page", lambda fetched, config: True)
    monkeypatch.setattr(sitemaps, "sleep", lambda seconds: None)
    assert sitemaps.sitemap_search(url) == ["https://example.org/a"]


@pytest.mark.parametrize("body", [RSS_FEED, ATOM_FEED, RDF_FEED], ids=["rss", "atom", "rdf"])
def test_robots_feed_is_read(monkeypatch, body):
    "A feed URL published in robots.txt is parsed as a feed, not as an empty sitemap."
    feed_url = "https://example.org/feed/rss"
    pages = {
        "https://example.org/robots.txt": f"\ufeffSitemap: {feed_url}\n",
        feed_url: "<!-- generator -->" + body,
    }

    monkeypatch.setattr(sitemaps, "fetch_url", lambda fetched, **kwargs: pages.get(fetched))
    monkeypatch.setattr(sitemaps, "is_live_page", lambda fetched, config: True)
    monkeypatch.setattr(sitemaps, "sleep", lambda seconds: None)
    assert sitemaps.sitemap_search("https://example.org/") == ["https://example.org/b"]


@pytest.mark.parametrize(
    "search_url,sitemap_loc,expected",
    [
        ("https://EXAMPLE.ORG/blog", "https://example.org/blog/post", ["https://example.org/blog/post"]),
        ("https://example.org/@user/", "https://example.org/%40user/post", ["https://example.org/%40user/post"]),
        ("https://example.org/%40user/", "https://example.org/@user/post", ["https://example.org/%40user/post"]),
    ],
)
def test_subpage_filter_ignores_case_and_encoding(monkeypatch, search_url, sitemap_loc, expected):
    "Subpage filtering matches regardless of host case or @ vs %40 encoding (#1161)."
    body = f"<urlset><url><loc>{sitemap_loc}</loc></url><url><loc>https://example.org/other/post</loc></url></urlset>"
    monkeypatch.setattr(sitemaps, "fetch_url", lambda url, **kwargs: body if url.endswith("/sitemap.xml") else None)
    monkeypatch.setattr(sitemaps, "is_live_page", lambda url, config: True)
    monkeypatch.setattr(sitemaps, "sleep", lambda seconds: None)
    assert sitemaps.sitemap_search(search_url, sleep_time=0) == expected
