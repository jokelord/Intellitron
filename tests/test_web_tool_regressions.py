"""Offline regressions for shared web-tool deadlines, result fidelity and cookies."""
from types import SimpleNamespace
import socket
import threading
import time
from unittest.mock import AsyncMock, Mock

import pytest

from backend.tools import search_and_fetch as composite, web_tools as web
from backend.tools.fetch_worker_runtime import _response


URL = "https://article.example/start"
ITEM = {"title": "Article", "url": URL, "description": "original snippet"}


@pytest.fixture
def public_dns(monkeypatch):
    addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
    resolver = Mock(return_value=addresses)
    monkeypatch.setattr(socket, "getaddrinfo", resolver)
    return resolver


@pytest.mark.parametrize("status", [404, 500, 200])
def test_final_navigation_controls_source_and_success(monkeypatch, public_dns, status):
    end = "https://article.example/end"
    response = _response(SimpleNamespace(
        url=URL, redirected_url=end, status_code=302, redirected_status_code=status,
        markdown="Long page " * 200,
    ), URL, "chromium")
    monkeypatch.setattr(web, "_get_fetch_config", lambda: {"fetch_transport": "crawl4ai"})
    monkeypatch.setattr(web, "_fetch_with_crawl4ai", lambda **kwargs: response)
    extract = Mock(return_value=response["body"])
    monkeypatch.setattr(web, "_extract_response_text", extract)
    result = web.web_fetch(URL)
    if status == 200:
        assert result.startswith("# Content from " + end)
    else:
        assert result.startswith("Failed to fetch webpage:")
        assert str(status) in result
        extract.assert_not_called()


def test_search_stops_before_second_page(monkeypatch):
    stop = threading.Event()
    def first(*args, **kwargs):
        stop.set()
        return [ITEM]
    page = AsyncMock(side_effect=first)
    monkeypatch.setattr(web, "_get_config", lambda: {"searxng_max_pages": 3})
    monkeypatch.setattr(web, "_fetch_searxng_page", page)
    assert "中止" in web.web_search("query", check_abort=stop.is_set)
    assert page.call_count == 1


def test_bad_results_are_skipped_in_both_paths(monkeypatch):
    page = AsyncMock(return_value=[ITEM, dict(ITEM, url="https://[invalid"),
                              dict(ITEM, url="https://invalid.example:bad/"),
                              dict(ITEM, url=URL + "/2")])
    monkeypatch.setattr(web, "_fetch_searxng_page", page)
    monkeypatch.setattr(composite, "_fetch_single", lambda *args: "ok")
    cfg = {"searxng_timeout": 2, "searxng_max_pages": 1}
    for module in (web, composite):
        monkeypatch.setattr(module, "_get_config", lambda: cfg)
    assert web.web_search("query").count(URL) == 2
    assert "成功抓取 2 个" in composite.search_and_fetch_impl("query")
    assert 0 < page.call_args.args[1] <= 2


def test_overall_timeout_keeps_snippet_and_waits_for_cleanup(monkeypatch):
    cleanup = threading.Event()
    def slow(*args):
        time.sleep(.15)
        cleanup.set()
        return "too late"
    monkeypatch.setattr(composite, "_get_search_timeout", lambda: .08)
    monkeypatch.setattr(composite, "_get_fetch_content_fallback", lambda: "searxng_snippet")
    monkeypatch.setattr(composite, "_do_search_internal", lambda *args, **kwargs: [ITEM])
    monkeypatch.setattr(composite, "_fetch_single", slow)
    result = composite.search_and_fetch_impl("query")
    assert cleanup.is_set()
    assert "摘要兜底 1 个" in result and "original snippet" in result
    assert "timed out" in result and "too late" not in result


@pytest.mark.parametrize("abort", [False, True])
def test_dns_wait_can_end_without_starting_curl(monkeypatch, public_dns, abort):
    gate = threading.Event()
    stop = threading.Event()
    def resolve(*args, **kwargs):
        if abort:
            stop.set()
        gate.wait(.6)
        return public_dns.return_value
    public_dns.side_effect = resolve
    transport = Mock()
    monkeypatch.setattr(web, "_fetch_with_curl_hedged", transport)
    monkeypatch.setattr(web, "_get_fetch_config", lambda: {"fetch_transport": "curl"})
    started = time.monotonic()
    try:
        with pytest.raises(web.AbortError if abort else TimeoutError):
            web._fetch_webpage_content(URL, .1 if not abort else 1, stop.is_set)
        assert time.monotonic() - started < .45
        transport.assert_not_called()
    finally:
        gate.set()


def test_metadata_failure_is_explicit():
    with pytest.raises(RuntimeError, match="metadata"):
        web._parse_curl_fetch_output(web._FETCH_META_MARKER + "{", URL)


@pytest.mark.parametrize("combined", [False, True])
def test_stop_cancels_in_flight_search_and_closes_client(monkeypatch, combined):
    import asyncio
    import httpx

    stop = threading.Event()
    closed = threading.Event()

    async def pending(*args, **kwargs):
        try:
            stop.set()
            await asyncio.sleep(3)
        finally:
            closed.set()

    monkeypatch.setattr(httpx.AsyncClient, "get", pending)
    search = composite.search_and_fetch_impl if combined else web.web_search
    start = time.monotonic()
    assert "中止" in search("query", check_abort=stop.is_set)
    assert time.monotonic() - start < 1
    assert closed.is_set()


def test_curl_hedge_pins_once_and_validates_redirect(monkeypatch, public_dns):
    import json
    from pathlib import Path

    calls = []

    def run(args, *a, **kw):
        calls.append(args[args.index("--resolve") + 1])
        redirect = len(calls) == 1
        status = 302 if redirect else 200
        header = "HTTP/1.1 302 Found\r\nLocation: https://next.example/\r\n" if redirect else "HTTP/1.1 200 OK\r\n"
        Path(args[args.index("--dump-header") + 1]).write_text(header + "\r\n")
        Path(args[args.index("--output") + 1]).write_text("article " * 200)
        meta = {"http_code": status, "url_effective": args[-1], "content_type": "text/plain"}
        return web._FETCH_META_MARKER + json.dumps(meta), "", 0

    monkeypatch.setattr(web, "_run_subprocess_with_abort", run)
    monkeypatch.setattr(web, "_get_fetch_config", lambda: {"fetch_transport": "curl", "fetch_curl_hedge_delay_seconds": 2})
    monkeypatch.setattr(web, "_extract_response_text", lambda body, *args, **kw: body)
    assert web.web_fetch(URL).startswith("# Content from https://next.example/")
    assert calls == ["article.example:443:93.184.216.34", "next.example:443:93.184.216.34"]
    assert public_dns.call_count == 2


def test_session_bound_tools_share_only_their_own_validated_cookie(monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from pathlib import Path
    from backend.agent.agent_runner import AgentRunner, AgentSession, _get_tools

    supplied = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            supplied.append(self.headers.get("Cookie"))
            self.send_response(200)
            self.send_header("Content-Type", 'text/plain; charset="utf-8"')
            self.send_header("Set-Cookie", "identity=first; Path=/")
            self.end_headers()
            self.wfile.write(b"article " * 200)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/"
    cfg = {"allow_private_network_fetch": True, "fetch_transport": "curl",
           "fetch_curl_hedge_delay_seconds": 3}
    monkeypatch.setattr(web, "_get_fetch_config", lambda: cfg)
    monkeypatch.setattr(web, "_extract_response_text", lambda body, *args, **kw: body)
    monkeypatch.setattr(composite, "_do_search_internal", lambda *a, **kw: [dict(ITEM, url=url)])
    tools = {tool.name: tool for tool in _get_tools(enable_wikipedia=False)}
    first, second = [
        AgentSession(session_id=sid, agent=SimpleNamespace(), mode="tool_calling")
        for sid in ("first", "second")
    ]

    def bind(session):
        for name in ("web_fetch", "search_and_fetch"):
            tools[name]._injected_agent_session = session
            tools[name]._injected_session_id = session.session_id
            assert "session_id" not in tools[name].inputs

    try:
        bind(first)
        assert "article" in tools["web_fetch"].forward(url=url)
        directory = Path(first.web_cookies.directory())
        assert list(directory.glob("*.cookies"))
        assert "成功抓取 1 个" in tools["search_and_fetch"].forward(query="q")
        bind(second)
        assert "article" in tools["web_fetch"].forward(url=url, session_id="first")
        assert "article" in web.web_fetch(url)
        assert supplied == [None, "identity=first", None, None]
        AgentRunner._release_session_resources(first, set())
        assert not directory.exists()
    finally:
        first.web_cookies.clear()
        second.web_cookies.clear()
        server.shutdown()
        server.server_close()
        thread.join()


def test_stop_closes_live_searxng_socket(monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    stop, disconnected = threading.Event(), threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.connection.settimeout(3)
            self.send_response(200)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            self.wfile.write(b'{"results":')
            stop.set()
            if self.connection.recv(1) == b"":
                disconnected.set()

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            monkeypatch.setattr(web, "_get_config", lambda: {
                "searxng_base_url": f"http://127.0.0.1:{server.server_port}",
                "searxng_timeout": 5,
            })
            started = time.monotonic()
            assert "中止" in web.web_search("query", check_abort=stop.is_set)
            assert disconnected.wait(1)
            assert time.monotonic() - started < 2
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("status", [404, 500])
def test_curl_cffi_errors_fall_back_before_extraction(monkeypatch, public_dns, status):
    monkeypatch.setattr(web, "_get_fetch_config", lambda: {
        "fetch_transport": "curl_cffi", "fetch_fallback_transport": "crawl4ai"
    })
    monkeypatch.setattr(web, "_fetch_with_curl_cffi_hedged", lambda **kwargs: {
        "status_code": status, "body": "long error " * 200,
    })
    good = "useful article " * 200
    monkeypatch.setattr(web, "_fetch_with_crawl4ai", lambda **kwargs: {
        "status_code": 200, "body": good,
    })
    extract = Mock(return_value=good)
    monkeypatch.setattr(web, "_extract_response_text", extract)
    assert good in web.web_fetch(URL)
    assert extract.call_count == 1 and extract.call_args.args[0] == good
