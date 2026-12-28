"""Native fetch operations. Imported only by the disposable fetch worker.

Crawl4AI's dispatcher owns scheduling; this adapter adds request identity and
cancellation, and gives each request a fresh browser context (cookies/storage).
The browser and crawler stay alive across batches. No dependency source edits.
"""
import asyncio
from collections import deque
import inspect
import re
import time
import urllib.parse
import uuid


def _normalise_fetch_proxy(value):
    """Return an explicit proxy URL or None; never inherit whitespace values."""
    if value is None:
        return None
    proxy = str(value).strip()
    return proxy or None


def _resolve_positive_int(value, default: int) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = int(value)
        return parsed if parsed > 0 else default
    except (TypeError, ValueError):
        return default


def _normalise_optional_str(value):
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _infer_platform_from_ua(user_agent: str) -> str:
    lowered = (user_agent or '').lower()
    if 'windows' in lowered:
        return 'Win32'
    if 'macintosh' in lowered or 'mac os x' in lowered:
        return 'MacIntel'
    return 'Linux x86_64'


def _generate_client_hints(user_agent: str) -> str:
    try:
        from crawl4ai.user_agent_generator import UAGen
        hint = (UAGen.generate_client_hints(user_agent) or '').strip()
        if hint and hint != '""':
            return hint
    except Exception:
        pass
    match = re.search(r'Chrome/(\d+)', user_agent or '')
    if match:
        major = match.group(1)
        return f'"Chromium";v="{major}", "Not_A Brand";v="8", "Google Chrome";v="{major}"'
    return ''


def _align_crawler_fingerprint(crawler, *, configured_ua, enable_stealth):
    """Align Crawl4AI UA, Client Hints, Accept-Language, and playwright-stealth with the running browser."""
    manager = getattr(getattr(crawler, 'crawler_strategy', None), 'browser_manager', None)
    browser_config = getattr(crawler, 'browser_config', None) or getattr(manager, 'config', None)

    resolved_ua = configured_ua
    if not resolved_ua:
        raw_version = getattr(getattr(manager, 'browser', None), 'version', None)
        if callable(raw_version):
            try:
                raw_version = raw_version()
            except Exception:
                raw_version = None
        if isinstance(raw_version, str):
            match = re.search(r'(\d+)\.', raw_version)
            if match:
                major = match.group(1)
                resolved_ua = (
                    f'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
                    f'(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36'
                )
    if not resolved_ua and browser_config is not None:
        resolved_ua = getattr(browser_config, 'user_agent', None)

    client_hints = _generate_client_hints(resolved_ua) if resolved_ua else ''

    configs = []
    for candidate in (getattr(crawler, 'browser_config', None), getattr(manager, 'config', None)):
        if candidate is not None and candidate not in configs:
            configs.append(candidate)
    for cfg_obj in configs:
        if resolved_ua:
            cfg_obj.user_agent = resolved_ua
            cfg_obj.browser_hint = client_hints or ''
        headers = getattr(cfg_obj, 'headers', None)
        if isinstance(headers, dict):
            if resolved_ua:
                if client_hints:
                    headers['sec-ch-ua'] = client_hints
                else:
                    headers.pop('sec-ch-ua', None)
            headers.setdefault('Accept-Language', 'en-US,en;q=0.9')

    if enable_stealth and manager is not None:
        adapter = getattr(manager, '_stealth_adapter', None)
        if adapter is not None and hasattr(adapter, '_stealth'):
            try:
                from playwright_stealth import Stealth
                platform = _infer_platform_from_ua(resolved_ua or '')
                stealth_kwargs = {
                    'navigator_platform_override': platform,
                    'navigator_languages_override': ('en-US', 'en'),
                    'webgl_vendor': False,
                }
                defer_ua_override = False
                if resolved_ua:
                    if client_hints:
                        stealth_kwargs['navigator_user_agent_override'] = resolved_ua
                        stealth_kwargs['sec_ch_ua_override'] = client_hints
                    else:
                        # playwright_stealth.__init__ parses Chrome/<major> whenever
                        # navigator_user_agent_override is set and sec_ch_ua_override is None.
                        stealth_kwargs['sec_ch_ua'] = False
                        defer_ua_override = True
                stealth = Stealth(**stealth_kwargs)
                if defer_ua_override:
                    stealth.navigator_user_agent_override = resolved_ua
                adapter._stealth = stealth
            except Exception:
                pass


async def _close_stream(stream):
    """Close an explicit Crawl4AI stream when the public object supports it."""
    closer = getattr(stream, 'aclose', None) or getattr(stream, 'close', None)
    if closer is None:
        return
    result = closer()
    if inspect.isawaitable(result):
        await result


class CrawlRuntime:
    def __init__(self):
        self.pending = deque()
        self.runner = None
        self.crawlers = {}
        self.browser_lock = asyncio.Lock()
        self.batches = set()

    async def fetch(self, payload):
        loop = asyncio.get_running_loop()
        entry = {'payload': payload, 'future': loop.create_future(),
                 'done': asyncio.Event(), 'task': None, 'cancelled': False, 'ready': False}
        self.pending.append(entry)
        if self.runner is None or self.runner.done():
            self.runner = asyncio.create_task(self._drain())
        try:
            return await asyncio.shield(entry['future'])
        except asyncio.CancelledError:
            entry['cancelled'] = True
            if entry['task'] is not None:
                entry['task'].cancel()
                # ACK cancellation only after the browser context is closed.
                await entry['done'].wait()
            elif entry in self.pending:
                self.pending.remove(entry)
                entry['done'].set()
            elif entry['ready']:
                # Waiting in memory dispatch owns no URL resources. The flag
                # prevents any future admission, so targeted ACK is safe now.
                entry['done'].set()
            else:
                # Selected batch may still be starting its browser. Do not ACK
                # while startup owns resources; a hang triggers supervisor kill.
                await entry['done'].wait()
            # Selected but not dispatched entries cannot start after this flag.
            if not entry['future'].done():
                entry['future'].cancel()
            raise

    async def _drain(self):
        while self.pending:
            cfg = self.pending[0]['payload']['cfg']
            await asyncio.sleep(float(cfg.get('crawl4ai_batch_wait_seconds', .01)))
            if not self.pending:
                continue
            first = self.pending.popleft()
            cfg = first['payload']['cfg']
            batch = [first]
            # Matching config only, unique URLs per official dispatch batch.
            # A later duplicate gets an independent context in another batch.
            seen = {first['payload']['url']}
            for entry in list(self.pending):
                p = entry['payload']
                if p['cfg'] == cfg and p['url'] not in seen:
                    batch.append(entry); seen.add(p['url']); self.pending.remove(entry)
            task = asyncio.create_task(self._run_batch(batch, cfg))
            self.batches.add(task)
            task.add_done_callback(self.batches.discard)

    async def _run_batch(self, batch, cfg):
        try:
            await self._batch(batch, cfg)
        except Exception as exc:
            for entry in batch:
                if not entry['future'].done(): entry['future'].set_exception(exc)
        finally:
            for entry in batch: entry['done'].set()

    async def _batch(self, batch, cfg):
        from crawl4ai import AsyncWebCrawler, BrowserConfig, CrawlerRunConfig, CacheMode, ProxyConfig
        from crawl4ai.async_dispatcher import MemoryAdaptiveDispatcher
        from backend.tools.web_tools import _build_crawl4ai_run_config_kwargs
        proxy = _normalise_fetch_proxy(cfg.get('fetch_proxy'))
        enable_stealth = bool(cfg.get('crawl4ai_enable_stealth', True))
        viewport_width = _resolve_positive_int(cfg.get('crawl4ai_viewport_width'), 1366)
        viewport_height = _resolve_positive_int(cfg.get('crawl4ai_viewport_height'), 768)
        configured_ua = _normalise_optional_str(cfg.get('crawl4ai_user_agent'))
        key = (
            str(cfg.get('crawl4ai_browser_type') or 'chromium'),
            bool(cfg.get('crawl4ai_headless', True)),
            proxy,
            enable_stealth,
            viewport_width,
            viewport_height,
            configured_ua,
        )
        async with self.browser_lock:
            crawler = self.crawlers.get(key)
            if crawler is None:
                proxy_config = ProxyConfig(server=proxy) if proxy else None
                browser_config_kwargs = {
                    'browser_type': key[0],
                    'headless': key[1],
                    'verbose': False,
                    'proxy_config': proxy_config,
                    'enable_stealth': enable_stealth,
                    'viewport_width': viewport_width,
                    'viewport_height': viewport_height,
                }
                if configured_ua:
                    browser_config_kwargs['user_agent'] = configured_ua
                crawler = AsyncWebCrawler(config=BrowserConfig(**browser_config_kwargs))
                try:
                    await crawler.start()
                except BaseException:
                    try: await crawler.close()
                    except BaseException:
                        import os
                        os._exit(70)
                    raise
                _align_crawler_fingerprint(
                    crawler,
                    configured_ua=configured_ua,
                    enable_stealth=enable_stealth,
                )
                self.crawlers[key] = crawler
        for entry in batch: entry['ready'] = True
        by_url = {e['payload']['url']: e for e in batch}

        async def fetch_entry(url):
            from collections.abc import Mapping
            from backend.tools.web_tools import (
                FetchSecurityError,
                _check_fetch_target_static_ssrf,
                _validate_fetch_target_network,
            )
            entry = by_url[url]
            if entry['cancelled']:
                entry['done'].set()
                return None
            # Own the dispatch task before the first await. A cancellation
            # during DNS must never be acknowledged as a queued request.
            entry['task'] = asyncio.current_task()
            allow_private = bool(cfg.get('allow_private_network_fetch', False))
            await asyncio.to_thread(
                _validate_fetch_target_network,
                url,
                allow_private_network=allow_private,
            )
            if entry['cancelled']:
                return None
            context = None
            page = None
            session_id = uuid.uuid4().hex
            manager = getattr(getattr(crawler, 'crawler_strategy', None), 'browser_manager', None)
            observed_targets: dict[tuple[str, str, object], dict] = {}
            route_security_error: list[Exception] = []
            response_security_error: list[Exception] = []
            close_tasks: list[asyncio.Task] = []

            def _target_key(target_url: str) -> tuple[str, str, object]:
                try:
                    parsed = urllib.parse.urlsplit(target_url)
                except ValueError:
                    return ('', target_url, None)
                scheme = (parsed.scheme or '').lower()
                host_clean = (parsed.hostname or '').strip().lower().rstrip('.')
                try:
                    port = parsed.port
                except ValueError:
                    port = None
                if port is None:
                    if scheme == 'https':
                        port = 443
                    elif scheme == 'http':
                        port = 80
                return (scheme, host_clean, port)

            def _record_observed_url(target_url: str, *, is_document: bool = False) -> None:
                if not target_url:
                    return
                target_key = _target_key(target_url)
                scheme = target_key[0]
                if scheme in {'data', 'blob'}:
                    return
                existing = observed_targets.get(target_key)
                if existing is None:
                    observed_targets[target_key] = {
                        'url': target_url,
                        'is_document': bool(is_document),
                    }
                elif is_document and not existing['is_document']:
                    existing['is_document'] = True
                    existing['url'] = target_url

            def _on_response(resp) -> None:
                resp_url = getattr(resp, 'url', '') or ''
                req = getattr(resp, 'request', None)
                is_doc = (
                    getattr(req, 'resource_type', '') == 'document'
                    or (bool(resp_url) and resp_url == url)
                )
                try:
                    status = int(getattr(resp, 'status', 0) or 0)
                except (TypeError, ValueError):
                    status = 0
                candidates: list[str] = []
                if resp_url:
                    _record_observed_url(resp_url, is_document=is_doc)
                    candidates.append(resp_url)
                if status in {301, 302, 303, 307, 308}:
                    headers = getattr(resp, 'headers', None)
                    location = None
                    if isinstance(headers, Mapping):
                        for hk, hv in headers.items():
                            if isinstance(hk, str) and hk.lower() == 'location' and hv:
                                location = str(hv).strip()
                                break
                    if location:
                        next_url = urllib.parse.urljoin(resp_url or url, location)
                        _record_observed_url(next_url, is_document=is_doc)
                        candidates.append(next_url)
                for candidate in candidates:
                    scheme = urllib.parse.urlsplit(candidate).scheme.lower()
                    if scheme in {'data', 'blob'}:
                        continue
                    try:
                        _check_fetch_target_static_ssrf(candidate, allow_private_network=False)
                    except FetchSecurityError as exc:
                        if not response_security_error:
                            response_security_error.append(exc)
                        if page is not None and hasattr(page, 'close'):
                            try:
                                close_tasks.append(asyncio.create_task(page.close()))
                            except RuntimeError:
                                pass
                        break

            async def close_resources():
                if close_tasks:
                    await asyncio.gather(*close_tasks, return_exceptions=True)
                if manager is not None:
                    manager.sessions.pop(session_id, None)
                if context is not None:
                    try:
                        await context.close()
                    except Exception:
                        # Only a failed close poisons the shared worker.
                        import os
                        os._exit(70)

            try:
                kwargs = _build_crawl4ai_run_config_kwargs(cfg, entry['payload']['timeout'], CacheMode.BYPASS)
                kwargs.update(session_id=session_id, verbose=False)
                config = CrawlerRunConfig(**kwargs)
                if manager is not None:
                    # Crawl4AI 0.9 pools equal-config contexts. Explicitly own an
                    # isolated context so concurrent users never share cookies.
                    context = await manager.create_browser_context(config)
                    await manager.setup_context(context, config)
                    if not allow_private and hasattr(context, 'route'):
                        async def _guard_route(route):
                            req = getattr(route, 'request', None)
                            req_url = getattr(req, 'url', '') or ''
                            scheme = urllib.parse.urlsplit(req_url).scheme.lower()
                            if scheme not in {'http', 'https', 'data', 'blob'}:
                                is_doc = (
                                    getattr(req, 'resource_type', '') == 'document'
                                    or scheme == 'file'
                                )
                                if is_doc and not route_security_error:
                                    route_security_error.append(
                                        FetchSecurityError(
                                            f"unsupported URL scheme in browser request: {scheme or '<empty>'}"
                                        )
                                    )
                                await route.abort('blockedbyclient')
                                return
                            if scheme in {'http', 'https'}:
                                try:
                                    await asyncio.to_thread(
                                        _validate_fetch_target_network,
                                        req_url,
                                        allow_private_network=False,
                                    )
                                except FetchSecurityError as exc:
                                    if (
                                        req_url == url
                                        or getattr(req, 'resource_type', '') == 'document'
                                    ) and not route_security_error:
                                        route_security_error.append(exc)
                                    await route.abort('blockedbyclient')
                                    return
                                except Exception:
                                    await route.abort('blockedbyclient')
                                    return
                            await route.continue_()
                        await context.route('**/*', _guard_route)
                    page = await context.new_page()
                    if enable_stealth:
                        apply_stealth = getattr(manager, '_apply_stealth_to_page', None)
                        if callable(apply_stealth):
                            await apply_stealth(page)
                    if not allow_private:
                        if hasattr(context, 'on'):
                            context.on('response', _on_response)
                        elif hasattr(page, 'on'):
                            page.on('response', _on_response)
                    manager.sessions[session_id] = (context, page, time.time())
                try:
                    result = await crawler.arun(url=url, config=config)
                except Exception:
                    if response_security_error:
                        raise response_security_error[0]
                    if route_security_error:
                        raise route_security_error[0]
                    raise
                if not allow_private:
                    if response_security_error:
                        raise response_security_error[0]
                    for observed in observed_targets.values():
                        try:
                            await asyncio.to_thread(
                                _validate_fetch_target_network,
                                observed['url'],
                                allow_private_network=False,
                            )
                        except FetchSecurityError as exc:
                            if (
                                not observed['is_document']
                                and 'unable to resolve public network target via DNS:' in str(exc)
                            ):
                                continue
                            raise
                if not getattr(result, 'success', True):
                    if route_security_error:
                        raise route_security_error[0]
                    raise RuntimeError(str(getattr(result, 'error_message', 'crawl4ai fetch failed')))
                value = _response(result, url, key[0])
                await asyncio.to_thread(
                    _validate_fetch_target_network,
                    value['final_url'],
                    allow_private_network=allow_private,
                )
                return result, value
            finally:
                # Stop may race a successful fetch already closing its page.
                # Keep cleanup alive and defer the ACK until it has finished.
                cleanup = asyncio.create_task(close_resources())
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    await cleanup
                    raise

        class RequestDispatcher(MemoryAdaptiveDispatcher):
            async def _fetch_request(self, url):
                # Also used by crawl_url below: routing is by original URL,
                # never result.url, which can be changed by a redirect.
                entry = by_url[url]
                try:
                    fetched = await fetch_entry(url)
                    if fetched is None: return None
                    result, value = fetched
                    if not entry['future'].done(): entry['future'].set_result(value)
                    return result
                except asyncio.CancelledError:
                    # Local cancellation must not stop sibling dispatcher jobs.
                    return None
                except Exception as exc:
                    if not entry['future'].done(): entry['future'].set_exception(exc)
                    return None
                finally:
                    entry['done'].set()

            async def crawl_url(self, url, config, task_id, retry_count=0):
                # Keep the official dispatcher's memory scheduling, replace only
                # the per-URL invocation to own cancellation/context cleanup.
                from crawl4ai.models import CrawlerTaskResult, CrawlResult
                started = time.time()
                result = await self._fetch_request(url)
                if result is None:
                    result = CrawlResult(url=url, html='', success=False, error_message='Fetch cancelled or failed')
                return CrawlerTaskResult(task_id=task_id, url=url, result=result,
                    memory_usage=0, peak_memory=0, start_time=started,
                    end_time=time.time(), error_message='', retry_count=retry_count)

        threshold = float(cfg.get('crawl4ai_memory_threshold_percent', 85))
        dispatcher = RequestDispatcher(
            memory_threshold_percent=threshold,
            recovery_threshold_percent=max(0, threshold-5),
            critical_threshold_percent=min(100, threshold+5),
            check_interval=float(cfg.get('crawl4ai_memory_check_interval_seconds', .1)),
            max_session_permit=int(cfg.get('fetch_crawl4ai_max_concurrency', 50)),
            memory_wait_timeout=max(e['payload']['timeout'] for e in batch),
        )
        config = CrawlerRunConfig(stream=True, verbose=False)
        # The official dispatcher starts its monitor asynchronously. Sample
        # before the first admission so the initial batch respects pressure too.
        from crawl4ai.utils import get_true_memory_usage_percent
        dispatcher.current_memory_percent = get_true_memory_usage_percent()
        dispatcher.memory_pressure_mode = dispatcher.current_memory_percent >= threshold
        completed = False
        try:
            stream = await crawler.arun_many(urls=list(by_url), config=config, dispatcher=dispatcher)
            try:
                async for _ in stream:
                    pass
            finally:
                await _close_stream(stream)
            completed = True
        finally:
            for entry in batch:
                if completed and not entry['future'].done() and not entry['cancelled']:
                    entry['future'].set_exception(RuntimeError('Crawl dispatcher returned no result'))
                entry['cancelled'] = True
            tasks = {e['task'] for e in batch if e['task'] is not None and e['task'] is not asyncio.current_task() and not e['task'].done()}
            for task in tasks: task.cancel()
            if tasks: await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self):
        if self.runner is not None and not self.runner.done():
            self.runner.cancel()
            await asyncio.gather(self.runner, return_exceptions=True)
        tasks = list(self.batches)
        for task in tasks: task.cancel()
        if tasks: await asyncio.gather(*tasks, return_exceptions=True)
        for crawler in self.crawlers.values(): await crawler.close()


def _extract_markdown_text(markdown) -> str:
    if markdown is None:
        return ''
    if isinstance(markdown, str):
        return markdown
    has_markdown_attr = False
    for attr in ('fit_markdown', 'raw_markdown', 'markdown'):
        if hasattr(markdown, attr):
            has_markdown_attr = True
            value = getattr(markdown, attr, None)
            if isinstance(value, str) and value.strip():
                return value
    if has_markdown_attr:
        return ''
    rendered = str(markdown)
    return rendered if rendered.strip() else ''


def _response(result, url, profile):
    markdown = getattr(result, 'markdown', None)
    body = _extract_markdown_text(markdown)
    if not body.strip():
        body = _extract_markdown_text(getattr(result, 'fit_markdown', None))
    if body.strip():
        content_type = 'text/markdown'
    else:
        html_body = getattr(result, 'cleaned_html', None) or getattr(result, 'html', None)
        if isinstance(html_body, str) and html_body.strip():
            body = html_body
            content_type = 'text/html'
        else:
            body = getattr(result, 'text', '') or ''
            content_type = 'text/plain'
    status = getattr(result, 'redirected_status_code', None)
    if status is None:
        status = getattr(result, 'status_code', None)
    final_url = getattr(result, 'redirected_url', None) or getattr(result, 'url', None) or url
    return {'status_code': int(status or 0),
            'final_url': str(final_url), 'body': str(body),
            'content_type': content_type, 'transport':'crawl4ai', 'profile':profile}


_runtime = None

async def handle(operation, payload):
    global _runtime
    if operation == 'crawl4ai':
        if _runtime is None: _runtime = CrawlRuntime()
        return await _runtime.fetch(payload)
    if operation == 'extract':
        from backend.tools.web_tools import _extract_response_text_local
        # Serial extraction in the worker avoids concurrent libxml2 calls.
        return _extract_response_text_local(**payload)
    if operation == 'curl_cffi':
        from curl_cffi.requests import AsyncSession
        try:
            from curl_cffi import CurlOpt
            resolve_opt = getattr(CurlOpt, 'RESOLVE', None)
        except Exception:
            resolve_opt = None
        from backend.tools.web_tools import (
            _DEFAULT_CURL_CFFI_MAX_RESPONSE_BYTES,
            _MAX_FETCH_REDIRECTS,
            _validate_and_pin_fetch_target,
        )
        allow_private = bool(payload.get('allow_private_network_fetch', False))
        proxy = _normalise_fetch_proxy(payload.get('proxy'))
        max_response_bytes = max(
            1, int(payload.get('max_response_bytes') or _DEFAULT_CURL_CFFI_MAX_RESPONSE_BYTES)
        )
        current_url = payload['url']
        deadline = time.monotonic() + float(payload['timeout'])
        _, resolve_entries = await asyncio.to_thread(
            _validate_and_pin_fetch_target,
            current_url,
            allow_private_network=allow_private,
            proxy=proxy,
        )
        async with AsyncSession() as session:
            for hop in range(_MAX_FETCH_REDIRECTS + 1):
                if resolve_opt is not None:
                    if resolve_entries and not proxy:
                        session.curl_options = {resolve_opt: list(resolve_entries)}
                    else:
                        session.curl_options = {}
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f'Request timed out for {current_url}')
                response = await session.get(
                    current_url,
                    headers=payload['headers'],
                    timeout=remaining,
                    allow_redirects=False,
                    stream=True,
                    impersonate=payload.get('impersonate') or 'chrome',
                    proxy=proxy,
                )
                try:
                    status_code = int(response.status_code)
                    location = response.headers.get('Location') or response.headers.get('location')
                    if status_code in {301, 302, 303, 307, 308} and location:
                        if hop >= _MAX_FETCH_REDIRECTS:
                            raise RuntimeError('too many redirects')
                        next_url = urllib.parse.urljoin(current_url, location.strip())
                        _, resolve_entries = await asyncio.to_thread(
                            _validate_and_pin_fetch_target,
                            next_url,
                            allow_private_network=allow_private,
                            proxy=proxy,
                        )
                        current_url = next_url
                        continue
                    content_length_raw = (
                        response.headers.get('Content-Length')
                        or response.headers.get('content-length')
                    )
                    if content_length_raw is not None:
                        try:
                            if int(content_length_raw) > max_response_bytes:
                                raise RuntimeError(
                                    f'response exceeded max size ({max_response_bytes} bytes)'
                                )
                        except ValueError:
                            pass
                    chunks = bytearray()
                    async for chunk in response.aiter_content():
                        if len(chunks) + len(chunk) > max_response_bytes:
                            raise RuntimeError(
                                f'response exceeded max size ({max_response_bytes} bytes)'
                            )
                        chunks.extend(chunk)
                    encoding = getattr(response, 'encoding', None) or 'utf-8'
                    try:
                        body = chunks.decode(encoding, errors='replace')
                    except LookupError:
                        body = chunks.decode('utf-8', errors='replace')
                    return {
                        'status_code': status_code,
                        'final_url': str(response.url or current_url),
                        'content_type': response.headers.get('Content-Type', ''),
                        'body': body,
                        'transport': 'curl_cffi',
                        'profile': 'desktop',
                    }
                finally:
                    await response.aclose()
        raise RuntimeError('too many redirects')
    raise ValueError(f'Unknown fetch operation: {operation}')

async def shutdown():
    if _runtime is not None: await _runtime.close()
