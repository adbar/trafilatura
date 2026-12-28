"""
Tests for the web API.
"""

import io
import json
import threading
import urllib.error
import urllib.request
from unittest.mock import patch
from wsgiref.util import setup_testing_defaults

import pytest

from trafilatura import api

HTML = (
    "<html><body><article><p>" + "A sentence long enough to be extracted as main text. " * 10 + "</p></article></body></html>"
)


def call(app, path="/extract", method="POST", body=b"", **extra):
    "Call the WSGI app and return the status, headers and decoded JSON body."
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    environ = {"PATH_INFO": path, "REQUEST_METHOD": method, "CONTENT_LENGTH": str(len(data)), "wsgi.input": io.BytesIO(data)}
    environ |= {"CONTENT_TYPE": "application/json", **extra}
    setup_testing_defaults(environ)
    response = {}

    def start_response(status, headers):
        response["status"], response["headers"] = status, dict(headers)

    result = b"".join(app(environ, start_response))
    return response["status"], response["headers"], json.loads(result)


def test_ping_and_routing():
    app = api.create_app()
    status, _, body = call(app, "/ping", "GET")
    assert (status, body) == ("200 OK", {"result": "ok"})
    assert call(app, "/other")[0] == "404 Not Found"
    status, headers, _ = call(app, method="GET")
    assert status == "405 Method Not Allowed"
    assert headers["Allow"] == "POST"


def test_extract_html():
    app = api.create_app()
    status, headers, body = call(app, body={"htmldata": HTML})
    assert status == "200 OK"
    assert headers["Content-Type"] == "application/json"
    assert body["result"].startswith("A sentence long enough")
    # JSON output stays a string inside the envelope
    _, _, body = call(
        app, body={"htmldata": HTML, "url": "https://example.org/a", "args": {"output_format": "json", "with_metadata": True}}
    )
    assert json.loads(body["result"])["source"] == "https://example.org/a"
    _, _, body = call(app, body={"htmldata": HTML, "args": {"output_format": "xml", "record_id": "a1"}})
    assert 'id="a1"' in body["result"]
    # nothing to extract
    assert call(app, body={"htmldata": "<p>x</p>"})[2] == {"result": None}
    # numbered reference links
    html = HTML.replace("</p>", 'See <a href="https://example.org/x">this link</a>.</p>')
    _, _, body = call(app, body={"htmldata": html, "args": {"include_links": "reference"}})
    assert body["result"].endswith("See [this link][1].\n\n[1]: https://example.org/x")


@pytest.mark.parametrize(
    "body,message",
    [
        (b"", "request body must be"),
        (b"{not json", "invalid request body"),
        (b"[" * 100000, "invalid request body"),
        ([1], "JSON object"),
        ({}, "url or htmldata required"),
        ({"htmldata": 1}, "must be strings"),
        ({"url": "not a url"}, "invalid URL"),
        ({"url": "http://example.org/\ud800"}, "invalid URL"),
        ({"htmldata": HTML, "args": []}, "args must be"),
        ({"htmldata": HTML, "args": {"settingsfile": "/etc/passwd"}}, "invalid argument: settingsfile"),
        ({"htmldata": HTML, "args": {"deduplicate": True}}, "invalid argument: deduplicate"),
        ({"htmldata": HTML, "args": {"\ud800": True}}, "invalid argument: \ud800"),
        ({"htmldata": HTML, "args": {"fast": "yes"}}, "invalid argument: fast"),
        ({"htmldata": HTML, "args": {"prune_xpath": ["//p", 1]}}, "invalid argument: prune_xpath"),
        ({"htmldata": HTML, "args": {"include_links": "inline"}}, "include_links must be"),
        ({"htmldata": HTML, "args": {"include_links": 1}}, "invalid argument: include_links"),
        ({"htmldata": HTML, "args": {"output_format": "pdf"}}, "output_format must be one of"),
        ({"htmldata": HTML, "args": {"output_format": "python"}}, "output_format must be one of"),
        ({"htmldata": HTML, "args": {"output_format": "xml", "record_id": "\x00"}}, "invalid prune_xpath or record_id"),
        ({"htmldata": HTML, "args": {"output_format": "xml", "record_id": "\ud800"}}, "invalid prune_xpath or record_id"),
        ({"htmldata": HTML, "args": {"prune_xpath": "//p["}}, "invalid prune_xpath or record_id"),
        ({"htmldata": HTML, "args": {"prune_xpath": "//p[foo()]"}}, "invalid prune_xpath or record_id"),
        ({"htmldata": HTML, "args": {"prune_xpath": "//p/text()"}}, "invalid prune_xpath or record_id"),
        ({"htmldata": HTML, "args": {"prune_xpath": ["//div", "string(//p)"]}}, "invalid prune_xpath or record_id"),
    ],
)
def test_bad_requests(body, message):
    status, _, response = call(api.create_app(), body=body)
    assert status == "400 Bad Request"
    assert message in response["error"]


@pytest.mark.parametrize("length", ["", "abc", "-5", "²", "9" * 5000])
def test_bad_content_length(length):
    _, _, response = call(api.create_app(), body=b"{}", CONTENT_LENGTH=length)
    assert response["error"].startswith("request body must be")


@pytest.mark.parametrize(
    "content_type,status",
    [
        ("application/json", "200 OK"),
        ("Application/JSON; charset=utf-8", "200 OK"),
        ("application/json ; charset=utf-8", "200 OK"),
        ("text/plain", "415 Unsupported Media Type"),
        ("", "415 Unsupported Media Type"),
    ],
)
def test_content_type(content_type, status):
    assert call(api.create_app(), body={"htmldata": HTML}, CONTENT_TYPE=content_type)[0] == status


@pytest.mark.parametrize(
    "host,status",
    [
        ("127.0.0.1:8080", "200 OK"),
        ("localhost:8080", "200 OK"),
        ("LOCALHOST", "200 OK"),
        ("evil.example:8080", "403 Forbidden"),
        ("127.0.0.1.evil.example", "403 Forbidden"),
        ("", "403 Forbidden"),
    ],
)
def test_local_only(host, status):
    assert call(api._local_only(api.create_app()), "/ping", "GET", HTTP_HOST=host)[0] == status


def test_unrelated_errors_propagate():
    with patch("trafilatura.api.extract", side_effect=AttributeError), pytest.raises(AttributeError):
        call(api.create_app(), body={"htmldata": HTML})


def test_request_size(tmp_path):
    config_file = tmp_path / "small.cfg"
    config_file.write_text("[DEFAULT]\nMAX_FILE_SIZE = 100\n")
    app = api.create_app(str(config_file))
    assert call(app, body={"htmldata": HTML})[0] == "400 Bad Request"
    assert call(app, body={"htmldata": "<p>x</p>"})[0] == "200 OK"
    # the limit is inclusive, JSON allows trailing whitespace
    body = b'{"htmldata": "<p>x</p>"}'
    assert call(app, body=body.ljust(100))[0] == "200 OK"
    assert call(app, body=body.ljust(101))[0] == "400 Bad Request"


def test_config(tmp_path):
    config_file = tmp_path / "api.cfg"
    config_file.write_text("[DEFAULT]\nSLEEP_TIME = 10\nMIN_OUTPUT_SIZE = 10000\nMIN_EXTRACTED_SIZE = 10000\n")
    app = api.create_app(str(config_file))
    assert call(app, body={"htmldata": HTML})[2] == {"result": None}
    with (
        patch("trafilatura.api.fetch_url", return_value=HTML) as fetch,
        patch("trafilatura.api.time.monotonic", side_effect=[100.0, 101.5]),
    ):
        assert call(app, body={"url": "https://example.org/a"})[2] == {"result": None}
        status, headers, _ = call(app, body={"url": "https://example.org/b"})
    assert (status, headers["Retry-After"]) == ("429 Too Many Requests", "9")
    assert fetch.call_args.kwargs["config"].getint("DEFAULT", "MIN_OUTPUT_SIZE") == 10000


def test_extract_url():
    app = api.create_app()
    with (
        patch("trafilatura.api.fetch_url", return_value=HTML) as fetch,
        patch("trafilatura.api.time.monotonic", side_effect=[100.0, 102.0, 102.5, 102.7, 102.8, 103.0, 105.5]),
    ):
        status, _, body = call(app, body={"url": "https://example.org/a"})
        assert status == "200 OK"
        assert body["result"].startswith("A sentence long enough")
        # same host too soon, another host is fine, then the wait is over
        status, headers, _ = call(app, body={"url": "https://example.org/b"})
        assert (status, headers["Retry-After"]) == ("429 Too Many Requests", "3")
        # case, scheme, port, a trailing dot and subdomains do not make another host
        assert call(app, body={"url": "http://EXAMPLE.org:443/b"})[0] == "429 Too Many Requests"
        assert call(app, body={"url": "https://example.org./b"})[0] == "429 Too Many Requests"
        assert call(app, body={"url": "https://www.example.org/b"})[0] == "429 Too Many Requests"
        assert call(app, body={"url": "https://example.com/"})[0] == "200 OK"
        assert call(app, body={"url": "https://example.org/c"})[0] == "200 OK"
        # HTML given with a URL: no download
        assert call(app, body={"url": "https://example.net/", "htmldata": HTML})[0] == "200 OK"
        assert fetch.call_count == 3
    with patch("trafilatura.api.fetch_url", return_value=None):
        assert call(app, body={"url": "https://example.edu/"})[0] == "502 Bad Gateway"


def test_server_roundtrip(caplog):
    server = api._make_server(0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url, data = f"http://127.0.0.1:{server.server_port}/extract", json.dumps({"htmldata": HTML}).encode()
    headers = {"Content-Type": "application/json"}
    # access log written after the response: let server_close() wait for it
    server.daemon_threads = False
    with caplog.at_level("INFO", logger="trafilatura.api"):
        try:
            request = urllib.request.Request(url, data, headers)
            with urllib.request.urlopen(request, timeout=10) as response:
                assert response.headers["Content-Type"] == "application/json"
                assert json.loads(response.read())["result"].startswith("A sentence long enough")
            # the served app checks the Host header
            request = urllib.request.Request(url, data, headers | {"Host": "evil.example"})
            with pytest.raises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(request, timeout=10)
            assert err.value.code == 403
            err.value.close()
        finally:
            server.shutdown()
            server.server_close()
    assert '127.0.0.1 - "POST /extract HTTP/1.1" 200' in caplog.text


def test_serve(capsys):
    with patch.object(api._Server, "serve_forever", side_effect=KeyboardInterrupt) as serve_forever:
        api.serve(0)
    serve_forever.assert_called_once()
    assert "Serving on http://127.0.0.1:" in capsys.readouterr().err
