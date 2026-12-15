# pylint:disable-msg=E0611,I1101
"""
All functions needed to steer and execute downloads of web documents.
"""

import ipaddress
import logging
import os
import random
import socket
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor, as_completed
from configparser import ConfigParser
from copy import copy
from email.message import Message
from functools import partial
from http.cookiejar import CookieJar, LoadError, MozillaCookieJar
from importlib.metadata import version
from io import BytesIO
from time import sleep
from typing import Any, cast
from urllib.parse import urljoin, urlsplit
from urllib.request import Request

import certifi
import urllib3
from courlan import UrlStore, get_base_url

from .settings import DEFAULT_CONFIG, Extractor
from .utils import (
    URL_BLACKLIST_REGEX,
    Response,
    _capped,
    is_acceptable_length,
    lru_cache,
    make_chunks,
)

try:
    from urllib3.contrib.socks import SOCKSProxyManager

    PROXY_URL = os.environ.get("http_proxy")
except ImportError:
    PROXY_URL = None

try:
    import pycurl

    CURL_SHARE = pycurl.CurlShare()
    # available options:
    # https://curl.se/libcurl/c/curl_share_setopt.html
    CURL_SHARE.setopt(pycurl.SH_SHARE, pycurl.LOCK_DATA_DNS)
    CURL_SHARE.setopt(pycurl.SH_SHARE, pycurl.LOCK_DATA_SSL_SESSION)
    # not thread-safe
    # CURL_SHARE.setopt(pycurl.SH_SHARE, pycurl.LOCK_DATA_CONNECT)
    HAS_PYCURL = True
except ImportError:
    HAS_PYCURL = False


LOGGER = logging.getLogger(__name__)

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
_POOLS: dict[tuple[bool, bool, str | None], Any] = {}


def create_pool(ssrf_protection: bool = True, **args: Any) -> urllib3.PoolManager | Any:
    "Configure urllib3 download pool according to user-defined settings."
    if PROXY_URL:
        return SOCKSProxyManager(proxy_url=PROXY_URL, num_pools=50, **args)
    manager_class = _SafePoolManager if ssrf_protection else urllib3.PoolManager
    return manager_class(num_pools=50, **args)


# proxies libcurl reads from the environment on its own
CURL_PROXY_VARS = ("http_proxy", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY")


# advertises exactly the encodings urllib3 can decode
DEFAULT_HEADERS = urllib3.util.make_headers(accept_encoding=True)
USER_AGENT = "trafilatura/" + version("trafilatura") + " (+https://github.com/adbar/trafilatura)"
DEFAULT_HEADERS["User-Agent"] = USER_AGENT

# includes unofficial codes: https://en.wikipedia.org/wiki/List_of_HTTP_status_codes#Unofficial_codes
FORCE_STATUS = frozenset({429, 499, 500, 502, 503, 504, 509, 520, 521, 522, 523, 524, 525, 526, 527, 530, 598})

REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

CURL_SSL_ERRORS = {35, 54, 58, 59, 60, 64, 66, 77, 82, 83, 91}

# cap in seconds for backoff and Retry-After sleeps
MAX_BACKOFF = 30

# status retries, kept apart from the redirect budget libcurl spends on MAXREDIRS
MAX_STATUS_RETRIES = 2


_Sender = Callable[[str, bool, ConfigParser, str], Response | None]


def _level(method: str, level: int) -> int:
    "Liveness probes log failures at debug level."
    return level if method == "GET" else logging.DEBUG


class _SSLRetryError(Exception):
    "Internal signal: the secure transfer failed for SSL reasons, retry without verification."


# NAT64 well-known prefix (RFC 6052): the last 32 bits are the IPv4 destination
NAT64_PREFIX = ipaddress.IPv6Network("64:ff9b::/96")


def _normalize_ip(addr: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    "Parse an IP string, mapping IPv4-mapped and NAT64 IPv6 to plain IPv4."
    ip = ipaddress.ip_address(addr)
    if ip in NAT64_PREFIX:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return getattr(ip, "ipv4_mapped", None) or ip


def _ssrf_active(config: ConfigParser) -> bool:
    "SSRF filtering applies only to direct connections: with a proxy, the vetted address would be the proxy's."
    return not PROXY_URL and config.getboolean("DEFAULT", "SSRF_PROTECTION", fallback=True)


def _vet_peer(host: str) -> None:
    "Raise on a non-global peer address."
    if not _normalize_ip(host).is_global:
        raise OSError(f"SSRF protection: connection to non-public address blocked: {host}")


def _ssrf_opensocket(_purpose: int, address: Any) -> socket.socket | int:
    "pycurl OPENSOCKETFUNCTION that rejects non-global resolved IPs."
    try:
        _vet_peer(address.addr[0])
    except OSError as err:
        # pycurl only prints exceptions raised here
        LOGGER.warning("%s", err)
        return int(pycurl.SOCKET_BAD)
    return socket.socket(address.family, address.socktype, address.protocol)


class _SafeHTTPConnection(urllib3.connection.HTTPConnection):
    "Connection rejecting non-global peers, vetted post-connect so DNS rebinding cannot bypass it."

    def _new_conn(self) -> socket.socket:
        sock = super()._new_conn()
        try:
            _vet_peer(sock.getpeername()[0].split("%", 1)[0])  # strip IPv6 zone id
        except OSError as err:
            sock.close()
            # a connect error: aborts immediately under Retry(connect=0)
            raise urllib3.exceptions.NewConnectionError(self, str(err)) from err
        return sock


class _SafeHTTPSConnection(_SafeHTTPConnection, urllib3.connection.HTTPSConnection):
    pass


class _SafeHTTPConnectionPool(urllib3.HTTPConnectionPool):
    ConnectionCls = _SafeHTTPConnection


class _SafeHTTPSConnectionPool(urllib3.HTTPSConnectionPool):
    ConnectionCls = _SafeHTTPSConnection


class _SafePoolManager(urllib3.PoolManager):
    "PoolManager whose connections reject non-global IP addresses on every hop."

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.pool_classes_by_scheme = {"http": _SafeHTTPConnectionPool, "https": _SafeHTTPSConnectionPool}


@lru_cache(maxsize=4)
def _load_cookie_file(filename: str) -> MozillaCookieJar:
    "Load a Netscape-format cookie file once, keeping session cookies."
    jar = MozillaCookieJar()
    try:
        # expired cookies are left out when requests are sent
        jar.load(filename, ignore_discard=True, ignore_expires=True)
    except (OSError, LoadError) as err:
        LOGGER.error("cannot load cookie file: %s %s", filename, err)
    # an expiry of 0 marks a session cookie, Python < 3.13 reads it as expired
    for cookie in jar:
        if cookie.expires == 0:  # pragma: no cover
            cookie.expires, cookie.discard = None, True
    return jar


class _CookieResponse:
    "Minimal adapter exposing headers as an email Message for CookieJar.extract_cookies()."

    def __init__(self, msg: Message) -> None:
        self._msg = msg

    def info(self) -> Message:
        return self._msg


def _init_cookie_jar(config: ConfigParser) -> CookieJar:
    "Return a fresh per-request CookieJar seeded from COOKIE_FILE if configured."
    jar = CookieJar()
    if cookiefile := config.get("DEFAULT", "COOKIE_FILE", fallback="").strip():
        # copy entries so redirect Set-Cookie updates never mutate the cached file jar
        for cookie in _load_cookie_file(cookiefile):
            jar.set_cookie(copy(cookie))
    return jar


def _extract_response_cookies(jar: CookieJar, url: str, headers: Any) -> None:
    "Extract Set-Cookie headers from a response hop into the per-request CookieJar."
    raw_cookies: list[str] = []
    if hasattr(headers, "getlist"):
        raw_cookies = headers.getlist("set-cookie")
    elif hasattr(headers, "get_all"):
        raw_cookies = headers.get_all("set-cookie") or []
    elif hasattr(headers, "get"):
        single = headers.get("set-cookie")
        if isinstance(single, str):
            raw_cookies = [single]
    if not raw_cookies:
        return
    msg = Message()
    for cookie_hdr in raw_cookies:
        msg.add_header("Set-Cookie", cookie_hdr)
    try:
        jar.extract_cookies(cast("Any", _CookieResponse(msg)), Request(url))
    except ValueError:
        pass


def _apply_jar_cookies(jar: CookieJar, url: str, headers: dict[str, str]) -> dict[str, str]:
    "Return hop headers enriched with domain/path-matching cookies from jar."
    hop_headers = dict(headers)
    if len(jar):
        try:
            req = Request(url)
            jar.add_cookie_header(req)
        except ValueError:
            pass
        else:
            if jar_cookie := req.get_header("Cookie"):
                existing = hop_headers.get("Cookie")
                hop_headers["Cookie"] = f"{existing}; {jar_cookie}" if existing else jar_cookie
    return hop_headers


def _determine_headers(config: ConfigParser, url: str | None = None) -> dict[str, str]:
    "Overlay user-agent and cookies from the config file on the default headers."
    headers = dict(DEFAULT_HEADERS)
    # rotate over a series of user-agents
    if myagents := config.get("DEFAULT", "USER_AGENTS", fallback="").strip():
        headers["User-Agent"] = random.choice(myagents.splitlines())
    # https://developer.mozilla.org/en-US/docs/Web/HTTP/Cookies
    # a cookie file takes precedence, only cookies matching the URL are sent
    if cookiefile := config.get("DEFAULT", "COOKIE_FILE", fallback="").strip():
        if url:
            try:
                request = Request(url)
                _load_cookie_file(cookiefile).add_cookie_header(request)
            except ValueError:  # malformed URL, the request is sent without cookies
                pass
            else:
                if mycookie := request.get_header("Cookie"):
                    headers["Cookie"] = mycookie
    elif mycookie := config.get("DEFAULT", "COOKIE", fallback=None):
        headers["Cookie"] = mycookie
    return headers


def _initiate_pool(config: ConfigParser, no_ssl: bool = False) -> urllib3.PoolManager | Any:
    "Return the urllib3 pool manager for the HTTPS setting, SSRF protection and proxy."
    ssrf_protection = _ssrf_active(config)
    # never latch the SSRF or proxy setting
    key = (no_ssl, ssrf_protection, PROXY_URL)
    if key not in _POOLS:
        _POOLS[key] = create_pool(
            ssrf_protection=ssrf_protection,
            ca_certs=None if no_ssl else certifi.where(),
            cert_reqs="CERT_NONE" if no_ssl else "CERT_REQUIRED",
        )
    return _POOLS[key]


def _final_url(response: urllib3.BaseHTTPResponse, url: str) -> str:
    "Return the absolute URL of the page a urllib3 response comes from."
    # a Location header can be relative to the hop that sent it, which is not
    # the original URL after a cross-host redirect, and geturl() is empty when
    # the last hop was retried, so resolve the last redirect from the history
    history = response.retries.history if response.retries else ()
    for hop in reversed(history):
        if hop.redirect_location:
            return urljoin(hop.url or url, hop.redirect_location)
    # without a redirect, geturl() returns the request URI, which can be relative
    return urljoin(url, response.geturl() or url)


def _send_urllib_request(url: str, no_ssl: bool, config: ConfigParser, method: str = "GET") -> Response | None:
    "Send a single request with urllib3 (SSL or not) and return its result."
    try:
        pool_manager = _initiate_pool(config, no_ssl=no_ssl)
        base_headers = _determine_headers(config)
        jar = _init_cookie_jar(config)
        max_redirects = config.getint("DEFAULT", "MAX_REDIRECTS")
        timeout = config.getint("DEFAULT", "DOWNLOAD_TIMEOUT")
        current_url = url
        req_method = method
        redirects = 0
        # follow redirects manually so cookies from Set-Cookie are carried to subsequent hops
        per_hop_retry = urllib3.util.Retry(
            total=None,
            redirect=False,
            connect=0,
            # SSL errors count as "other": fail at once, the caller handles them
            other=0,
            # one immediate read retry, for a dropped keep-alive connection
            read=1,
            # statuses are retried in _send_request
            respect_retry_after_header=False,
        )

        while True:
            response = pool_manager.request(
                req_method,
                current_url,
                headers=_apply_jar_cookies(jar, current_url, base_headers),
                retries=per_hop_retry,
                timeout=timeout,
                preload_content=False,
            )
            location = (
                response.headers.get("location")
                if response.status in REDIRECT_STATUSES and hasattr(response.headers, "get")
                else None
            )
            if isinstance(location, str) and location:
                if redirects >= max_redirects:
                    if method == "HEAD":
                        # HEAD: a used-up redirect chain returns its last 3xx
                        break
                    response.close()
                    response.release_conn()
                    LOGGER.log(_level(method, logging.ERROR), "download error: %s too many redirects", url)
                    return None
                next_url = urljoin(current_url, location)
                if urlsplit(next_url).scheme.lower() not in ("http", "https"):
                    response.close()
                    response.release_conn()
                    LOGGER.log(_level(method, logging.ERROR), "download error: %s unsupported redirect scheme", url)
                    return None
                _extract_response_cookies(jar, current_url, response.headers)
                response.close()
                response.release_conn()
                if response.status == 303:
                    req_method = "GET"
                current_url = next_url
                redirects += 1
                continue
            break

        try:
            # HEAD: no body to read, a 303 turns it into a GET
            # decoded chunks, the cap applies to decompressed bytes: read_chunked()
            # leaves them compressed unless decode_content is explicitly set
            data = (
                b""
                if method == "HEAD"
                else _capped(response.stream(2**17, decode_content=True), config.getint("DEFAULT", "MAX_FILE_SIZE"))
            )
        finally:
            response.close()
            response.release_conn()

        # necessary for standardization
        resp = Response(data, response.status, _final_url(response, current_url))
        resp.store_headers(response.headers)
        return resp

    except Exception as err:
        # handshake failures surface as MaxRetryError with an SSLError reason
        cause = err.reason if isinstance(err, urllib3.exceptions.MaxRetryError) else err
        if not no_ssl and isinstance(cause, urllib3.exceptions.SSLError):
            raise _SSLRetryError(str(err)) from err
        LOGGER.log(_level(method, logging.ERROR), "download error: %s %s", url, err)

    return None


def _retry_delay(response: Response, backoff: float) -> float:
    "Return the capped wait before the next attempt, Retry-After takes precedence."
    try:
        backoff = urllib3.util.Retry().parse_retry_after((response.headers or {})["retry-after"])
    except (KeyError, ValueError, OverflowError, urllib3.exceptions.InvalidHeader):
        pass
    return min(MAX_BACKOFF, backoff)


def _send_request(send: _Sender, url: str, no_ssl: bool, config: ConfigParser, method: str = "GET") -> Response | None:
    "Send a request with the given backend, retry transient statuses, fall back on SSL errors."
    backoff = config.getint("DEFAULT", "DOWNLOAD_TIMEOUT") / 2 if method == "GET" else 1
    try:
        for attempt in range(MAX_STATUS_RETRIES + 1):
            response = send(url, no_ssl, config, method)
            if not response or response.status not in FORCE_STATUS or attempt == MAX_STATUS_RETRIES:
                break
            LOGGER.debug("retrying after status %s: %s", response.status, url)
            sleep(_retry_delay(response, backoff * 2**attempt))
    except _SSLRetryError as err:
        if not config.getboolean("DEFAULT", "INSECURE_SSL_FALLBACK", fallback=True):
            LOGGER.log(_level(method, logging.ERROR), "SSL error, INSECURE_SSL_FALLBACK is off: %s %s", url, err)
            return None
        # senders raise only when verification is on, so this recurses once
        LOGGER.log(_level(method, logging.WARNING), "retrying after SSL error: %s %s", url, err)
        return _send_request(send, url, True, config, method)
    return response


def _is_suitable_response(url: str, response: Response, options: Extractor) -> bool:
    "Check if the response conforms to formal criteria."
    if response.status != 200:
        LOGGER.error("not a 200 response: %s for URL %s", response.status, url)
        return False
    return is_acceptable_length(len(response.html or response.data or ""), options, url)


def fetch_url(
    url: str,
    no_ssl: bool = False,
    config: ConfigParser = DEFAULT_CONFIG,
    options: Extractor | None = None,
) -> str | None:
    """Downloads a web page and seamlessly decodes the response.

    Args:
        url: URL of the page to fetch.
        no_ssl: Do not try to establish a secure connection (to prevent SSLError).
        config: Pass configuration values for output control.
        options: Extraction options (supersedes config).

    Returns:
        Unicode string or None in case of failed downloads and invalid results.

    """
    config = options.config if options else config
    response = fetch_response(url, decode=True, no_ssl=no_ssl, config=config)
    if not response or not response.data:
        return None
    options = options or Extractor(config=config)
    return response.html if _is_suitable_response(url, response, options) else None


def fetch_response(
    url: str,
    *,
    decode: bool = False,
    no_ssl: bool = False,
    with_headers: bool = False,  # noqa: ARG001  # deprecated, kept for API compatibility
    config: ConfigParser = DEFAULT_CONFIG,
) -> Response | None:
    """Downloads a web page and returns a full response object.

    Args:
        url: URL of the page to fetch.
        decode: Use html attribute to decode the data (boolean).
        no_ssl: Don't try to establish a secure connection (to prevent SSLError).
        with_headers: Deprecated and ignored, headers are always stored.
        config: Pass configuration values for output control.

    Returns:
        Response object or None in case of failed downloads and invalid results.

    """
    LOGGER.debug("sending request: %s", url)
    response = _send_request(_send_pycurl_request if HAS_PYCURL else _send_urllib_request, url, no_ssl, config)
    if not response:  # None or data missing
        LOGGER.debug("request failed: %s", url)
        return None
    response.decode_data(decode, config.getint("DEFAULT", "MAX_FILE_SIZE"))
    return response


def is_live_page(url: str, config: ConfigParser = DEFAULT_CONFIG) -> bool:
    "Send a HTTP HEAD request without taking anything else into account."
    response = _send_request(_send_pycurl_request, url, False, config, "HEAD") if HAS_PYCURL else None
    # use urllib3 as backup when pycurl fails
    if response is None:
        response = _send_request(_send_urllib_request, url, False, config, "HEAD")
    return response is not None and response.status < 400


def filter_blacklist(urls: list[str], blacklist: set[str] | None) -> list[str]:
    "Remove the URLs found in the blacklist, compared without protocol and trailing slashes."
    if not blacklist:
        return urls
    keys = {URL_BLACKLIST_REGEX.sub("", b) for b in blacklist}
    return [u for u in urls if URL_BLACKLIST_REGEX.sub("", u) not in keys]


def add_to_compressed_dict(
    inputlist: list[str],
    blacklist: set[str] | None = None,
    url_filter: list[str] | None = None,
    url_store: UrlStore | None = None,
    compression: bool = False,
    verbose: bool = False,
) -> UrlStore:
    """Filter, convert input URLs and add them to domain-aware processing dictionary"""
    if url_store is None:
        url_store = UrlStore(compressed=compression, strict=False, verbose=verbose)

    inputlist = list(dict.fromkeys(inputlist))

    inputlist = filter_blacklist(inputlist, blacklist)

    if url_filter:
        inputlist = [u for u in inputlist if any(f in u for f in url_filter)]

    url_store.add_urls(inputlist)
    return url_store


def load_download_buffer(url_store: UrlStore, sleep_time: float = 5.0) -> tuple[list[str], UrlStore]:
    """Determine threading strategy and draw URLs respecting domain-based back-off rules."""
    while True:
        bufferlist = url_store.get_download_urls(time_limit=sleep_time, max_urls=10**5)
        if bufferlist or url_store.done:
            break
        sleep(sleep_time)
    return bufferlist, url_store


def _buffered_downloads(
    bufferlist: list[str],
    download_threads: int,
    worker: Callable[[str], Any],
    chunksize: int = 10000,  # max URLs materialized per batch (bounds in-flight futures)
) -> Generator[tuple[str, Any], None, None]:
    "Use a thread pool to perform a series of downloads."
    with ThreadPoolExecutor(max_workers=download_threads) as executor:
        for chunk in make_chunks(bufferlist, chunksize):
            future_to_url = {executor.submit(worker, url): url for url in chunk}
            for future in as_completed(future_to_url):
                yield future_to_url[future], future.result()


def buffered_downloads(
    bufferlist: list[str],
    download_threads: int,
    options: Extractor | None = None,
) -> Generator[tuple[str, str], None, None]:
    "Download queue consumer, single- or multi-threaded."
    worker = partial(fetch_url, options=options)

    return _buffered_downloads(bufferlist, download_threads, worker)


def buffered_response_downloads(
    bufferlist: list[str],
    download_threads: int,
    options: Extractor | None = None,
) -> Generator[tuple[str, Response], None, None]:
    "Download queue consumer, returns full Response objects."
    config = options.config if options else DEFAULT_CONFIG
    worker = partial(fetch_response, config=config)

    return _buffered_downloads(bufferlist, download_threads, worker)


def _parse_curl_headers(raw: bytes) -> dict[str, str]:
    "Parse accumulated header bytes, keeping only the last response of a redirect chain."
    # https://github.com/pycurl/pycurl/blob/master/examples/quickstart/response_headers.py
    # This will botch headers that are split on multiple lines...
    headers: dict[str, str] = {}
    for line in raw.decode("iso-8859-1", errors="replace").splitlines():
        # a new status line marks the next response in a redirect chain
        if line.startswith("HTTP/"):
            headers = {}
            continue
        name, sep, value = line.partition(":")
        if sep:
            headers[name.strip()] = value.strip()
    return headers


def _send_pycurl_request(url: str, no_ssl: bool, config: ConfigParser, method: str = "GET") -> Response | None:
    "Send a single request with libcurl and pycurl and return its result."
    # https://github.com/pycurl/pycurl/blob/master/examples/retriever-multi.py

    # init, let libcurl advertise and decompress the encodings it supports
    determined_headers = _determine_headers(config, url)
    cookie_header = determined_headers.pop("Cookie", None)
    headerlist = [
        f"{header}: {content}" for header, content in determined_headers.items() if header.lower() != "accept-encoding"
    ]

    # prepare curl request
    # https://curl.haxx.se/libcurl/c/curl_easy_setopt.html
    curl = pycurl.Curl()
    # share data
    curl.setopt(pycurl.SHARE, CURL_SHARE)
    curl.setopt(pycurl.HTTPHEADER, headerlist)
    curl.setopt(pycurl.ACCEPT_ENCODING, "")
    # enable libcurl's per-handle cookie engine without setting Cookie in HTTPHEADER
    curl.setopt(pycurl.COOKIEFILE, "")
    if cookie_header:
        curl.setopt(pycurl.COOKIE, cookie_header)
    curl.setopt(pycurl.FOLLOWLOCATION, 1)
    curl.setopt(pycurl.MAXREDIRS, config.getint("DEFAULT", "MAX_REDIRECTS"))
    curl.setopt(pycurl.TIMEOUT, config.getint("DEFAULT", "DOWNLOAD_TIMEOUT"))
    max_file_size = config.getint("DEFAULT", "MAX_FILE_SIZE")
    if method == "HEAD":
        curl.setopt(pycurl.NOBODY, True)
        curl.setopt(pycurl.CONNECTTIMEOUT, min(10, config.getint("DEFAULT", "DOWNLOAD_TIMEOUT")))
    else:
        # pre-transfer abort on a known Content-Length, the write callback is the actual enforcement
        curl.setopt(pycurl.MAXFILESIZE, max_file_size)
    curl.setopt(pycurl.NOSIGNAL, 1)

    # short write aborts the transfer once the decoded body exceeds the cap
    bodybytes = bytearray()

    def _capped_write(chunk: bytes) -> int | None:
        bodybytes.extend(chunk)
        return 0 if len(bodybytes) > max_file_size else None

    curl.setopt(pycurl.WRITEFUNCTION, _capped_write)

    if no_ssl:
        curl.setopt(pycurl.SSL_VERIFYPEER, 0)
        curl.setopt(pycurl.SSL_VERIFYHOST, 0)
    else:
        curl.setopt(pycurl.CAINFO, certifi.where())

    headerbytes = BytesIO()
    curl.setopt(pycurl.HEADERFUNCTION, headerbytes.write)

    # restrict to HTTP(S), also applies to redirects
    curl.setopt(pycurl.PROTOCOLS, pycurl.PROTO_HTTP | pycurl.PROTO_HTTPS)
    if PROXY_URL:
        curl.setopt(pycurl.PRE_PROXY, PROXY_URL)
    # the SSRF hook would vet the proxy address instead of the target
    if _ssrf_active(config) and not any(os.environ.get(var) for var in CURL_PROXY_VARS):
        curl.setopt(pycurl.OPENSOCKETFUNCTION, _ssrf_opensocket)

    try:
        # same percent-encoding as urllib3
        target = urllib3.util.parse_url(url).url
    except urllib3.exceptions.LocationParseError:
        # e.g. Unicode hosts without the idna module: libcurl gets the raw URL
        target = url
    try:
        curl.setopt(pycurl.URL, target.encode("utf-8"))
        try:
            curl.perform()
        except pycurl.error as err:
            # HEAD: a used-up redirect chain returns its last 3xx, like urllib3
            if method == "GET" or err.args[0] != pycurl.E_TOO_MANY_REDIRECTS:
                raise
        status, final = curl.getinfo(pycurl.RESPONSE_CODE), curl.getinfo(pycurl.EFFECTIVE_URL)
        # without a redirect, keep the caller's spelling of the host (case, IDN)
        base = get_base_url(url)
        # without a scheme, "host:port/path" can parse as scheme "host"
        if base.startswith(("http://", "https://")) and not curl.getinfo(pycurl.REDIRECT_COUNT):
            final = base + final[len(get_base_url(final)) :]
        resp = Response(bytes(bodybytes), status, final)
    except pycurl.error as err:
        # SSL-related error class, see https://curl.se/libcurl/c/libcurl-errors.html
        # additional error codes: 80, 90, 96, 98
        if not no_ssl and err.args[0] in CURL_SSL_ERRORS:
            raise _SSLRetryError(str(err)) from err
        LOGGER.log(_level(method, logging.ERROR), "pycurl error: %s %s", url, err)
        return None
    finally:
        curl.close()

    resp.store_headers(_parse_curl_headers(headerbytes.getvalue()))
    return resp
