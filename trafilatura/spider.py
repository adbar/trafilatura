# pylint:disable-msg=E0611,E1101,I1101
"""
Functions dedicated to website navigation and crawling/spidering.
"""

import logging
import re
from configparser import ConfigParser
from time import sleep
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from courlan import (
    UrlStore,
    extract_links,
    get_base_url,
    is_navigation_page,
    is_not_crawlable,
)

try:
    import py3langid
except ImportError:
    pass

from lxml.etree import XPath, tostring

from .baseline import baseline
from .downloads import USER_AGENT, fetch_response, fetch_url
from .htmlprocessing import prune_unwanted_nodes
from .settings import DEFAULT_CONFIG
from .utils import LANGID_FLAG, URL_BLACKLIST_REGEX, Response, decode_file, detectable_languages, load_html

LOGGER = logging.getLogger(__name__)

URL_STORE = UrlStore(compressed=False, strict=False)

ROBOTS_TXT_URL = "/robots.txt"
MAX_SEEN_URLS = 10
MAX_KNOWN_URLS = 100000

# delay and optional URL in a meta-refresh content value, e.g. "0; url=/new"
# the separator can be ";" or "," and the "url=" prefix is optional
REFRESH_CONTENT_REGEX = re.compile(r"[^;,]*[;,]\s*(?:url\s*=\s*)?(.*)", re.IGNORECASE)


def _get_user_agents(config: ConfigParser) -> list[str]:
    "Return the configured user-agents, or the default one."
    if myagents := config.get("DEFAULT", "USER_AGENTS", fallback="").strip():
        return [a.strip() for a in myagents.splitlines() if a.strip()]
    return [USER_AGENT]


def _can_fetch(rules: RobotFileParser | None, url: str, config: ConfigParser = DEFAULT_CONFIG) -> bool:
    "Check whether robots.txt allows fetching the URL for all configured user-agents."
    return rules is None or all(rules.can_fetch(ua, url) for ua in _get_user_agents(config))


class CrawlParameters:
    "Store necessary information to manage a focused crawl."

    __slots__ = [
        "_url_store",
        "base",
        "blacklist",
        "config",
        "i",
        "is_on",
        "known_num",
        "lang",
        "prune_xpath",
        "ref",
        "rules",
        "start",
    ]

    def __init__(
        self,
        start: str,
        lang: str | None = None,
        rules: RobotFileParser | None = None,
        prune_xpath: str | list[str] | None = None,
        config: ConfigParser = DEFAULT_CONFIG,
        blacklist: set[str] | None = None,
        *,
        url_store: UrlStore | None = None,
    ) -> None:
        self.start: str = start
        self.base: str = self._get_base_url(start)
        self.ref: str = self._get_reference(start)
        self.lang: str | None = lang
        self.config: ConfigParser = config
        self.rules: RobotFileParser | None = rules or get_rules(self.base, config)
        self.i: int = 0
        self.known_num: int = 0
        self.is_on: bool = True
        self.prune_xpath: str | list[str] | None = prune_xpath
        self.blacklist: set[str] = {URL_BLACKLIST_REGEX.sub("", b) for b in blacklist or ()}
        self._url_store = url_store

    @property
    def url_store(self) -> UrlStore:
        "Use the crawl's store or the current shared store for CLI and direct callers."
        return URL_STORE if self._url_store is None else self._url_store

    def _get_base_url(self, start: str) -> str:
        "Set reference domain for the crawl."
        base: str = get_base_url(start)
        if not base:
            raise ValueError(f"cannot start crawl: {start}")
        return base

    def _get_reference(self, start: str) -> str:
        "Determine the reference URL."
        return self.base + urlsplit(start).path.rsplit("/", 1)[0]

    def _is_within_reference(self, link: str) -> bool:
        "Check the origin and directory, excluding query strings and fragments."
        try:
            candidate, reference = urlsplit(link), urlsplit(self.ref)
        except ValueError:
            return False
        return (
            candidate.scheme.lower() == reference.scheme.lower()
            and candidate.netloc.lower() == reference.netloc.lower()
            and (candidate.path == reference.path or candidate.path.startswith(reference.path + "/"))
        )

    def update_metadata(self, url_store: UrlStore) -> None:
        "Adjust crawl data based on URL store info."
        self.is_on = self.base in url_store.urldict and not url_store.is_exhausted_domain(self.base)
        self.known_num = len(url_store.find_known_urls(self.base))

    def filter_list(self, todo: list[str] | None) -> list[str]:
        "Prepare the todo list, excluding invalid URLs."
        if not todo:
            return []
        return [u for u in todo if u != self.start and self._is_within_reference(u)]

    def is_valid_link(self, link: str) -> bool:
        "Run checks: robots.txt rules, URL type, crawl breadth and blacklist."
        return (
            _can_fetch(self.rules, link, self.config)
            and self._is_within_reference(link)
            and not is_not_crawlable(link)
            and URL_BLACKLIST_REGEX.sub("", link) not in self.blacklist
        )


def refresh_detection(
    htmlstring: str,
    homepage: str,
    config: ConfigParser = DEFAULT_CONFIG,
    rules: RobotFileParser | None = None,
    crawl_delay: float = 0,
) -> tuple[str | None, str | None]:
    "Check if there could be a redirection by meta-refresh tag."
    if "refresh" not in htmlstring.lower():
        return htmlstring, homepage

    html_tree = load_html(htmlstring)
    if html_tree is None:
        return htmlstring, homepage

    # test meta-refresh redirection, ignore tags inside <noscript>
    # https://stackoverflow.com/questions/2318446/how-to-follow-meta-refreshes-in-python
    result = next(
        (
            e.get("content", "")
            for e in html_tree.xpath("//meta[not(ancestor::noscript)]")
            if e.get("http-equiv", "").lower() == "refresh"
        ),
        "",
    )
    match = REFRESH_CONTENT_REGEX.match(result)
    url2 = match[1].strip().strip("'\"").strip() if match else ""
    if not url2 or url2.lower().startswith("javascript:"):
        LOGGER.info("no redirect found: %s", homepage)
        return htmlstring, homepage
    # relative URL, adapt using the page being processed
    url2 = urljoin(homepage, url2)
    # a refresh to the page itself would fetch it a second time
    if url2.rstrip("/") == homepage.rstrip("/"):
        LOGGER.info("refresh to the same page, skipping: %s", url2)
        return htmlstring, homepage
    if is_disallowed_by_robots(rules, homepage, url2, config):
        LOGGER.info("refresh target disallowed by robots.txt: %s", url2)
        return htmlstring, homepage
    # wait like between two regular requests, then fetch the target
    # and return its final URL, after HTTP redirects
    sleep(crawl_delay)
    response = fetch_response(url2, decode=False, config=config)
    if not response or not response.data or response.status != 200:
        LOGGER.warning("failed redirect: %s", url2)
        return None, None
    if is_disallowed_by_robots(rules, homepage, response.url, config):
        LOGGER.info("refresh target redirected to a path disallowed by robots.txt: %s", response.url)
        return htmlstring, homepage
    LOGGER.info("successful redirect: %s", response.url)
    return decode_file(response.data), response.url


def probe_alternative_homepage(
    homepage: str,
    config: ConfigParser = DEFAULT_CONFIG,
    rules: RobotFileParser | None = None,
    crawl_delay: float = 0,
) -> tuple[str | None, str | None, str | None]:
    "Check if the homepage is redirected and return appropriate values."
    response = fetch_response(homepage, decode=False, config=config)
    if not response or not response.data or response.status != 200:
        return None, None, None

    if response.url != homepage:
        if is_disallowed_by_robots(rules, homepage, response.url, config):
            LOGGER.info("homepage redirected to a path disallowed by robots.txt: %s", response.url)
            return None, None, None
        LOGGER.info("followed homepage redirect: %s", response.url)
        homepage = response.url

    # decode response
    htmlstring = decode_file(response.data)

    # is there a meta-refresh on the page?
    new_htmlstring, new_homepage = refresh_detection(htmlstring, homepage, config, rules, crawl_delay)
    if new_homepage is None:  # malformed or malicious content
        return None, None, None

    LOGGER.debug("fetching homepage OK: %s", new_homepage)
    return new_htmlstring, new_homepage, get_base_url(new_homepage)


def is_same_site(base_url: str, new_base_url: str) -> bool:
    "Check if a redirect only upgrades http to https and/or adds or drops a leading www."
    scheme, _, host = base_url.lower().partition("://")
    new_scheme, _, new_host = new_base_url.lower().partition("://")
    return host.removeprefix("www.") == new_host.removeprefix("www.") and (
        scheme == new_scheme or (scheme, new_scheme) == ("http", "https")
    )


def is_disallowed_by_robots(
    rules: RobotFileParser | None,
    reference: str,
    url: str,
    config: ConfigParser = DEFAULT_CONFIG,
) -> bool:
    "Check robots.txt for a URL on the same site as the reference URL, as can_fetch() ignores the host."
    return (
        rules is not None and is_same_site(get_base_url(reference), get_base_url(url)) and not _can_fetch(rules, url, config)
    )


def parse_robots(robots_url: str, data: str) -> RobotFileParser | None:
    "Parse a robots.txt file with the standard library urllib.robotparser."
    # https://github.com/python/cpython/blob/main/Lib/urllib/robotparser.py
    rules = RobotFileParser()
    rules.set_url(robots_url)
    # exceptions happening here
    try:
        rules.parse(data.splitlines())
    except Exception as exc:
        LOGGER.error("cannot read robots.txt: %s", exc)
        return None
    return rules


def get_rules(base_url: str, config: ConfigParser = DEFAULT_CONFIG) -> RobotFileParser | None:
    "Attempt to fetch and parse robots.txt file for a given website."
    robots_url = base_url + ROBOTS_TXT_URL
    data = fetch_url(robots_url, config=config)
    return parse_robots(robots_url, data) if data else None


def is_target_language(htmlstring: str, language: str | None) -> bool:
    """Run a baseline extraction and use a language detector to
    check if the content matches the target language.
    Return True if language checks are bypassed."""
    if htmlstring and language and LANGID_FLAG and language in (detectable_languages() or set()):
        _, text, _ = baseline(htmlstring)
        result, _ = py3langid.classify(text)
        return bool(result == language)
    return True


def is_still_navigation(todo: list[str]) -> bool:
    """Probe if there are still navigation URLs in the queue."""
    return any(is_navigation_page(url) for url in todo)


def process_links(
    htmlstring: str,
    params: CrawlParameters,
    url: str | None = "",
) -> None:
    """Examine the HTML code and process the retrieved internal links.
    Extract and filter new internal links after an optional language check.
    Store the links in todo-list while prioritizing the navigation ones."""
    if not is_target_language(htmlstring, params.lang):
        return

    if htmlstring and params.prune_xpath:
        xpaths = [params.prune_xpath] if isinstance(params.prune_xpath, str) else params.prune_xpath
        tree = load_html(htmlstring)
        if tree is not None:
            tree = prune_unwanted_nodes(tree, [XPath(x) for x in xpaths])
            htmlstring = tostring(tree).decode()

    candidates = extract_links(
        pagecontent=htmlstring,
        url=url or params.base,
        external_bool=False,
        language=params.lang,
        with_nav=True,
        strict=False,
    )

    links, links_priority = [], []
    for link in candidates:
        link = link.split("#", 1)[0]
        if not params.is_valid_link(link):
            continue
        if is_navigation_page(link):
            links_priority.append(link)
        else:
            links.append(link)

    params.url_store.add_urls(urls=links, appendleft=links_priority)


def process_response(
    response: Response | None,
    params: CrawlParameters,
) -> None:
    """Convert urllib3 response object and extract links."""
    if response is None or not response.data:
        return
    # add final document URL to known_links
    params.url_store.add_urls([response.url], visited=True)
    if response.status != 200:
        return

    # convert urllib3 response to string and proceed to link extraction
    final_base = get_base_url(response.url)
    if not is_same_site(params.base, final_base):
        return
    if is_disallowed_by_robots(params.rules, params.base, response.url, params.config):
        LOGGER.info("redirected to a path disallowed by robots.txt: %s", response.url)
        return
    url = response.url if final_base == params.base else params.base
    process_links(decode_file(response.data), params, url)


def get_crawl_delay(params: CrawlParameters) -> float:
    "Return the delay between requests set by robots.txt or the configuration."
    if params.rules is not None:
        delays = [
            float(delay) for ua in _get_user_agents(params.config) if (delay := params.rules.crawl_delay(ua)) is not None
        ]
        if delays:
            return max(delays)
    return params.config.getfloat("DEFAULT", "SLEEP_TIME")


def init_crawl(
    start: str,
    lang: str | None = None,
    rules: RobotFileParser | None = None,
    todo: list[str] | None = None,
    known: list[str] | None = None,
    prune_xpath: str | list[str] | None = None,
    config: ConfigParser = DEFAULT_CONFIG,
    blacklist: set[str] | None = None,
    *,
    url_store: UrlStore | None = None,
) -> CrawlParameters:
    """Initialize crawl by setting variables, copying values to the
    URL store and retrieving the initial page if the crawl starts."""
    # resume after a same-site redirect (e.g. http -> https): the saved
    # todo URLs use the redirected base, switch the start URL to match
    # so that filter_list() does not drop them
    if todo:
        base, todo_base = get_base_url(start), get_base_url(todo[0])
        if todo_base and todo_base != base and is_same_site(base, todo_base):
            start = start.replace(base, todo_base, 1)

    params = CrawlParameters(start, lang, rules, prune_xpath, config, blacklist, url_store=url_store)

    # known links count as visited, except the ones still waiting in the todo list
    pending = set(todo or ())
    params.url_store.add_urls(urls=[u for u in known or [] if u not in pending], visited=True)
    params.url_store.add_urls(urls=params.filter_list(todo))
    params.url_store.store_rules(params.base, params.rules)
    # robots.txt has just been requested
    if rules is None:
        sleep(get_crawl_delay(params))

    # visiting the start page if necessary
    if not todo:
        params.url_store.add_urls(urls=[params.start], visited=False)
        params = crawl_page(params, initial=True)
    else:
        params.update_metadata(params.url_store)

    return params


def crawl_page(
    params: CrawlParameters,
    initial: bool = False,
) -> CrawlParameters:
    """Examine a webpage, extract navigation links and links."""
    url = params.url_store.get_url(params.base)
    if not url or not _can_fetch(params.rules, url, params.config):
        params.update_metadata(params.url_store)
        return params

    if initial:
        # probe and process homepage, only count it if it could be fetched
        htmlstring, homepage, new_base_url = probe_alternative_homepage(
            url, params.config, params.rules, get_crawl_delay(params)
        )
        if htmlstring and homepage and new_base_url:
            params.i += 1
            params.url_store.add_urls([homepage], visited=True)
            # follow the site's http -> https upgrade and the redirects between the bare domain and www
            if is_same_site(params.base, new_base_url):
                params.ref = params.ref.replace(params.base, new_base_url, 1)
                params.base = new_base_url
                params.url_store.store_rules(params.base, params.rules)
                process_links(htmlstring, params, url=homepage)
    else:
        params.i += 1
        response = fetch_response(url, decode=False, config=params.config)
        process_response(response, params)

    # optional backup of gathered pages without nav-pages ? ...
    params.update_metadata(params.url_store)
    return params


def focused_crawler(
    homepage: str,
    max_seen_urls: int = MAX_SEEN_URLS,
    max_known_urls: int = MAX_KNOWN_URLS,
    todo: list[str] | None = None,
    known_links: list[str] | None = None,
    lang: str | None = None,
    config: ConfigParser = DEFAULT_CONFIG,
    rules: RobotFileParser | None = None,
    prune_xpath: str | list[str] | None = None,
) -> tuple[list[str], list[str]]:
    """Basic crawler targeting pages of interest within a website.

    Args:
        homepage: URL of the page to first page to fetch, preferably the homepage of a website.
        max_seen_urls: maximum number of pages to visit, stop iterations at this number or at the exhaustion of pages on the website, whichever comes first.
        max_known_urls: stop if the total number of pages "known" exceeds this number.
        todo: provide a previously generated list of pages to visit / crawl frontier.
        known_links: provide a list of previously known pages.
        lang: try to target links according to language heuristics.
        config: use a different configuration (configparser format).
        rules: provide politeness rules (urllib.robotparser.RobotFileParser() format).
        prune_xpath: remove unwanted elements from the HTML pages using XPath.

    Returns:
        List of pages to visit, possibly empty if there are no further pages to visit.
        List of known links.

    """
    url_store = UrlStore(compressed=False, strict=False)
    params = init_crawl(homepage, lang, rules, todo, known_links, prune_xpath, config, url_store=url_store)

    sleep_time = get_crawl_delay(params)
    fetched = 0

    # visit pages until a limit is reached, waiting after each fetched page
    while params.is_on and params.i < max_seen_urls and params.known_num < max_known_urls:
        if params.i > fetched:
            sleep(sleep_time)
            fetched = params.i
        params = crawl_page(params)

    # refocus todo-list on URLs without navigation?
    todo = list(dict.fromkeys(url_store.find_unvisited_urls(params.base)))
    # [u for u in todo if not is_navigation_page(u)]
    known_links = list(dict.fromkeys(url_store.find_known_urls(params.base)))
    return todo, known_links
