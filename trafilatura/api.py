"""
Minimal web API, a WSGI app served on localhost by --api or by any WSGI server.
"""

import json
import logging
import math
import sys
import threading
import time
from collections.abc import Iterable
from contextlib import suppress
from socketserver import ThreadingMixIn
from typing import TYPE_CHECKING, Any
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from courlan import extract_domain, get_base_url
from lxml.etree import XPathError

from .core import extract
from .downloads import fetch_url
from .settings import SUPPORTED_FMT_CLI, use_config

if TYPE_CHECKING:
    from _typeshed.wsgi import StartResponse, WSGIApplication, WSGIEnvironment

LOGGER = logging.getLogger(__name__)

# extract() arguments a remote caller may set, and their JSON types
_ALLOWED_ARGS: dict[str, type | tuple[type, ...]] = {
    **dict.fromkeys(("output_format", "record_id", "target_language"), str),
    **dict.fromkeys(
        (
            "fast",
            "favor_precision",
            "favor_recall",
            "include_comments",
            "include_tables",
            "include_images",
            "include_formatting",
            "with_metadata",
            "only_with_metadata",
            "tei_validation",
        ),
        bool,
    ),
    "include_links": (bool, str),
    "prune_xpath": (str, list),
}


def _respond(start_response: "StartResponse", status: str, body: dict[str, Any], *headers: tuple[str, str]) -> list[bytes]:
    start_response(status, [("Content-Type", "application/json"), *headers])
    # lone surrogates from the request become JSON escapes
    return [json.dumps(body, ensure_ascii=False).encode("utf-8", errors="backslashreplace")]


def _parse_request(environ: "WSGIEnvironment", max_size: int) -> tuple[dict[str, Any], str]:
    "Return the request payload and an error message for the caller, empty if the request is valid."
    header = environ.get("CONTENT_LENGTH", "")
    # int() refuses more than 4300 digits
    length = int(header) if header.isdecimal() and len(header) <= 20 else 0
    if not 0 < length <= max_size:
        return {}, f"request body must be between 1 and {max_size} bytes"
    try:
        payload = json.loads(environ["wsgi.input"].read(length))
    except (ValueError, RecursionError):
        return {}, "invalid request body"
    if not isinstance(payload, dict):
        return {}, "request body must be a JSON object"
    url, html, args = payload.get("url"), payload.get("htmldata"), payload.setdefault("args", {})
    if html is None and url is None:
        return {}, "url or htmldata required"
    if not all(isinstance(value, str | None) for value in (url, html)):
        return {}, "url and htmldata must be strings"
    # lone surrogates cannot be encoded for the download
    if url is not None and (not get_base_url(url) or any("\ud800" <= c <= "\udfff" for c in url)):
        return {}, f"invalid URL: {url}"
    if not isinstance(args, dict):
        return {}, "args must be a JSON object"
    for key, value in args.items():
        # unknown keys match no type
        if not isinstance(value, _ALLOWED_ARGS.get(key, ())) or (
            isinstance(value, list) and not all(isinstance(v, str) for v in value)
        ):
            return {}, f"invalid argument: {key}"
    if isinstance(args.get("include_links"), str) and args["include_links"] != "reference":
        return {}, 'include_links must be true, false or "reference"'
    if args.get("output_format", "txt") not in SUPPORTED_FMT_CLI:
        return {}, f"output_format must be one of: {', '.join(sorted(SUPPORTED_FMT_CLI))}"
    return payload, ""


def create_app(config_file: str | None = None) -> "WSGIApplication":
    "Create the WSGI app, with settings read from an optional config file."
    config = use_config(config_file)
    max_size = config.getint("DEFAULT", "MAX_FILE_SIZE")
    sleep_time = config.getfloat("DEFAULT", "SLEEP_TIME")
    last_visits: dict[str, float] = {}
    lock = threading.Lock()

    def wait_time(host: str) -> float:
        "Register the visit and return 0 if the host was not contacted recently, else the remaining wait."
        now = time.monotonic()
        with lock:
            for key in [key for key, last in last_visits.items() if now - last >= sleep_time]:
                del last_visits[key]
            if host in last_visits:
                return sleep_time - (now - last_visits[host])
            last_visits[host] = now
            return 0

    def app(environ: "WSGIEnvironment", start_response: "StartResponse") -> Iterable[bytes]:
        path, method = environ.get("PATH_INFO", ""), environ.get("REQUEST_METHOD", "")
        if path == "/ping":
            return _respond(start_response, "200 OK", {"result": "ok"})
        if path != "/extract":
            return _respond(start_response, "404 Not Found", {"error": "unknown path"})
        if method != "POST":
            return _respond(start_response, "405 Method Not Allowed", {"error": "use POST"}, ("Allow", "POST"))
        # other content types let browsers post from any website without a preflight
        if environ.get("CONTENT_TYPE", "").partition(";")[0].strip().lower() != "application/json":
            return _respond(start_response, "415 Unsupported Media Type", {"error": "Content-Type must be application/json"})

        payload, error = _parse_request(environ, max_size)
        if error:
            return _respond(start_response, "400 Bad Request", {"error": error})
        html = payload.get("htmldata")

        # without HTML, the URL is set
        if html is None:
            wait = wait_time(extract_domain(payload["url"], fast=True) or "")
            if wait:
                retry = ("Retry-After", str(math.ceil(wait)))
                return _respond(start_response, "429 Too Many Requests", {"error": "host contacted too recently"}, retry)
            html = fetch_url(payload["url"], config=config)
            if html is None:
                return _respond(start_response, "502 Bad Gateway", {"error": "download failed"})

        try:
            result = extract(html, url=payload.get("url"), config=config, **payload["args"])
        except (XPathError, AttributeError, ValueError):
            # prune_xpath and record_id are the only caller inputs lxml can refuse
            if not payload["args"].keys() & {"prune_xpath", "record_id"}:
                raise
            return _respond(start_response, "400 Bad Request", {"error": "invalid prune_xpath or record_id"})
        return _respond(start_response, "200 OK", {"result": result})

    return app


def _local_only(app: "WSGIApplication") -> "WSGIApplication":
    "Reject requests made for another host name, against DNS rebinding."

    def wrapper(environ: "WSGIEnvironment", start_response: "StartResponse") -> Iterable[bytes]:
        if environ.get("HTTP_HOST", "").partition(":")[0].lower() not in {"127.0.0.1", "localhost"}:
            return _respond(start_response, "403 Forbidden", {"error": "host not allowed"})
        return app(environ, start_response)

    return wrapper


class _Server(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class _Handler(WSGIRequestHandler):
    # against slow or stalled clients
    timeout = 30

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 (name of the overridden argument)
        LOGGER.info("%s - %s", self.address_string(), format % args)


def _make_server(port: int, config_file: str | None = None) -> _Server:
    return make_server("127.0.0.1", port, _local_only(create_app(config_file)), _Server, _Handler)


def serve(port: int, config_file: str | None = None) -> None:
    "Serve the app on localhost until interrupted."
    with _make_server(port, config_file) as server, suppress(KeyboardInterrupt):
        print(f"Serving on http://127.0.0.1:{server.server_port}, press Ctrl+C to stop", file=sys.stderr)  # noqa: T201 (once bound)
        server.serve_forever()
