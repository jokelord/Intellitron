"""Tests for SearXNG-backed web search behavior."""

import httpx
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import backend.tools.web_tools as web_tools
import pytest


def _make_web_tools_config(**overrides):
    values = {
        "provider": "searxng",
        "searxng_base_url": "https://searx.example.com",
        "searxng_search_path": "/search",
        "searxng_timeout": 17,
        "searxng_format": "json",
        "searxng_language": "zh-CN",
        "searxng_safe_search": 1,
        "searxng_max_pages": 3,
        "searxng_categories": ["general", "science"],
        "searxng_engines": ["engine-a", "engine-b"],
        "searxng_api_token": "secret-token",
        "searxng_verify_tls": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _response(body, status=200):
    return httpx.Response(status, text=body)


class TestSearXNGWebSearch:
    def test_build_search_request_includes_pageno(self):
        request = web_tools._build_searxng_search_request(
            "llm deployment",
            {
                "searxng_base_url": "https://searx.example.com",
                "searxng_search_path": "/search",
                "searxng_format": "json",
                "searxng_language": "zh-CN",
                "searxng_safe_search": 0,
                "searxng_categories": [],
                "searxng_engines": [],
            },
            pageno=3,
        )

        assert "pageno=3" in request.full_url

    def test_web_search_does_not_swallow_config_validation_errors(self):
        with patch.object(
            web_tools,
            "get_config",
            side_effect=ValueError(
                "Unsupported web_tools.provider='google'; expected 'searxng'"
            ),
        ), patch.object(
            web_tools,
            "_search_with_searxng",
        ) as mock_search:
            with pytest.raises(ValueError) as exc:
                web_tools.web_search("llm deployment")

        assert str(exc.value) == "Unsupported web_tools.provider='google'; expected 'searxng'"
        mock_search.assert_not_called()

    def test_web_search_uses_searxng_json_and_skips_bad_results(self):
        response = _response(
            """
            {
              "results": [
                {"title": "Valid A", "url": "https://a.example.com", "content": "Alpha snippet"},
                {"title": "", "url": "https://skip-empty-title.example.com", "content": "bad"},
                {"title": "Missing URL", "content": "bad"},
                {"url": "https://skip-missing-title.example.com", "content": "bad"},
                {"title": "Bad Scheme", "url": "ftp://files.example.com", "content": "bad"},
                "not-a-dict",
                {"title": "Valid B", "url": "https://b.example.com", "content": "Beta snippet"}
              ]
            }
            """
        )
        get = AsyncMock()
        get.return_value = response

        with patch.object(
            web_tools,
            "get_config",
            return_value=SimpleNamespace(web_tools=_make_web_tools_config()),
        ), patch.object(httpx.AsyncClient, "get", get):
            result = web_tools.web_search("llm deployment", max_results=5)

        assert "## Search Results" in result
        assert "[Valid A](https://a.example.com)" in result
        assert "Alpha snippet" in result
        assert "[Valid B](https://b.example.com)" in result
        assert "Beta snippet" in result
        assert "skip-empty-title" not in result
        assert "files.example.com" not in result
        assert "Missing URL" not in result
        assert "not-a-dict" not in result
        request = get.call_args.args[0]
        assert request.startswith("https://searx.example.com/search?")
        assert "q=llm+deployment" in request
        assert "format=json" in request
        assert "language=zh-CN" in request
        assert "safesearch=1" in request
        assert "categories=general%2Cscience" in request
        assert "engines=engine-a%2Cengine-b" in request
        assert get.call_args.kwargs["headers"]["Authorization"] == "Bearer secret-token"
        assert 0 < get.call_args.kwargs["timeout"] <= 17

    def test_searxng_client_always_bypasses_backend_proxy(self):
        with patch.object(httpx, "AsyncClient") as client:
            client.return_value.__aenter__.return_value.get = AsyncMock(
                return_value=_response('{"results":[]}')
            )
            web_tools._search_with_searxng("query", 5, {}, 3)
        assert client.call_args.kwargs["trust_env"] is False
        assert client.call_args.kwargs["verify"] is True

    def test_web_search_aggregates_multiple_pages_until_max_results(self):
        page_1 = _response(
            '{"results": ['
            '{"title": "Result A", "url": "https://a.example.com", "content": "Alpha"},'
            '{"title": "Result B", "url": "https://b.example.com", "content": "Beta"}'
            ']}'
        )
        page_2 = _response(
            '{"results": ['
            '{"title": "Result B duplicate", "url": "https://b.example.com", "content": "Beta dupe"},'
            '{"title": "Result C", "url": "https://c.example.com", "content": "Gamma"}'
            ']}'
        )
        get = AsyncMock()
        get.side_effect = [page_1, page_2]

        with patch.object(
            web_tools,
            "get_config",
            return_value=SimpleNamespace(
                web_tools=_make_web_tools_config(searxng_max_pages=4)
            ),
        ), patch.object(httpx.AsyncClient, "get", get):
            result = web_tools.web_search("llm deployment", max_results=3)

        assert "[Result A](https://a.example.com)" in result
        assert "[Result B](https://b.example.com)" in result
        assert "[Result C](https://c.example.com)" in result
        assert "Result B duplicate" not in result
        assert get.call_count == 2
        first_request = get.call_args_list[0].args[0]
        second_request = get.call_args_list[1].args[0]
        assert "pageno=1" in first_request
        assert "pageno=2" in second_request

    def test_web_search_returns_partial_results_when_later_page_fails(self):
        page_1 = _response(
            '{"results": ['
            '{"title": "Result A", "url": "https://a.example.com", "content": "Alpha"}'
            ']}'
        )
        get = AsyncMock()
        get.side_effect = [
            page_1,
            _response("", status=503),
        ]

        with patch.object(
            web_tools,
            "get_config",
            return_value=SimpleNamespace(
                web_tools=_make_web_tools_config(searxng_max_pages=4)
            ),
        ), patch.object(httpx.AsyncClient, "get", get):
            result = web_tools.web_search("llm deployment", max_results=3)

        assert "[Result A](https://a.example.com)" in result
        assert get.call_count == 2

    def test_web_search_maps_unreachable_instance(self):
        get = AsyncMock()
        get.side_effect = httpx.ConnectError("connection refused")

        with patch.object(
            web_tools,
            "get_config",
            return_value=SimpleNamespace(web_tools=_make_web_tools_config()),
        ), patch.object(httpx.AsyncClient, "get", get):
            result = web_tools.web_search("llm deployment")

        assert result == "Search failed: SearXNG instance is unreachable."

    def test_web_search_maps_timeout(self):
        get = AsyncMock()
        get.side_effect = httpx.ReadTimeout("timed out")

        with patch.object(
            web_tools,
            "get_config",
            return_value=SimpleNamespace(web_tools=_make_web_tools_config()),
        ), patch.object(httpx.AsyncClient, "get", get):
            result = web_tools.web_search("llm deployment")

        assert result == "Search failed: SearXNG request timed out."

    def test_web_search_maps_invalid_json(self):
        get = AsyncMock()
        get.return_value = _response("not-json")

        with patch.object(
            web_tools,
            "get_config",
            return_value=SimpleNamespace(web_tools=_make_web_tools_config()),
        ), patch.object(httpx.AsyncClient, "get", get):
            result = web_tools.web_search("llm deployment")

        assert result == "Search failed: SearXNG returned invalid JSON."

    def test_web_search_maps_non_200_status(self):
        get = AsyncMock()
        get.return_value = _response("", status=503)
        with patch.object(
            web_tools,
            "get_config",
            return_value=SimpleNamespace(web_tools=_make_web_tools_config()),
        ), patch.object(httpx.AsyncClient, "get", get):
            result = web_tools.web_search("llm deployment")

        assert result == "Search failed: SearXNG returned HTTP 503."

    def test_web_search_maps_empty_usable_results(self):
        get = AsyncMock()
        get.return_value = _response(
            '{"results": [{"title": "", "url": "https://bad.example.com"}, {"url": "https://still-bad.example.com"}]}'
        )
        with patch.object(
            web_tools,
            "get_config",
            return_value=SimpleNamespace(web_tools=_make_web_tools_config()),
        ), patch.object(httpx.AsyncClient, "get", get):
            result = web_tools.web_search("llm deployment")

        assert result == "No search results found. SearXNG returned no usable results."

    def test_web_search_surfaces_unresponsive_engines_on_empty_results(self, caplog):
        get = AsyncMock()
        get.return_value = _response(
            '{"results": [], "unresponsive_engines": [["google", "CAPTCHA"], ["duckduckgo", "Too Many Requests"], ["google", "CAPTCHA"]]}'
        )
        with caplog.at_level("WARNING", logger=web_tools.__name__), patch.object(
            web_tools,
            "get_config",
            return_value=SimpleNamespace(web_tools=_make_web_tools_config()),
        ), patch.object(httpx.AsyncClient, "get", get):
            result = web_tools.web_search("llm deployment")

        assert result.startswith("No search results found. SearXNG returned no usable results.")
        assert "Unresponsive engines: google (CAPTCHA), duckduckgo (Too Many Requests)." in result
        assert "avoid repeated retries" in result
        assert any("google (CAPTCHA)" in record.message for record in caplog.records)

    def test_web_search_max_results_none_falls_back_to_twenty_five(self):
        captured = {}

        def fake_search(query, timeout, cfg, *, max_results, check_abort=None):
            captured["max_results"] = max_results
            return [{"title": "A", "url": "https://a.example.com", "description": "desc"}]

        with patch.object(
            web_tools,
            "get_config",
            return_value=SimpleNamespace(web_tools=_make_web_tools_config()),
        ), patch.object(web_tools, "_search_with_searxng", side_effect=fake_search):
            result = web_tools.web_search("llm deployment", max_results=None)

        assert captured["max_results"] == 25
        assert "[A](https://a.example.com)" in result

    def test_searxng_concurrency_cap_limits_parallel_searches(self):
        import asyncio
        import threading
        import time
        from concurrent.futures import ThreadPoolExecutor

        with web_tools._searxng_sem_condition:
            web_tools._searxng_active = 0

        tracker = {"active": 0, "max_active": 0, "lock": threading.Lock()}

        async def slow_page(query, timeout, cfg, client, pageno):
            with tracker["lock"]:
                tracker["active"] += 1
                tracker["max_active"] = max(tracker["max_active"], tracker["active"])
            try:
                await asyncio.sleep(0.06)
                return web_tools._SearXNGResults(
                    [{"title": f"{query}-{pageno}", "url": f"https://{query}.example/{pageno}", "description": ""}]
                )
            finally:
                with tracker["lock"]:
                    tracker["active"] -= 1

        cfg = {
            "searxng_max_pages": 1,
            "searxng_max_concurrency": 2,
            "searxng_page_delay_seconds": 0.0,
        }
        with patch.object(web_tools, "_fetch_searxng_page", side_effect=slow_page):
            with ThreadPoolExecutor(max_workers=6) as pool:
                results = list(
                    pool.map(
                        lambda idx: web_tools._search_with_searxng(f"q{idx}", 5, cfg, 5),
                        range(6),
                    )
                )

        assert len(results) == 6
        assert all(len(r) == 1 for r in results)
        assert tracker["max_active"] <= 2
        with web_tools._searxng_sem_condition:
            assert web_tools._searxng_active == 0

    def test_searxng_page_delay_spaces_consecutive_pages(self):
        import time

        timestamps = []

        async def record_page(query, timeout, cfg, client, pageno):
            timestamps.append((pageno, time.monotonic()))
            return [
                {"title": f"Item {pageno}", "url": f"https://example.com/{pageno}", "description": ""}
            ]

        cfg = {
            "searxng_max_pages": 2,
            "searxng_max_concurrency": 2,
            "searxng_page_delay_seconds": 0.15,
        }
        with patch.object(web_tools, "_fetch_searxng_page", side_effect=record_page):
            results = web_tools._search_with_searxng("pacing query", 5, cfg, 10)

        assert len(results) == 2
        assert len(timestamps) == 2
        assert timestamps[0][0] == 1 and timestamps[1][0] == 2
        assert timestamps[1][1] - timestamps[0][1] >= 0.12
