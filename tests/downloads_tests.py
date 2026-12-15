# pylint:disable-msg=W1401
"""
Unit tests for download functions from the trafilatura library.
"""

import gzip
import logging
import os
import sys
import zlib

try:
    import brotli

    HAS_BROTLI = True
except ImportError:
    HAS_BROTLI = False

try:
    if sys.version_info >= (3, 14):
        from compression import zstd
    else:
        from backports import zstd

    HAS_ZSTD = True
except ImportError:
    HAS_ZSTD = False

from configparser import ConfigParser
from pathlib import Path
from time import sleep
from unittest.mock import MagicMock, patch

import pytest
from courlan import UrlStore

import trafilatura.downloads as dl
from trafilatura import utils
from trafilatura.cli import parse_args
from trafilatura.cli_utils import download_queue_processing, url_processing_pipeline
from trafilatura.core import Extractor, extract
from trafilatura.downloads import (
    DEFAULT_HEADERS,
    HAS_PYCURL,
    USER_AGENT,
    Response,
    _determine_headers,
    _initiate_pool,
    _is_suitable_response,
    _parse_curl_headers,
    _send_pycurl_request,
    _send_urllib_request,
    add_to_compressed_dict,
    fetch_url,
    is_live_page,
    load_download_buffer,
)
from trafilatura.settings import DEFAULT_CONFIG, args_to_extractor, use_config
from trafilatura.utils import MAX_MEMBERS, decode_file, handle_compressed_file, load_html

logging.basicConfig(stream=sys.stdout, level=logging.DEBUG)


def _is_live(send, url, config):
    response = dl._send_request(send, url, False, config, "HEAD")
    return response is not None and response.status < 400


def _urllib3_is_live_page(url, config=DEFAULT_CONFIG):
    return _is_live(_send_urllib_request, url, config)


def _pycurl_is_live_page(url, config=DEFAULT_CONFIG):
    return _is_live(_send_pycurl_request, url, config)


BACKENDS = [False, True] if HAS_PYCURL else [False]


# independent copy: must not mutate the session-wide DEFAULT_CONFIG
ZERO_CONFIG = use_config()
ZERO_CONFIG["DEFAULT"]["MIN_OUTPUT_SIZE"] = "0"
ZERO_CONFIG["DEFAULT"]["MIN_EXTRACTED_SIZE"] = "0"

RESOURCES_DIR = os.path.join(os.path.abspath(os.path.dirname(__file__)), "resources")
UA_CONFIG = use_config(filename=os.path.join(RESOURCES_DIR, "newsettings.cfg"))

DEFAULT_OPTS = Extractor(config=DEFAULT_CONFIG)


def _reset_downloads_global_objects():
    """
    Force global objects to be re-created
    """
    dl.PROXY_URL = None
    dl._POOLS.clear()


@pytest.fixture(autouse=True)
def _reset_downloads_globals():
    "Reset cached download globals (pools, proxy) before and after every test."
    _reset_downloads_global_objects()
    yield
    _reset_downloads_global_objects()


def test_urllib_request_releases_conn_on_oversize():
    "regression: the connection is released even when MAX_FILE_SIZE aborts the stream mid-download."
    resp = MagicMock()
    resp.stream.return_value = iter([b"x" * (2**17)] * 1000)  # exceeds MAX_FILE_SIZE → ValueError mid-stream
    pool = MagicMock(request=MagicMock(return_value=resp))
    with patch.object(dl, "_initiate_pool", return_value=pool):
        assert _send_urllib_request("https://example.org", False, DEFAULT_CONFIG) is None
    resp.release_conn.assert_called_once()


def test_urllib_request_recovers_after_oversize():
    "An unread oversized response must not poison the next pooled request."
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    release_tail = threading.Event()
    peers = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            peers.append(self.client_address[1])
            self.send_response(200)
            if self.path == "/oversize":
                self.send_header("Content-Length", str(2**17 + 1))
                self.end_headers()
                self.wfile.write(b"x" * (2**17))
                self.wfile.flush()
                # Keep the socket live with an unread tail until the following request finishes.
                release_tail.wait(3)
                self.close_connection = True
            else:
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01))
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    config = use_config()
    config.set("DEFAULT", "SSRF_PROTECTION", "off")
    config.set("DEFAULT", "MAX_FILE_SIZE", "1024")
    config.set("DEFAULT", "DOWNLOAD_TIMEOUT", "1")
    # Retrying the poisoned connection on a fresh one would hide the regression.
    config.set("DEFAULT", "MAX_REDIRECTS", "0")
    try:
        assert _send_urllib_request(f"{base}/oversize", False, config) is None
        response = _send_urllib_request(f"{base}/ok", False, config)
        assert response is not None
        assert response.data == b"ok"
        assert len(peers) == 2
        assert peers[0] != peers[1]
    finally:
        release_tail.set()
        for pool in dl._POOLS.values():
            pool.clear()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        assert not thread.is_alive()


@pytest.mark.parametrize(
    "geturl_result, expected",
    [
        # request URI passed down to the connection pool, no redirect involved
        ("/news/news", "https://example.org/news/news"),
        # raw Location header after a redirect, relative form is legal
        ("/section/", "https://example.org/section/"),
        ("https://example.com/elsewhere", "https://example.com/elsewhere"),
    ],
)
def test_urllib_request_resolves_relative_url(geturl_result, expected):
    "regression: a relative geturl() must not reach Response.url."
    resp = MagicMock(status=200)
    resp.stream.return_value = iter([b"<html><body><p>ABC</p></body></html>"])
    resp.geturl.return_value = geturl_result
    pool = MagicMock(request=MagicMock(return_value=resp))
    with patch.object(dl, "_initiate_pool", return_value=pool):
        result = _send_urllib_request("https://example.org/news/news", False, DEFAULT_CONFIG)
    assert result.url == expected


@pytest.mark.parametrize(
    "path, expected_path",
    [
        # issue #1068: a relative Location after a cross-host hop
        ("/cross", "/final"),
        ("/cross-relative", "/sub/final"),
        # the redirect target was retried, geturl() is then empty
        ("/retried", "/flaky"),
    ],
)
def test_urllib_request_resolves_redirect_against_last_hop(path, expected_path, monkeypatch):
    "regression: Response.url is the last redirect target resolved against the hop that sent it."
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    hits = []

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            redirects = {
                # the original request goes to the first server, the next hop to the other one
                "/cross": f"{other}/hop",
                "/hop": "/final",
                "/cross-relative": f"{other}/sub/hop",
                "/sub/hop": "final",
                "/retried": f"{other}/flaky",
            }
            if self.path in redirects:
                self.send_response(302)
                self.send_header("Location", redirects[self.path])
            elif self.path == "/flaky" and hits.count("/flaky") == 1:
                self.send_response(503)
                self.send_header("Retry-After", "0")
            else:
                self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args):
            pass

    servers = [ThreadingHTTPServer(("127.0.0.1", 0), _Handler) for _ in range(2)]
    for server in servers:
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    first, other = (f"http://127.0.0.1:{server.server_port}" for server in servers)
    config = use_config()
    config.set("DEFAULT", "SSRF_PROTECTION", "off")
    monkeypatch.setattr(dl, "sleep", lambda _: None)

    try:
        response = dl._send_request(_send_urllib_request, f"{first}{path}", False, config)
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
    assert response is not None
    assert response.status == 200
    assert response.url == f"{other}{expected_path}"


def test_response_object(caplog):
    "Test if the Response class is functioning as expected."
    my_html = b"<html><body><p>ABC</p></body></html>"
    resp = Response(my_html, 200, "https://example.org")
    assert bool(resp) is True
    resp.store_headers({"X-Header": "xyz"})
    assert "x-header" in resp.headers
    resp.decode_data(True)
    assert my_html.decode("utf-8") == resp.html == str(resp)
    my_dict = resp.as_dict()
    assert sorted(my_dict) == ["data", "headers", "html", "status", "url"]

    # response object: data, status, url
    response = Response("", 200, "https://httpbin.org/encoding/utf8")
    for size in (10000000, 1):
        response.data = b"ABC" * size
        assert _is_suitable_response(response.url, response, DEFAULT_OPTS) is False
    # the size check names the downloaded URL
    assert "for URL https://httpbin.org/encoding/utf8" in caplog.text
    # straight handling of response object
    with open(os.path.join(RESOURCES_DIR, "utf8.html"), "rb") as filehandle:
        response.data = filehandle.read()
    assert _is_suitable_response(response.url, response, DEFAULT_OPTS) is True
    assert load_html(response) is not None
    # the stray <http:> tag in the file used to discard the whole document
    assert "UTF-8 encoded sample plain-text file" in extract(response, url=response.url, config=ZERO_CONFIG)


@pytest.mark.filterwarnings("ignore::urllib3.exceptions.InsecureRequestWarning")
def test_is_live_page():
    """Test if pages are available on the network."""
    # is_live general tests
    assert _urllib3_is_live_page("https://httpbun.com/status/301") is True
    assert _urllib3_is_live_page("https://httpbun.com/status/404") is False
    assert is_live_page("https://httpbun.com/status/403") is False
    # is_live pycurl tests
    if HAS_PYCURL:
        assert _pycurl_is_live_page("https://httpbun.com/status/301") is True
        # connection failure exercises the pycurl HEAD error branch
        assert _pycurl_is_live_page("https://nonexistent.invalid.example/") is False


@pytest.mark.filterwarnings("ignore::urllib3.exceptions.InsecureRequestWarning")
# the empty-URL sanity check trips urllib3's scheme-less deprecation (v3 raises, downloads.py catches)
@pytest.mark.filterwarnings("ignore:URLs without a scheme:FutureWarning")
def test_fetch():
    """Test URL fetching."""
    # sanity check
    assert _send_urllib_request("", True, DEFAULT_CONFIG) is None

    # fetch_url
    assert fetch_url("#@1234") is None
    assert fetch_url("https://httpbun.com/status/404") is None

    # no SSL, no decoding
    url = "https://httpbun.com/status/200"
    for no_ssl in (True, False):
        response = _send_urllib_request(url, no_ssl, DEFAULT_CONFIG)
        assert b"200" in response.data
        assert b"OK" in response.data
        assert response.headers["x-powered-by"].startswith("httpbun")
    if HAS_PYCURL:
        response1 = _send_pycurl_request(url, True, DEFAULT_CONFIG)
        assert response1.headers["x-powered-by"].startswith("httpbun")
        assert _is_suitable_response(url, response1, DEFAULT_OPTS) is True
        assert _is_suitable_response(url, response, DEFAULT_OPTS) is True
        assert response1.data == response.data

    # test handling of redirects
    res = fetch_url("https://httpbun.com/redirect/2")
    assert len(res) > 100  # We followed redirects and downloaded something in the end
    new_config = use_config()  # get a new config instance to avoid mutating the default one
    # patch max directs: limit to 0. We won't fetch any page as a result
    new_config.set("DEFAULT", "MAX_REDIRECTS", "0")
    res = fetch_url("https://httpbun.com/redirect/1", config=new_config)
    assert res is None
    # also test max redir implementation on pycurl if available
    if HAS_PYCURL:
        assert _send_pycurl_request("https://httpbun.com/redirect/1", True, new_config) is None

    # test timeout
    new_config.set("DEFAULT", "DOWNLOAD_TIMEOUT", "1")
    args = ("https://httpbun.com/delay/2", True, new_config)
    assert _send_urllib_request(*args) is None
    if HAS_PYCURL:
        assert _send_pycurl_request(*args) is None

    # test MAX_FILE_SIZE
    size_config = use_config()
    size_config.set("DEFAULT", "MAX_FILE_SIZE", "1")
    args = ("https://httpbun.com/html", True, size_config)
    assert _send_urllib_request(*args) is None
    if HAS_PYCURL:
        assert _send_pycurl_request(*args) is None


def test_ssrf_protection():
    "SSRF filter blocks loopback, private, and link-local addresses."
    # unit: _normalize_ip
    import ipaddress
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from trafilatura.downloads import _normalize_ip, _vet_peer

    assert _normalize_ip("127.0.0.1") == ipaddress.ip_address("127.0.0.1")
    assert _normalize_ip("::ffff:10.0.0.1") == ipaddress.ip_address("10.0.0.1")
    assert _normalize_ip("::1") == ipaddress.ip_address("::1")
    assert _normalize_ip("64:ff9b::a00:1") == ipaddress.ip_address("10.0.0.1")
    assert _normalize_ip("64:ff9b::5db8:d822") == ipaddress.ip_address("93.184.216.34")

    # unit: _vet_peer
    with pytest.raises(OSError, match="SSRF protection"):
        _vet_peer("10.0.0.1")
    with pytest.raises(OSError, match="SSRF protection"):
        _vet_peer("64:ff9b::7f00:1")  # NAT64 form of 127.0.0.1
    _vet_peer("93.184.216.34")  # public: no exception

    # local server: the guard runs post-connect, so a live listener is needed
    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"<html><body><p>local</p></body></html>"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_HEAD(self):
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/"
    config = ConfigParser()
    config.read_dict(DEFAULT_CONFIG)
    config.set("DEFAULT", "SSRF_PROTECTION", "off")

    try:
        # blocked by default
        assert _send_urllib_request(url, False, DEFAULT_CONFIG) is None
        # opt-out honored in the same process: no pool reset, the setting is not latched
        response = _send_urllib_request(url, False, config)
        assert response is not None
        assert response.status == 200
        # flipped back on without a reset: blocked again
        assert _send_urllib_request(url, False, DEFAULT_CONFIG) is None

        if HAS_PYCURL:
            assert _send_pycurl_request(url, False, DEFAULT_CONFIG) is None
            response = _send_pycurl_request(url, False, config)
            assert response is not None
            assert response.status == 200
            assert _pycurl_is_live_page(url) is False
            assert _pycurl_is_live_page(url, config) is True
        assert _urllib3_is_live_page(url) is False
        assert _urllib3_is_live_page(url, config) is True
        assert is_live_page(url) is False
        assert is_live_page(url, config) is True
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("use_pycurl", BACKENDS)
def test_live_page_head(use_pycurl, monkeypatch, caplog):
    "HEAD: config headers, no MAX_FILE_SIZE, MAX_REDIRECTS (also 0), quiet logs, status retries, capped Retry-After, urllib3 backup."
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    hits = []

    class _Handler(BaseHTTPRequestHandler):
        def do_HEAD(self):
            hits.append((self.path, self.headers.get("User-Agent"), self.headers.get("Cookie")))
            if self.path.startswith("/chain/") and self.path != "/chain/0":
                self.send_response(301)
                self.send_header("Location", f"/chain/{int(self.path[7:]) - 1}")
            elif self.path == "/see":
                self.send_response(303)
                self.send_header("Location", "/big")
            elif (self.path == "/flaky" and [h[0] for h in hits].count("/flaky") == 1) or self.path == "/stall":
                self.send_response(503)
                self.send_header("Retry-After", "86400")
            else:
                self.send_response(200)
            self.send_header("Content-Length", "1000000000" if self.path == "/big" else "0")
            self.end_headers()

        def do_GET(self):
            # urllib3 follows a 303 with GET
            self.send_response(200)
            self.send_header("Content-Length", "2000")
            self.end_headers()
            self.wfile.write(b"x" * 2000)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    config = use_config()
    config.set("DEFAULT", "SSRF_PROTECTION", "off")
    config.set("DEFAULT", "MAX_FILE_SIZE", "1000")
    config.set("DEFAULT", "USER_AGENTS", "CustomUA")
    config.set("DEFAULT", "COOKIE", "a=b")
    naps = []
    monkeypatch.setattr(dl, "sleep", naps.append)
    probe = _pycurl_is_live_page if use_pycurl else _urllib3_is_live_page

    try:
        assert probe(f"{base}/page", config) is True
        assert hits[-1] == ("/page", "CustomUA", "a=b")
        assert probe(f"{base}/big", config) is True
        assert probe(f"{base}/see", config) is True
        assert probe(f"{base}/chain/2", config) is True
        # a used-up redirect chain counts as live, without further hops
        hits.clear()
        assert probe(f"{base}/chain/3", config) is True
        assert [h[0] for h in hits] == ["/chain/3", "/chain/2", "/chain/1"]
        assert probe(f"{base}/flaky", config) is True
        assert naps == [dl.MAX_BACKOFF]
        naps.clear()
        assert probe(f"{base}/stall", config) is False
        assert naps == [dl.MAX_BACKOFF, dl.MAX_BACKOFF]
        if use_pycurl:
            # urllib3 backs up pycurl on errors only, a final status from pycurl decides
            hits.clear()
            assert is_live_page(f"{base}/stall", config) is False
            assert len(hits) == dl.MAX_STATUS_RETRIES + 1
            hits.clear()
            assert is_live_page(f"{base}/chain/3", config) is True
            assert [h[0] for h in hits] == ["/chain/3", "/chain/2", "/chain/1"]
        config.set("DEFAULT", "MAX_REDIRECTS", "0")
        hits.clear()
        assert probe(f"{base}/chain/1", config) is True
        assert [h[0] for h in hits] == ["/chain/1"]
        caplog.set_level(logging.DEBUG, logger="trafilatura")
        assert probe("http://127.0.0.1:1/", config) is False
        assert "error" in caplog.text
        assert all(record.levelno == logging.DEBUG for record in caplog.records)
        assert probe(f"{base}/chain/0", config) is True
    finally:
        server.shutdown()
        server.server_close()


def test_urllib3_read_errors_retried_once(monkeypatch):
    "A read error is retried once without backoff: a dropped connection recovers, a read timeout gives up quickly."
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    hits = []
    body = b"<html><body>" + b"x" * 100 + b"</body></html>"

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append((self.command, self.path))
            if self.path == "/drop" and hits.count((self.command, self.path)) == 1:
                # close without a response, as a server does with a stale keep-alive connection
                self.close_connection = True
                return
            if self.path == "/slow":
                sleep(2)  # longer than DOWNLOAD_TIMEOUT
            try:
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command == "GET":
                    self.wfile.write(body)
            except OSError:
                pass  # the client has given up

        def do_HEAD(self):
            self.do_GET()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    config = use_config()
    config.set("DEFAULT", "SSRF_PROTECTION", "off")
    config.set("DEFAULT", "DOWNLOAD_TIMEOUT", "1")
    naps = []
    monkeypatch.setattr(dl.urllib3.util.retry.time, "sleep", naps.append)

    try:
        with patch.object(dl, "HAS_PYCURL", False):
            assert fetch_url(f"{base}/drop", config=config) == body.decode()
            assert fetch_url(f"{base}/slow", config=config) is None
        assert hits.count(("GET", "/drop")) == 2
        assert hits.count(("GET", "/slow")) == 2
        assert _urllib3_is_live_page(f"{base}/drop", config) is True
        assert _urllib3_is_live_page(f"{base}/slow", config) is False
        assert hits.count(("HEAD", "/drop")) == 2
        assert hits.count(("HEAD", "/slow")) == 2
        assert naps == []
    finally:
        server.shutdown()
        server.server_close()


def test_no_ssl_pool():
    "no_ssl skips cert verification in the urllib3 pool; the default verifies."
    insecure = _initiate_pool(DEFAULT_CONFIG, no_ssl=True)
    assert insecure.connection_pool_kw["cert_reqs"] == "CERT_NONE"
    assert insecure.connection_pool_kw["ca_certs"] is None
    secure = _initiate_pool(DEFAULT_CONFIG, no_ssl=False)
    assert secure.connection_pool_kw["cert_reqs"] == "CERT_REQUIRED"
    assert secure.connection_pool_kw["ca_certs"] is not None


def test_urllib_request_ssl_retry():
    "An SSLError triggers a retry with no_ssl=True, handled in fetch_response."
    import urllib3

    resp = MagicMock(status=200, headers={})
    resp.stream.return_value = [b"<html>ok</html>"]
    resp.geturl.return_value = "https://ssl.example/"
    # one pool, reused: first request raises SSLError, the retry succeeds
    pool = MagicMock(request=MagicMock(side_effect=[urllib3.exceptions.SSLError("bad cert"), resp]))
    with patch.object(dl, "_initiate_pool", return_value=pool), patch.object(dl, "HAS_PYCURL", False):
        assert dl.fetch_response("https://ssl.example/") is not None
    assert pool.request.call_count == 2

    # both attempts fail: None, exactly one retry
    pool = MagicMock(request=MagicMock(side_effect=urllib3.exceptions.SSLError("bad cert")))
    with patch.object(dl, "_initiate_pool", return_value=pool), patch.object(dl, "HAS_PYCURL", False):
        assert dl.fetch_response("https://ssl.example/") is None
    assert pool.request.call_count == 2

    # fallback disabled: no unverified retry
    config = use_config()
    config.set("DEFAULT", "INSECURE_SSL_FALLBACK", "off")
    pool = MagicMock(request=MagicMock(side_effect=[urllib3.exceptions.SSLError("bad cert"), resp]))
    with patch.object(dl, "_initiate_pool", return_value=pool), patch.object(dl, "HAS_PYCURL", False):
        assert dl.fetch_response("https://ssl.example/", config=config) is None
    assert pool.request.call_count == 1


@pytest.mark.parametrize(
    "payload, max_size, accepted",
    [
        (b"<html><body>" + b"x" * 1000 + b"</body></html>", "20000000", True),
        # compressed size under the cap, decompressed size over it
        (b"0" * 100_000, "10000", False),
    ],
    ids=["html", "over-cap"],
)
def test_urllib_request_chunked_gzip(payload, max_size, accepted):
    "A gzip answer sent with Transfer-Encoding: chunked is decoded, and the cap applies to decoded bytes."
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    body = gzip.compress(payload)

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for i in range(0, len(body), 100):
                chunk = body[i : i + 100]
                self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
            self.wfile.write(b"0\r\n\r\n")

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    config = use_config()
    config.set("DEFAULT", "SSRF_PROTECTION", "off")
    config.set("DEFAULT", "MAX_FILE_SIZE", max_size)
    try:
        with patch.object(dl, "HAS_PYCURL", False):
            response = dl.fetch_response(f"http://127.0.0.1:{server.server_port}/", config=config)
        if accepted:
            assert response.data == payload
        else:
            assert response is None
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("fallback, attempts", [("on", 2), ("off", 1)])
def test_urllib_request_cert_error_not_retried(fallback, attempts, monkeypatch):
    "A certificate error goes straight to the insecure fallback or None, without retries or backoff."
    import ssl

    import urllib3

    calls = []

    def _connect(self):
        calls.append(self.host)
        raise ssl.SSLCertVerificationError("certificate verify failed")

    naps = []
    monkeypatch.setattr(urllib3.connection.HTTPSConnection, "connect", _connect)
    monkeypatch.setattr(dl.urllib3.util.retry.time, "sleep", naps.append)
    config = use_config()
    config.set("DEFAULT", "INSECURE_SSL_FALLBACK", fallback)
    with patch.object(dl, "HAS_PYCURL", False):
        assert fetch_url("https://ssl.example/", config=config) is None
    assert len(calls) == attempts
    assert naps == []


@pytest.mark.parametrize("use_pycurl", BACKENDS)
def test_backends_agree(use_pycurl, monkeypatch):
    "GET percent-encodes URLs, honors Retry-After, returns the last 5xx, keeps the caller's URL if not redirected and fails on too many redirects."
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    seen = []
    # unparsable values fall back to the computed backoff
    bad_retry_after = {
        "/bad0": "9" * 5000,
        "/bad1": "Wed, 01 Jan 99999 00:00:00 GMT",
        "/bad2": "Wed, 01 Jan 1000000000000000000000 00:00:00 GMT",
    }

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            if self.path == "/busy" or (self.path == "/limited" and seen.count("/limited") == 1):
                self.send_response(503 if self.path == "/busy" else 429)
                self.send_header("Retry-After", "3")
            elif self.path in bad_retry_after and seen.count(self.path) == 1:
                self.send_response(503)
                self.send_header("Retry-After", bad_retry_after[self.path])
            elif self.path == "/moved":
                self.send_response(301)
                # another spelling of the host
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/page")
            elif self.path == "/loop":
                self.send_response(301)
                self.send_header("Location", "/loop")
            else:
                self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    config = use_config()
    config.set("DEFAULT", "SSRF_PROTECTION", "off")
    naps = []
    monkeypatch.setattr(dl, "sleep", naps.append)
    monkeypatch.setattr(dl, "HAS_PYCURL", use_pycurl)
    try:
        assert dl.fetch_response(f"{base}/sp ace/é", config=config).status == 200
        assert seen[-1] == "/sp%20ace/%C3%A9"
        assert dl.fetch_response(f"{base}/limited", config=config).status == 200
        assert naps == [3]
        naps.clear()
        assert dl.fetch_response(f"{base}/busy", config=config).status == 503
        assert naps == [3, 3]
        naps.clear()
        for path in bad_retry_after:
            assert dl.fetch_response(f"{base}{path}", config=config).status == 200
        assert naps == [15, 15, 15]
        url = f"http://LOCALHOST:{server.server_port}/page"
        assert dl.fetch_response(url, config=config).url == url
        url = f"http://LOCALHOST:{server.server_port}"
        assert dl.fetch_response(url, config=config).url == url + "/"
        url = f"http://LOCALHOST:{server.server_port}/moved"
        assert dl.fetch_response(url, config=config).url == f"{base}/page"
        # a used-up redirect chain fails a GET
        assert dl.fetch_response(f"{base}/loop", config=config) is None
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.skipif(not HAS_PYCURL, reason="libcurl resolves *.localhost itself")
@pytest.mark.parametrize(
    "url, expected",
    [
        ("http://bücher.localhost:{}?a=1", "http://bücher.localhost:{}/?a=1"),
        ("http://bücher.localhost:{}#x", "http://bücher.localhost:{}/#x"),
        ("http://bücher.localhost:{}?", "http://bücher.localhost:{}/?"),
        ("http://LOCALHOST:{}?a=1", "http://LOCALHOST:{}/?a=1"),
        ("http://LOCALHOST:{}/sp ace?q=é", "http://LOCALHOST:{}/sp%20ace?q=%C3%A9"),
        # without a scheme, get_base_url returns "x.localhost://" (127.0.0.1 only on Python 3.10)
        ("x.localhost:{}/a", "http://x.localhost:{}/a"),
    ],
)
def test_pycurl_keeps_host(url, expected, monkeypatch):
    "Without a redirect, pycurl keeps the caller's host and returns the encoded path."
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    config = use_config()
    config.set("DEFAULT", "SSRF_PROTECTION", "off")
    monkeypatch.setattr(dl, "HAS_PYCURL", True)
    try:
        response = dl.fetch_response(url.format(server.server_port), config=config)
    finally:
        server.shutdown()
        server.server_close()
    assert response.url == expected.format(server.server_port)


@pytest.mark.skipif(not HAS_PYCURL, reason="libcurl resolves *.localhost itself")
def test_pycurl_idn_crawl(monkeypatch):
    "A non-redirected IDN homepage keeps its Unicode host, so its links count as same site."
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from courlan import UrlStore

    from trafilatura import spider

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b'<html><body><a href="/p0">p</a><a href="/p1">p</a></body></html>'
            self.send_response(404 if self.path == "/robots.txt" else 200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    config = use_config()
    config.set("DEFAULT", "SSRF_PROTECTION", "off")
    config.set("DEFAULT", "SLEEP_TIME", "0")
    homepage = f"http://bücher.localhost:{server.server_port}/"
    monkeypatch.setattr(spider, "URL_STORE", UrlStore())
    try:
        _todo, known_links = spider.focused_crawler(homepage, max_seen_urls=3, config=config)
    finally:
        server.shutdown()
        server.server_close()
    assert sorted(known_links) == [homepage, homepage + "p0", homepage + "p1"]


@pytest.mark.parametrize(
    "fallback, expected",
    [("on", ["CERT_REQUIRED", "CERT_NONE"]), ("off", ["CERT_REQUIRED"])],
)
def test_is_live_page_ssl_fallback(fallback, expected, monkeypatch):
    "HEAD probes verify certificates first and honor INSECURE_SSL_FALLBACK."
    import ssl

    import urllib3

    attempts = []

    def _connect(self):
        attempts.append(["urllib3", "CERT_NONE" if self.cert_reqs in ("CERT_NONE", ssl.CERT_NONE) else "CERT_REQUIRED"])
        raise ssl.SSLCertVerificationError("certificate verify failed")

    def _setopt(opt, value):
        if opt == dl.pycurl.SSL_VERIFYPEER and value == 0:
            attempts[-1][1] = "CERT_NONE"

    def _curl():
        attempts.append(["pycurl", "CERT_REQUIRED"])
        curl = MagicMock()
        curl.setopt.side_effect = _setopt
        curl.perform.side_effect = dl.pycurl.error(60, "SSL certificate problem")
        return curl

    monkeypatch.setattr(urllib3.connection.HTTPSConnection, "connect", _connect)
    if HAS_PYCURL:
        monkeypatch.setattr(dl.pycurl, "Curl", _curl)
    config = use_config()
    config.set("DEFAULT", "INSECURE_SSL_FALLBACK", fallback)
    assert is_live_page("https://ssl.example/", config) is False
    backends = ["pycurl", "urllib3"] if HAS_PYCURL else ["urllib3"]
    assert attempts == [[backend, cert] for backend in backends for cert in expected]


def test_pool_follows_proxy_change(monkeypatch):
    "A later PROXY_URL change gets its own pool."
    monkeypatch.setattr(dl, "SOCKSProxyManager", lambda **kw: kw, raising=False)
    monkeypatch.setattr(dl, "PROXY_URL", "socks5://localhost:1080")
    assert _initiate_pool(DEFAULT_CONFIG)["proxy_url"] == "socks5://localhost:1080"
    monkeypatch.setattr(dl, "PROXY_URL", "socks5://localhost:2080")
    assert _initiate_pool(DEFAULT_CONFIG)["proxy_url"] == "socks5://localhost:2080"


def test_fetch_response_decode_cap():
    "The per-request MAX_FILE_SIZE reaches the decompression stage."
    body = gzip.compress(b"0" * 25_000_000)  # expands beyond the 20MB default cap

    def make_pool():
        resp = MagicMock(status=200, headers={})
        resp.stream.return_value = [body]
        resp.geturl.return_value = "https://example.org/"
        return MagicMock(request=MagicMock(return_value=resp))

    raised = ConfigParser()
    raised.read_dict(DEFAULT_CONFIG)
    raised.set("DEFAULT", "MAX_FILE_SIZE", "30000000")
    with patch.object(dl, "HAS_PYCURL", False), patch.object(dl, "_initiate_pool", return_value=make_pool()):
        assert dl.fetch_response("https://example.org/", decode=True, config=raised).html.startswith("000")
    with patch.object(dl, "HAS_PYCURL", False), patch.object(dl, "_initiate_pool", return_value=make_pool()):
        # default cap: decompression refused, raw bytes kept
        assert not dl.fetch_response("https://example.org/", decode=True).html.startswith("000")


def test_extract_decode_cap():
    "The user's MAX_FILE_SIZE reaches the decompression of bytes passed to extract."
    body = "<p>" + "Lorem ipsum dolor sit amet, consectetur adipiscing elit. " * 5 + "</p>"
    gz = gzip.compress(f"<html><body><article>{body}</article></body></html>".encode())
    assert "Lorem ipsum" in extract(gz)
    lowered = use_config()
    lowered.set("DEFAULT", "MAX_FILE_SIZE", "100")
    assert extract(gz, config=lowered) is None


def test_pycurl_ssl_retry(monkeypatch):
    "An SSL-class pycurl error triggers one retry with verification disabled."
    if not HAS_PYCURL:
        pytest.skip("pycurl not installed")
    import pycurl

    curl = MagicMock()  # one handle reused for both attempts
    state = {}

    def record_setopt(opt, value):
        if opt == pycurl.WRITEFUNCTION:
            state["write"] = value

    def perform():
        if "failed" not in state:
            state["failed"] = True
            raise pycurl.error(35, "SSL error")  # 35 ∈ CURL_SSL_ERRORS
        state["write"](b"<html>ok</html>")

    curl.setopt.side_effect = record_setopt
    curl.perform.side_effect = perform
    curl.getinfo.side_effect = [200, "https://ssl.example/", 0]  # consumed only by the retry's Response()
    monkeypatch.setattr(pycurl, "Curl", lambda: curl)

    resp = dl.fetch_response("https://ssl.example/")
    assert resp is not None
    assert resp.data == b"<html>ok</html>"
    assert curl.perform.call_count == 2

    # fallback disabled: no unverified retry
    config = use_config()
    config.set("DEFAULT", "INSECURE_SSL_FALLBACK", "off")
    state.clear()
    curl.perform.reset_mock()
    assert dl.fetch_response("https://ssl.example/", config=config) is None
    assert curl.perform.call_count == 1


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_ssl_fallback_keeps_method(method):
    "The unverified retry sends the same method."
    sent = []

    def send(url, no_ssl, _config, sent_method):
        sent.append((no_ssl, sent_method))
        if not no_ssl:
            raise dl._SSLRetryError("bad cert")
        return Response(b"", 200, url)

    assert dl._send_request(send, "https://ssl.example/", False, DEFAULT_CONFIG, method).status == 200
    assert sent == [(False, method), (True, method)]


@pytest.mark.parametrize("method, backoff", [("GET", [15, 30]), ("HEAD", [1, 2])])
def test_status_retry(method, backoff, monkeypatch):
    "Transient statuses are retried with backoff, the last status is kept once retries are exhausted."
    naps = []
    monkeypatch.setattr(dl, "sleep", naps.append)

    def run(*statuses):
        sent = []

        def send(url, _no_ssl, _config, sent_method):
            sent.append(sent_method)
            return Response(b"", statuses[len(sent) - 1], url)

        naps.clear()
        resp = dl._send_request(send, "https://example.org/", False, DEFAULT_CONFIG, method)
        return resp.status, sent

    assert run(503, 200) == (200, [method] * 2)
    assert naps == backoff[:1]
    assert run(503, 503, 503) == (503, [method] * 3)
    assert naps == backoff


@pytest.mark.skipif(not HAS_PYCURL, reason="pycurl not installed")
def test_pycurl_proxy_skips_ssrf_hook(monkeypatch):
    "With a proxy, the SSRF opensocket hook must not be installed."
    import pycurl

    opts = {}
    curl = MagicMock()
    curl.setopt.side_effect = opts.__setitem__
    curl.getinfo.side_effect = [200, "https://example.org/", 0]
    monkeypatch.setattr(pycurl, "Curl", lambda: curl)
    monkeypatch.setattr(dl, "PROXY_URL", "socks5://localhost:1080")

    assert _send_pycurl_request("https://example.org/", True, DEFAULT_CONFIG) is not None
    assert pycurl.OPENSOCKETFUNCTION not in opts
    assert opts[pycurl.PRE_PROXY] == "socks5://localhost:1080"


def test_proxy_plumbing(monkeypatch):
    "PROXY_URL is honored: SOCKS manager gets the exact URL; unset -> plain pool."
    seen = {}
    monkeypatch.setattr(dl, "SOCKSProxyManager", lambda **kw: seen.update(kw), raising=False)
    monkeypatch.setattr(dl, "PROXY_URL", "socks5://user:pass@localhost:1080")
    dl.create_pool()
    assert seen["proxy_url"] == "socks5://user:pass@localhost:1080"
    monkeypatch.setattr(dl, "PROXY_URL", None)
    assert isinstance(dl.create_pool(), dl.urllib3.PoolManager)
    # proxy disables SSRF filtering on both backends
    assert dl._ssrf_active(DEFAULT_CONFIG) is True
    monkeypatch.setattr(dl, "PROXY_URL", "socks5://localhost:1080")
    assert dl._ssrf_active(DEFAULT_CONFIG) is False


@pytest.mark.skipif(not HAS_PYCURL, reason="pycurl not installed")
def test_pycurl_network(monkeypatch):
    "HTTP(S) only, PROXY_URL applied, SSRF hook skipped when libcurl reads a proxy from the environment."
    pycurl = dl.pycurl
    for var in dl.CURL_PROXY_VARS:
        monkeypatch.delenv(var, raising=False)

    def options():
        curl = MagicMock()
        curl.perform.side_effect = pycurl.error(7, "no network")
        monkeypatch.setattr(pycurl, "Curl", lambda: curl)
        _send_pycurl_request("https://example.org/", True, DEFAULT_CONFIG)
        return {call.args[0]: call.args[1] for call in curl.setopt.call_args_list}

    rec = options()
    assert rec[pycurl.PROTOCOLS] == pycurl.PROTO_HTTP | pycurl.PROTO_HTTPS
    assert pycurl.PRE_PROXY not in rec
    assert rec[pycurl.OPENSOCKETFUNCTION] is dl._ssrf_opensocket
    monkeypatch.setenv("https_proxy", "http://10.0.0.5:3128")
    assert pycurl.OPENSOCKETFUNCTION not in options()
    monkeypatch.delenv("https_proxy")
    monkeypatch.setattr(dl, "PROXY_URL", "socks5://localhost:1080")
    rec = options()
    assert rec[pycurl.PRE_PROXY] == "socks5://localhost:1080"
    assert pycurl.OPENSOCKETFUNCTION not in rec


@pytest.mark.skipif(not HAS_PYCURL, reason="pycurl not installed")
@pytest.mark.parametrize("timeout, connect", [("30", 10), ("5", 5)])
def test_pycurl_head_options(timeout, connect, monkeypatch):
    "HEAD sends no body, ignores MAX_FILE_SIZE and caps the connect timeout, GET does neither."
    pycurl = dl.pycurl
    config = use_config()
    config.set("DEFAULT", "DOWNLOAD_TIMEOUT", timeout)

    def options(method):
        curl = MagicMock()
        curl.perform.side_effect = pycurl.error(7, "no network")
        monkeypatch.setattr(pycurl, "Curl", lambda: curl)
        _send_pycurl_request("https://example.org/", True, config, method)
        return {call.args[0]: call.args[1] for call in curl.setopt.call_args_list}

    head, get = options("HEAD"), options("GET")
    assert head[pycurl.NOBODY] is True
    assert head[pycurl.CONNECTTIMEOUT] == connect
    assert pycurl.MAXFILESIZE not in head
    assert pycurl.NOBODY not in get
    assert pycurl.CONNECTTIMEOUT not in get
    assert get[pycurl.MAXFILESIZE] == config.getint("DEFAULT", "MAX_FILE_SIZE")


@pytest.mark.skipif(not HAS_PYCURL, reason="pycurl not installed")
def test_pycurl_local_schemes():
    "Non-HTTP schemes never reach the file system."
    assert _send_pycurl_request(Path(__file__).as_uri(), False, DEFAULT_CONFIG) is None
    assert _pycurl_is_live_page(Path(__file__).as_uri()) is False


def test_config():
    """Test how configuration options are read and stored."""
    # default accept-encoding
    accepted = ["deflate", "gzip"]
    if HAS_BROTLI:
        accepted.append("br")
    if HAS_ZSTD:
        accepted.append("zstd")
    # subset: urllib3/stdlib may advertise extra encodings (e.g. zstd on 3.14)
    assert set(accepted) <= set(DEFAULT_HEADERS["accept-encoding"].split(","))
    # default user-agent
    default = _determine_headers(DEFAULT_CONFIG)
    assert default["User-Agent"] == USER_AGENT
    assert "Cookie" not in default
    # user-agents rotation
    custom = _determine_headers(UA_CONFIG)
    assert custom["User-Agent"] in ["Chrome", "Firefox"]
    assert custom["Cookie"] == "yummy_cookie=choco; tasty_cookie=strawberry"


def zstd_stream_compress(data: bytes) -> bytes:
    "Compress data into a zstd frame which does not declare its content size."
    compressor = zstd.ZstdCompressor()
    return compressor.compress(data) + compressor.flush()


def test_partial_config_headers():
    "Configs missing USER_AGENTS or COOKIE must not crash header selection."
    partial = ConfigParser()
    partial.read_dict({"DEFAULT": {"USER_AGENTS": "Firefox"}})
    assert _determine_headers(partial) == {**DEFAULT_HEADERS, "User-Agent": "Firefox"}
    # nothing set: fall back to default headers
    assert _determine_headers(ConfigParser()) == DEFAULT_HEADERS


@pytest.mark.parametrize("use_pycurl", BACKENDS)
@pytest.mark.parametrize(
    "lines, path, cookie, expected",
    [
        # only the cookies matching the domain and the path are sent
        (
            ["127.0.0.1\tFALSE\t/\tFALSE\t0\tsession\tabc", ".example.org\tTRUE\t/\tFALSE\t0\tother\tno"],
            "/page",
            "",
            "session=abc",
        ),
        (["127.0.0.1\tFALSE\t/private\tFALSE\t0\tsession\tabc"], "/page", "", ""),
        (["127.0.0.1\tFALSE\t/private\tFALSE\t0\tsession\tabc"], "/private/page", "", "session=abc"),
        # expired cookies and secure cookies over HTTP are left out
        (["127.0.0.1\tFALSE\t/\tFALSE\t1\tsession\tabc"], "/page", "", ""),
        (["127.0.0.1\tFALSE\t/\tTRUE\t0\tsession\tabc"], "/page", "", ""),
        # the cookie file takes precedence over COOKIE
        (["127.0.0.1\tFALSE\t/\tFALSE\t0\tsession\tabc"], "/page", "lang=en", "session=abc"),
        # a missing cookie file sends no cookie
        (None, "/page", "lang=en", ""),
    ],
)
def test_cookie_file(lines, path, cookie, expected, use_pycurl, monkeypatch, tmp_path):
    "Cookies from a Netscape cookie file are sent with matching requests."
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = ("received cookies: " + (self.headers.get("Cookie") or "")).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    cookiefile = tmp_path / "cookies.txt"
    if lines is not None:
        cookiefile.write_text("# Netscape HTTP Cookie File\n" + "\n".join(lines) + "\n", encoding="utf-8")
    config = use_config()
    config.set("DEFAULT", "SSRF_PROTECTION", "off")
    config.set("DEFAULT", "COOKIE", cookie)
    config.set("DEFAULT", "COOKIE_FILE", str(cookiefile))
    monkeypatch.setattr(dl, "HAS_PYCURL", use_pycurl)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        result = fetch_url(f"http://127.0.0.1:{server.server_port}{path}", config=config)
    finally:
        server.shutdown()
        server.server_close()
    assert result == f"received cookies: {expected}"


@pytest.mark.parametrize("use_pycurl", BACKENDS)
def test_cookie_file_malformed_url(use_pycurl, monkeypatch, tmp_path):
    "A malformed URL is handled as without a cookie file."
    cookiefile = tmp_path / "cookies.txt"
    cookiefile.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    config = use_config()
    config.set("DEFAULT", "COOKIE_FILE", str(cookiefile))
    monkeypatch.setattr(dl, "HAS_PYCURL", use_pycurl)
    assert fetch_url("http://[::1/page", config=config) is None


def test_parse_curl_headers():
    "Only the last response of a redirect chain should be kept."
    raw = (
        b"HTTP/1.1 301 Moved Permanently\r\n"
        b"Location: /final\r\n"
        b"\r\n"
        b"HTTP/2 200\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n"
        b"X-Colon: a:b:c\r\n"
        b"junk line without separator\r\n"
        b"\r\n"
    )
    assert _parse_curl_headers(raw) == {
        "Content-Type": "text/html; charset=utf-8",
        "X-Colon": "a:b:c",
    }
    assert _parse_curl_headers(b"") == {}


def test_decode():
    """Test how responses are being decoded."""
    html_string = "<html><head/><body><div>ABC</div></body></html>"
    assert decode_file(b" ") is not None

    compressed_strings = [
        gzip.compress(html_string.encode("utf-8")),
        zlib.compress(html_string.encode("utf-8")),
    ]
    if HAS_BROTLI:
        compressed_strings.append(brotli.compress(html_string.encode("utf-8")))
    if HAS_ZSTD:
        compressed_strings.append(zstd.compress(html_string.encode("utf-8")))
        # servers compressing on the fly emit frames without a declared content
        # size, and concatenated frames are equally valid
        compressed_strings.append(zstd_stream_compress(html_string.encode("utf-8")))

    for compressed_string in compressed_strings:
        assert handle_compressed_file(compressed_string) == html_string.encode("utf-8")
        assert decode_file(compressed_string) == html_string

    # errors
    bad_files = ["äöüß", b"\x1f\x8b\x08abc", b"\x28\xb5\x2f\xfdabc"]
    if HAS_ZSTD:
        # a truncated frame decompresses to a prefix, which must not be mistaken
        # for the whole document
        truncated = zstd_stream_compress(html_string.encode("utf-8") * 500)
        bad_files.append(truncated[: len(truncated) // 2])
        # reserved bit set in the frame header descriptor (the byte after the
        # magic): rejected by the decompressor itself rather than by the
        # end-of-frame check
        frame = bytearray(zstd.compress(html_string.encode("utf-8")))
        frame[4] |= 0x08
        bad_files.append(bytes(frame))
    for bad_file in bad_files:
        assert handle_compressed_file(bad_file) == bad_file

    # multi-member gzip streams are concatenated (pigz/bgzip output)
    multi = gzip.compress(b"<html>part1 ") + gzip.compress(b"part2</html>")
    assert handle_compressed_file(multi) == b"<html>part1 part2</html>"

    # decompression-bomb guard: content expanding beyond MAX_FILE_SIZE is left unchanged
    bomb = gzip.compress(b"0" * 25_000_000)
    assert handle_compressed_file(bomb) == bomb
    # a raised per-request cap is honored
    assert handle_compressed_file(bomb, max_size=30_000_000) == b"0" * 25_000_000

    # member flood is rejected
    member = gzip.compress(b"a")
    flood = member * (MAX_MEMBERS + 1)
    assert handle_compressed_file(flood) == flood
    assert handle_compressed_file(member * MAX_MEMBERS) == b"a" * MAX_MEMBERS
    padded = gzip.compress(b"<html>a ") + b"\0" * 8 + gzip.compress(b"b</html>") + b"\0" * 8
    assert handle_compressed_file(padded) == b"<html>a b</html>"

    if HAS_ZSTD:
        multi_frame = zstd.compress(b"<html>a ") + zstd.compress(b"b</html>")
        assert handle_compressed_file(multi_frame) == b"<html>a b</html>"
        truncated = zstd.compress(html_string.encode("utf-8"))[:-4]
        assert handle_compressed_file(truncated) == truncated
        zstd_bomb = zstd.compress(b"0" * 25_000_000)
        assert handle_compressed_file(zstd_bomb) == zstd_bomb
    if HAS_BROTLI:
        brotli_bomb = brotli.compress(b"0" * 25_000_000)
        assert handle_compressed_file(brotli_bomb) == brotli_bomb
        # brotli < 1.2 is left unused: its output cannot be capped
        brotli_html = brotli.compress(b"<html>a</html>")
        assert handle_compressed_file(brotli_html) == b"<html>a</html>"
        with patch.object(utils, "HAS_BROTLI", False):
            assert handle_compressed_file(brotli_html) == brotli_html


@pytest.mark.usefixtures("mock_network")
def test_queue():
    "Test creation, modification and download of URL queues."
    # test conversion and storage
    url_store = add_to_compressed_dict(["ftps://www.example.org/", "http://"])
    assert isinstance(url_store, UrlStore)

    # blacklist and URL filter
    url_store = add_to_compressed_dict(
        ["https://example.org/page", "https://example.org/skip"], blacklist={"example.org/skip"}, url_filter=["/page"]
    )
    assert url_store.dump_urls() == ["https://example.org/page"]
    # blacklist entries are compared without protocol and trailing slashes
    urls = ["https://example.org/a", "https://example.org/b", "http://example.org/c"]
    blacklist = {"https://example.org/a/", "example.org/c"}
    assert add_to_compressed_dict(urls, blacklist=blacklist).dump_urls() == ["https://example.org/b"]

    # response download buffer (empty input, no network)
    assert list(dl.buffered_response_downloads([], 1)) == []

    # download buffer
    inputurls = [f"https://test{i}.org/{j}" for i in range(1, 7) for j in range(1, 4)]
    url_store = add_to_compressed_dict(inputurls)
    bufferlist, _ = load_download_buffer(url_store, sleep_time=5)
    assert len(bufferlist) == 6
    sleep(0.25)
    bufferlist, _ = load_download_buffer(url_store, sleep_time=0.1)
    assert len(bufferlist) == 6

    # CLI args
    url_store = add_to_compressed_dict(["https://www.example.org/"])
    testargs = ["", "--list"]
    args = parse_args(testargs[1:])
    assert url_processing_pipeline(args, url_store) == 0

    # single/multiprocessing
    testargs = ["", "-v"]
    args = parse_args(testargs[1:])
    inputurls = [f"https://httpbun.com/status/{i}" for i in (301, 304, 200, 300, 400, 505)]
    url_store = add_to_compressed_dict(inputurls)
    args.archived = True
    args.config_file = os.path.join(RESOURCES_DIR, "newsettings.cfg")
    options = args_to_extractor(args)
    options.config["DEFAULT"]["SLEEP_TIME"] = "0.2"
    results = download_queue_processing(url_store, args, -1, options)
    assert len(results[0]) == 5
    assert results[1] == -1


@pytest.mark.parametrize("use_pycurl", BACKENDS)
def test_redirect_preserves_cookies(use_pycurl, monkeypatch, tmp_path):
    "Redirect chains preserve Set-Cookie headers across hops, parse Expires commas, isolate hosts, and block non-HTTP redirects."
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    hits = []
    other_hits = []

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            cookies = self.headers.get("Cookie")
            hits.append((self.path, cookies))
            if self.path == "/gate":
                if cookies and "tok=pass" in cookies:
                    body = b"<html><body><p>unlocked</p></body></html>"
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(302)
                    self.send_header("Set-Cookie", "tok=pass; Path=/")
                    self.send_header("Location", "/gate")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
            elif self.path == "/multi":
                self.send_response(302)
                self.send_header("Set-Cookie", "a=1; Expires=Tue, 30 Jan 2035 07:01:00 GMT; Path=/")
                self.send_header("Set-Cookie", "b=2; Path=/")
                self.send_header("Location", "/multi-end")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif self.path == "/cross-host":
                self.send_response(302)
                self.send_header("Set-Cookie", "secret=hostonly; Path=/")
                self.send_header("Location", f"{other_base}/check")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif self.path == "/add-cookie":
                self.send_response(302)
                self.send_header("Set-Cookie", "hop=extra; Path=/")
                self.send_header("Location", "/echo-cookie")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif self.path == "/bad-scheme":
                self.send_response(302)
                self.send_header("Location", "file:///etc/passwd")
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                body = (cookies or "").encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, *_args):
            pass

    class _OtherHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            cookies = self.headers.get("Cookie")
            other_hits.append((self.path, cookies))
            body = (cookies or "").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    other_server = ThreadingHTTPServer(("127.0.0.1", 0), _OtherHandler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    threading.Thread(target=other_server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    other_base = f"http://localhost:{other_server.server_port}"
    config = use_config()
    config.set("DEFAULT", "SSRF_PROTECTION", "off")
    monkeypatch.setattr(dl, "HAS_PYCURL", use_pycurl)

    def _cookie_dict(raw: bytes | str) -> dict[str, str]:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        return {k.strip(): v.strip() for k, v in (item.split("=", 1) for item in text.split(";") if "=" in item)}

    try:
        # issue #478: self-redirect gate that sets a cookie and redirects back to the same URL
        resp = dl.fetch_response(f"{base}/gate", config=config)
        assert resp is not None
        assert resp.status == 200
        assert b"unlocked" in resp.data
        assert hits == [("/gate", None), ("/gate", "tok=pass")]

        # multiple Set-Cookie headers with commas inside Expires dates
        resp = dl.fetch_response(f"{base}/multi", config=config)
        assert resp is not None
        assert resp.status == 200
        assert _cookie_dict(resp.data) == {"a": "1", "b": "2"}

        # host-only cookies must not leak across hosts on redirect
        resp = dl.fetch_response(f"{base}/cross-host", config=config)
        assert resp is not None
        assert resp.status == 200
        assert other_hits[-1] == ("/check", None)

        # non-HTTP(S) redirect target is blocked cleanly
        assert dl.fetch_response(f"{base}/bad-scheme", config=config) is None

        # COOKIE_FILE + redirect Set-Cookie combined without polluting cached file jar
        cookiefile = tmp_path / "cookies.txt"
        cookiefile.write_text("# Netscape HTTP Cookie File\n127.0.0.1\tFALSE\t/\tFALSE\t0\tsession\tabc\n", encoding="utf-8")
        file_config = use_config()
        file_config.set("DEFAULT", "SSRF_PROTECTION", "off")
        file_config.set("DEFAULT", "COOKIE_FILE", str(cookiefile))
        resp1 = dl.fetch_response(f"{base}/add-cookie", config=file_config)
        assert resp1 is not None
        assert resp1.status == 200
        assert _cookie_dict(resp1.data) == {"session": "abc", "hop": "extra"}
        resp2 = dl.fetch_response(f"{base}/echo-cookie", config=file_config)
        assert resp2 is not None
        assert resp2.status == 200
        assert _cookie_dict(resp2.data) == {"session": "abc"}
    finally:
        server.shutdown()
        server.server_close()
        other_server.shutdown()
        other_server.server_close()


def test_redirect_cookie_helpers_and_final_url():
    "Cover header fallback adapters, malformed URL error guards, and retry history _final_url."
    from email.message import Message
    from http.cookiejar import CookieJar
    from types import SimpleNamespace

    import urllib3

    jar = CookieJar()
    msg = Message()
    msg.add_header("Set-Cookie", "m=1; Path=/")
    dl._extract_response_cookies(jar, "https://example.com/a", msg)
    assert {c.name: c.value for c in jar} == {"m": "1"}

    dl._extract_response_cookies(jar, "https://example.com/a", {"set-cookie": "d=2; Path=/"})
    assert {c.name: c.value for c in jar} == {"m": "1", "d": "2"}

    # Malformed URLs trigger ValueError in Request(url), which both helpers ignore safely.
    dl._extract_response_cookies(jar, "not-a-url", {"set-cookie": "x=3; Path=/"})
    assert dl._apply_jar_cookies(jar, "not-a-url", {"X-Test": "1"}) == {"X-Test": "1"}

    history = (urllib3.util.retry.RequestHistory("GET", "https://hop.example/start", None, 302, "/target"),)
    resp = SimpleNamespace(retries=SimpleNamespace(history=history), geturl=lambda: "")
    assert dl._final_url(resp, "https://orig.example/") == "https://hop.example/target"
