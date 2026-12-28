"""Installed Crawl4AI arun_many and dispatcher, with only browser/network faked."""
import asyncio
from types import SimpleNamespace
import pytest

@pytest.fixture
def browser_layer(monkeypatch):
    import socket
    import crawl4ai
    import crawl4ai.async_dispatcher as dispatch_module
    import crawl4ai.utils as utils
    from crawl4ai.models import CrawlResult, MarkdownGenerationResult
    official_many = crawl4ai.AsyncWebCrawler.arun_many
    real_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if isinstance(host, str) and host.rstrip('.').lower().endswith('.example'):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', int(port or 443)))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, 'getaddrinfo', fake_getaddrinfo)
    state = SimpleNamespace(crawlers=[], configs=[], batches=[], started=[], contexts=[], dispatchers=[],
                            memory=10, hold=False, held_urls=set(), active=0, peak=0,
                            startup_hold=False, startup_entered=False)
    monkeypatch.setattr(utils, 'get_true_memory_usage_percent', lambda: state.memory)
    monkeypatch.setattr(dispatch_module, 'get_true_memory_usage_percent', lambda: state.memory)
    class Context:
        def __init__(self):
            self.closed = False
            self.number = len(state.contexts)
            state.contexts.append(self)
        async def new_page(self): return SimpleNamespace(context=self)
        async def close(self):
            await asyncio.sleep(.02)
            self.closed = True
    class Manager:
        def __init__(self): self.sessions = {}
        async def create_browser_context(self, config): return Context()
        async def setup_context(self, context, config): pass
    class Crawler:
        def __init__(self, **kwargs):
            state.configs.append(kwargs['config'])
            self.browser_type = kwargs['config'].browser_type
            self.crawler_strategy = SimpleNamespace(browser_manager=Manager())
            self.closed = False
            state.crawlers.append(self)
        async def start(self):
            state.startup_entered = True
            while state.startup_hold: await asyncio.sleep(.005)
        async def close(self): self.closed = True
        async def arun_many(self, urls, config, dispatcher):
            state.batches.append(list(urls))
            state.dispatchers.append(dispatcher)
            return await official_many(self, urls, config=config, dispatcher=dispatcher)
        async def arun(self, url, config):
            context = self.crawler_strategy.browser_manager.sessions[config.session_id][0]
            state.started.append((url, context))
            state.active += 1
            state.peak = max(state.active, state.peak)
            try:
                while state.hold or url in state.held_urls: await asyncio.sleep(.005)
                await asyncio.sleep(.01)
                return CrawlResult(url='https://same-redirect.example/', html='<p>article</p>',
                    success=True, markdown=MarkdownGenerationResult(
                        raw_markdown=f'{url} context={context.number}', markdown_with_citations='',
                        references_markdown=''), status_code=200)
            finally: state.active -= 1
    monkeypatch.setattr(crawl4ai, 'AsyncWebCrawler', Crawler)
    return state

def payload(url, **cfg):
    return {'url': url, 'timeout': 2, 'cfg': {'crawl4ai_batch_wait_seconds': .005,
        'crawl4ai_memory_check_interval_seconds': .01, 'crawl4ai_memory_threshold_percent': 85,
        'fetch_crawl4ai_max_concurrency': 50, **cfg}}

async def until(predicate):
    async def wait():
        while not predicate(): await asyncio.sleep(.005)
    await asyncio.wait_for(wait(), 1)

def test_official_multi_url_dispatch_is_concurrent_and_reuses_crawler(browser_layer):
    from backend.tools.fetch_worker_runtime import CrawlRuntime
    state = browser_layer
    async def run():
        runtime = CrawlRuntime()
        try:
            values = await asyncio.gather(*(runtime.fetch(payload(f'https://site{i}.example')) for i in range(3)))
            assert all(value['final_url'] == 'https://same-redirect.example/' for value in values)
            assert all(f'https://site{i}.example' in values[i]['body'] for i in range(3))
            assert state.peak == 3
            assert len(state.batches[0]) == 3
            await runtime.fetch(payload('https://later.example'))
            assert len(state.crawlers) == 1
            assert all(context.closed for context in state.contexts)
        finally: await runtime.close()
    asyncio.run(run())

def test_browser_config_receives_proxy_and_identity_does_not_cross_proxies(browser_layer):
    from backend.tools.fetch_worker_runtime import CrawlRuntime
    state = browser_layer
    async def run():
        runtime = CrawlRuntime()
        try:
            await runtime.fetch(payload('https://proxy-one.example', fetch_proxy=' http://proxy.example:8080 '))
            await runtime.fetch(payload('https://proxy-two.example', fetch_proxy='http://other-proxy.example:8080'))
            assert len(state.configs) == 2
            assert state.configs[0].proxy_config.server == 'http://proxy.example:8080'
            assert state.configs[1].proxy_config.server == 'http://other-proxy.example:8080'
            assert all(config.enable_stealth is True for config in state.configs)
        finally:
            await runtime.close()
    asyncio.run(run())

def test_null_empty_and_whitespace_proxy_create_direct_browser_config(browser_layer):
    from backend.tools.fetch_worker_runtime import CrawlRuntime
    state = browser_layer
    async def run():
        runtime = CrawlRuntime()
        try:
            await runtime.fetch(payload('https://null-proxy.example', fetch_proxy=None))
            await runtime.fetch(payload('https://empty-proxy.example', fetch_proxy='   '))
            assert len(state.configs) == 1
            assert state.configs[0].proxy_config is None
        finally:
            await runtime.close()
    asyncio.run(run())

def test_supported_stream_close_is_awaited():
    from backend.tools.fetch_worker_runtime import _close_stream

    class Stream:
        def __init__(self): self.closed = False
        def __aiter__(self): return self
        async def __anext__(self): raise StopAsyncIteration
        async def aclose(self): self.closed = True

    stream = Stream()
    asyncio.run(_close_stream(stream))
    assert stream.closed is True

def test_supported_arbitrary_awaitable_stream_close_is_awaited():
    from backend.tools.fetch_worker_runtime import _close_stream

    class Awaitable:
        def __init__(self): self.done = False
        def __await__(self):
            async def finish(): self.done = True
            return finish().__await__()
    class Stream:
        def __init__(self): self.result = Awaitable()
        def close(self): return self.result

    stream = Stream()
    asyncio.run(_close_stream(stream))
    assert stream.result.done is True

def test_initial_memory_pressure_blocks_admission_then_recovers(browser_layer):
    from backend.tools.fetch_worker_runtime import CrawlRuntime
    state = browser_layer
    state.memory = 95
    async def run():
        runtime = CrawlRuntime()
        task = asyncio.create_task(runtime.fetch(payload('https://memory.example')))
        try:
            await until(lambda: state.dispatchers)
            await asyncio.sleep(.05)
            assert not state.started
            assert state.dispatchers[0].memory_pressure_mode
            state.memory = 50
            assert (await asyncio.wait_for(task, 1))['status_code'] == 200
            assert not state.dispatchers[0].memory_pressure_mode
        finally: await runtime.close()
    asyncio.run(run())

def test_target_cancel_waits_context_cleanup_and_preserves_sibling(browser_layer):
    from backend.tools.fetch_worker_runtime import CrawlRuntime
    state = browser_layer
    state.hold = True
    async def run():
        runtime = CrawlRuntime()
        target = asyncio.create_task(runtime.fetch(payload('https://target.example')))
        sibling = asyncio.create_task(runtime.fetch(payload('https://sibling.example')))
        try:
            await until(lambda: len(state.started) == 2)
            context = next(c for url, c in state.started if 'target' in url)
            target.cancel()
            with pytest.raises(asyncio.CancelledError): await target
            assert context.closed
            assert not sibling.done()
            assert not state.crawlers[0].closed
            state.hold = False
            assert 'sibling' in (await asyncio.wait_for(sibling, 1))['body']
        finally: await runtime.close()
    asyncio.run(run())

def test_duplicate_urls_use_distinct_contexts_and_redirect_keeps_identity(browser_layer):
    from backend.tools.fetch_worker_runtime import CrawlRuntime
    state = browser_layer
    async def run():
        runtime = CrawlRuntime()
        try:
            urls = ['https://duplicate.example', 'https://different.example', 'https://duplicate.example']
            values = await asyncio.gather(*(runtime.fetch(payload(url)) for url in urls))
            assert len(state.batches) == 2
            assert values[0]['body'] != values[2]['body']
            for url, value in zip(urls, values):
                assert url in value['body']
                assert value['final_url'] == 'https://same-redirect.example/'
            assert len(state.contexts) == 3
            assert all(context.closed for context in state.contexts)
        finally: await runtime.close()
    asyncio.run(run())

def test_official_dispatcher_enforces_page_limit(browser_layer):
    from backend.tools.fetch_worker_runtime import CrawlRuntime
    state = browser_layer
    async def run():
        runtime = CrawlRuntime()
        try:
            values = await asyncio.gather(*(runtime.fetch(payload(f'https://limit{i}.example',
                fetch_crawl4ai_max_concurrency=2)) for i in range(5)))
            assert len(values) == 5
            assert state.peak == 2
        finally: await runtime.close()
    asyncio.run(run())

def test_late_arrival_does_not_wait_for_earlier_slow_batch(browser_layer):
    from backend.tools.fetch_worker_runtime import CrawlRuntime
    state = browser_layer
    state.held_urls.add('https://slow.example')
    async def run():
        runtime = CrawlRuntime()
        slow = asyncio.create_task(runtime.fetch(payload('https://slow.example')))
        try:
            await until(lambda: state.started)
            fast = await asyncio.wait_for(runtime.fetch(payload('https://fast.example')), .5)
            assert 'fast' in fast['body']
            assert not slow.done()
            state.held_urls.clear()
            await asyncio.wait_for(slow, 1)
        finally: await runtime.close()
    asyncio.run(run())

def test_memory_waiting_target_cancels_without_killing_sibling(browser_layer):
    from backend.tools.fetch_worker_runtime import CrawlRuntime
    state = browser_layer
    state.memory = 95
    async def run():
        runtime = CrawlRuntime()
        target = asyncio.create_task(runtime.fetch(payload('https://cancel-queued.example')))
        sibling = asyncio.create_task(runtime.fetch(payload('https://keep-queued.example')))
        try:
            await until(lambda: state.dispatchers)
            assert not state.started
            target.cancel()
            done, _ = await asyncio.wait({target}, timeout=.15)
            assert target in done, 'memory-waiting URL owns no page and should cancel promptly'
            with pytest.raises(asyncio.CancelledError): await target
            assert not sibling.done()
            state.memory = 50
            assert 'keep-queued' in (await asyncio.wait_for(sibling, 1))['body']
        finally:
            state.memory = 50
            await runtime.close()
            await asyncio.gather(target, sibling, return_exceptions=True)
    asyncio.run(run())

def test_startup_cancellation_does_not_ack_before_startup_finishes(browser_layer):
    from backend.tools.fetch_worker_runtime import CrawlRuntime
    state = browser_layer
    state.startup_hold = True
    async def run():
        runtime = CrawlRuntime()
        target = asyncio.create_task(runtime.fetch(payload('https://startup.example')))
        try:
            await until(lambda: state.startup_entered)
            target.cancel()
            await asyncio.sleep(.05)
            assert not target.done(), 'startup can still own live browser resources'
            state.startup_hold = False
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(target, 1)
            assert not state.started
        finally:
            state.startup_hold = False
            await runtime.close()
            await asyncio.gather(target, return_exceptions=True)
    asyncio.run(run())

def test_cancelled_first_pending_url_does_not_lend_its_config_to_survivor(browser_layer):
    from backend.tools.fetch_worker_runtime import CrawlRuntime
    state = browser_layer
    async def run():
        runtime = CrawlRuntime()
        first = asyncio.create_task(runtime.fetch(payload('https://first.example',
            crawl4ai_batch_wait_seconds=.05, crawl4ai_browser_type='chromium')))
        survivor = asyncio.create_task(runtime.fetch(payload('https://survivor.example',
            crawl4ai_batch_wait_seconds=.05, crawl4ai_browser_type='firefox')))
        try:
            await asyncio.sleep(.02)
            first.cancel()
            with pytest.raises(asyncio.CancelledError): await first
            await asyncio.wait_for(survivor, 1)
            assert [crawler.browser_type for crawler in state.crawlers] == ['firefox']
        finally:
            await runtime.close()
            await asyncio.gather(first, survivor, return_exceptions=True)
    asyncio.run(run())

def test_hung_real_runtime_startup_is_killed_and_worker_recovers(tmp_path, monkeypatch):
    """Real supervisor + real runtime; replace only browser launch in the child."""
    import os
    from backend.tools.fetch_process_pool import FetchProcessPool
    helper = tmp_path / 'hung_crawler_fixture.py'
    marker = tmp_path / 'startup_entered'
    helper.write_text('''import asyncio
import os
import crawl4ai
from backend.tools import fetch_worker_runtime as runtime
class Crawler:
    def __init__(self, **kwargs): pass
    async def start(self):
        with open(os.environ['FETCH_STARTUP_MARKER'], 'w') as marker:
            marker.write('started')
        await asyncio.Event().wait()
    async def close(self): pass
crawl4ai.AsyncWebCrawler = Crawler
async def handle(operation, payload):
    if operation == 'pid': return os.getpid()
    return await runtime.handle(operation, payload)
async def shutdown(): await runtime.shutdown()
''')
    monkeypatch.setenv('PYTHONPATH', str(tmp_path) + os.pathsep + os.environ.get('PYTHONPATH', ''))
    monkeypatch.setenv('FETCH_STARTUP_MARKER', str(marker))
    pool = FetchProcessPool(worker_count=1, cancel_grace_seconds=.1,
                           handler_module='hung_crawler_fixture')
    try:
        old = pool.call('pid', {}, 10)
        with pytest.raises(TimeoutError):
            pool.call('crawl4ai', payload('https://hung-startup.example'), .3)
        assert marker.read_text() == 'started'
        with pytest.raises(ProcessLookupError): os.kill(old, 0)
        assert pool.call('pid', {}, 10) != old
    finally:
        pool.close()


def test_crawl4ai_guard_route_blocks_non_http_schemes_and_private_ips(monkeypatch):
    import socket
    import crawl4ai
    import crawl4ai.async_dispatcher as dispatch_module
    import crawl4ai.utils as utils
    from crawl4ai.models import CrawlResult, MarkdownGenerationResult
    from backend.tools.fetch_worker_runtime import CrawlRuntime

    real_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if isinstance(host, str) and host.rstrip('.').lower().endswith('.example'):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', int(port or 443)))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, 'getaddrinfo', fake_getaddrinfo)
    monkeypatch.setattr(utils, 'get_true_memory_usage_percent', lambda: 10)
    monkeypatch.setattr(dispatch_module, 'get_true_memory_usage_percent', lambda: 10)
    official_many = crawl4ai.AsyncWebCrawler.arun_many
    route_outcomes = []

    class FakeRoute:
        def __init__(self, req_url, resource_type='fetch'):
            self.request = SimpleNamespace(url=req_url, resource_type=resource_type)
            self.action = None

        async def abort(self, reason=None):
            self.action = ('abort', reason)

        async def continue_(self):
            self.action = ('continue', None)

    class Context:
        def __init__(self):
            self.route_handler = None
            self.listeners = {}

        async def route(self, pattern, handler):
            self.route_handler = handler

        def on(self, event, handler):
            self.listeners.setdefault(event, []).append(handler)

        async def new_page(self):
            return SimpleNamespace(context=self)

        async def close(self):
            pass

    class Manager:
        def __init__(self):
            self.sessions = {}

        async def create_browser_context(self, config):
            return Context()

        async def setup_context(self, context, config):
            pass

    class Crawler:
        def __init__(self, **kwargs):
            self.crawler_strategy = SimpleNamespace(browser_manager=Manager())

        async def start(self):
            pass

        async def close(self):
            pass

        async def arun_many(self, urls, config, dispatcher):
            return await official_many(self, urls, config=config, dispatcher=dispatcher)

        async def arun(self, url, config):
            ctx = self.crawler_strategy.browser_manager.sessions[config.session_id][0]
            for req_url in (
                'ws://127.0.0.1:8080/ws',
                'wss://public.example/ws',
                'file:///etc/passwd',
                'http://127.0.0.1/secret',
                'data:text/plain,hello',
                'blob:https://public.example/blob-id',
                'https://public.example/script.js',
            ):
                fake_route = FakeRoute(req_url)
                await ctx.route_handler(fake_route)
                route_outcomes.append((req_url, fake_route.action[0]))
            return CrawlResult(
                url='https://public.example/',
                html='<p>ok</p>',
                success=True,
                markdown=MarkdownGenerationResult(
                    raw_markdown='ok', markdown_with_citations='', references_markdown=''
                ),
                status_code=200,
            )

    monkeypatch.setattr(crawl4ai, 'AsyncWebCrawler', Crawler)

    async def run():
        runtime = CrawlRuntime()
        try:
            value = await runtime.fetch(payload('https://public.example/'))
            assert value['status_code'] == 200
        finally:
            await runtime.close()

    asyncio.run(run())
    assert dict(route_outcomes) == {
        'ws://127.0.0.1:8080/ws': 'abort',
        'wss://public.example/ws': 'abort',
        'file:///etc/passwd': 'abort',
        'http://127.0.0.1/secret': 'abort',
        'data:text/plain,hello': 'continue',
        'blob:https://public.example/blob-id': 'continue',
        'https://public.example/script.js': 'continue',
    }


@pytest.mark.parametrize(
    'redirect_location',
    [
        'http://127.0.0.1:8080/secret',
        'file:///etc/passwd',
        'http://rebind.example/secret',
    ],
)
def test_crawl4ai_blocks_subresource_302_redirect_to_private_or_disallowed_target(
    monkeypatch, redirect_location
):
    import socket
    import crawl4ai
    import crawl4ai.async_dispatcher as dispatch_module
    import crawl4ai.utils as utils
    from crawl4ai.models import CrawlResult, MarkdownGenerationResult
    from backend.tools.fetch_worker_runtime import CrawlRuntime
    from backend.tools.web_tools import FetchSecurityError

    real_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if isinstance(host, str):
            clean = host.rstrip('.').lower()
            if clean == 'rebind.example':
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', int(port or 80)))]
            if clean.endswith('.example'):
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', int(port or 443)))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, 'getaddrinfo', fake_getaddrinfo)
    monkeypatch.setattr(utils, 'get_true_memory_usage_percent', lambda: 10)
    monkeypatch.setattr(dispatch_module, 'get_true_memory_usage_percent', lambda: 10)
    official_many = crawl4ai.AsyncWebCrawler.arun_many

    class Context:
        def __init__(self):
            self.listeners = {}

        async def route(self, pattern, handler):
            pass

        def on(self, event, handler):
            self.listeners.setdefault(event, []).append(handler)

        async def new_page(self):
            async def close():
                pass
            return SimpleNamespace(context=self, close=close)

        async def close(self):
            pass

    class Manager:
        def __init__(self):
            self.sessions = {}

        async def create_browser_context(self, config):
            return Context()

        async def setup_context(self, context, config):
            pass

    class Crawler:
        def __init__(self, **kwargs):
            self.crawler_strategy = SimpleNamespace(browser_manager=Manager())

        async def start(self):
            pass

        async def close(self):
            pass

        async def arun_many(self, urls, config, dispatcher):
            return await official_many(self, urls, config=config, dispatcher=dispatcher)

        async def arun(self, url, config):
            ctx = self.crawler_strategy.browser_manager.sessions[config.session_id][0]
            # Simulate an iframe/fetch subresource returning 302 -> private target
            # while the top-level document URL remains public.
            sub_resp = SimpleNamespace(
                url='https://public.example/subresource-redirect',
                status=302,
                headers={'Location': redirect_location},
            )
            for listener in ctx.listeners.get('response', []):
                listener(sub_resp)
            return CrawlResult(
                url='https://public.example/',
                html='<p>leaked private iframe body</p>',
                success=True,
                markdown=MarkdownGenerationResult(
                    raw_markdown='leaked private iframe body',
                    markdown_with_citations='',
                    references_markdown='',
                ),
                status_code=200,
            )

    monkeypatch.setattr(crawl4ai, 'AsyncWebCrawler', Crawler)

    async def run():
        runtime = CrawlRuntime()
        try:
            with pytest.raises(FetchSecurityError):
                await runtime.fetch(payload('https://public.example/'))
        finally:
            await runtime.close()

    asyncio.run(run())


def test_cancel_during_dns_never_starts_browser_after_ack(browser_layer, monkeypatch):
    import threading
    from backend.tools import web_tools
    from backend.tools.fetch_worker_runtime import CrawlRuntime

    entered, release = threading.Event(), threading.Event()

    def resolve(url, **kwargs):
        entered.set()
        assert release.wait(3)
        return url

    monkeypatch.setattr(web_tools, '_validate_fetch_target_network', resolve)

    async def run():
        runtime = CrawlRuntime()
        task = asyncio.create_task(runtime.fetch(payload('https://dns.example')))
        try:
            await until(entered.is_set)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
            release.set()
            await until(lambda: not runtime.batches)
            assert not browser_layer.started
            assert not browser_layer.contexts
        finally:
            release.set()
            await runtime.close()
    asyncio.run(run())


def test_stop_during_context_close_waits_without_retiring_worker(browser_layer, monkeypatch):
    import os
    from backend.tools.fetch_worker_runtime import CrawlRuntime

    exits = []
    monkeypatch.setattr(os, '_exit', exits.append)
    browser_layer.hold = True

    async def run():
        runtime = CrawlRuntime()
        target = asyncio.create_task(runtime.fetch(payload('https://closing.example')))
        release, entered = asyncio.Event(), asyncio.Event()
        try:
            await until(lambda: browser_layer.started)
            context = browser_layer.contexts[0]
            original_close = context.close

            async def close():
                entered.set()
                await release.wait()
                await original_close()

            context.close = close
            browser_layer.hold = False
            await asyncio.wait_for(entered.wait(), 1)
            target.cancel()
            await asyncio.sleep(.03)
            assert not exits
            assert not target.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(target, 1)
            assert context.closed
            assert not exits
        finally:
            release.set()
            await runtime.close()
            await asyncio.gather(target, return_exceptions=True)
    asyncio.run(run())


def test_crawl4ai_applies_stealth_and_aligns_ua_viewport_with_browser_version(monkeypatch):
    import socket
    import crawl4ai
    import crawl4ai.async_dispatcher as dispatch_module
    import crawl4ai.utils as utils
    from crawl4ai.models import CrawlResult, MarkdownGenerationResult
    from backend.tools.fetch_worker_runtime import CrawlRuntime

    real_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if isinstance(host, str) and host.rstrip('.').lower().endswith('.example'):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', int(port or 443)))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, 'getaddrinfo', fake_getaddrinfo)
    monkeypatch.setattr(utils, 'get_true_memory_usage_percent', lambda: 10)
    monkeypatch.setattr(dispatch_module, 'get_true_memory_usage_percent', lambda: 10)
    official_many = crawl4ai.AsyncWebCrawler.arun_many

    stealth_calls = []
    created_configs = []
    created_adapters = []

    class Context:
        async def new_page(self):
            return SimpleNamespace(context=self)

        async def close(self):
            pass

    class FakeStealthAdapter:
        def __init__(self):
            self._stealth = object()

    class Manager:
        def __init__(self, browser_config):
            self.sessions = {}
            self.config = browser_config
            self.browser = SimpleNamespace(version='153.0.8010.12')
            self._stealth_adapter = FakeStealthAdapter()
            created_adapters.append(self._stealth_adapter)

        async def create_browser_context(self, config):
            return Context()

        async def setup_context(self, context, config):
            pass

        async def _apply_stealth_to_page(self, page):
            stealth_calls.append(page)

    class Crawler:
        def __init__(self, **kwargs):
            self.browser_config = kwargs['config']
            created_configs.append(self.browser_config)
            self.crawler_strategy = SimpleNamespace(browser_manager=Manager(self.browser_config))

        async def start(self):
            pass

        async def close(self):
            pass

        async def arun_many(self, urls, config, dispatcher):
            return await official_many(self, urls, config=config, dispatcher=dispatcher)

        async def arun(self, url, config):
            return CrawlResult(
                url=url,
                html='<p>ok</p>',
                success=True,
                markdown=MarkdownGenerationResult(
                    raw_markdown='ok', markdown_with_citations='', references_markdown=''
                ),
                status_code=200,
            )

    monkeypatch.setattr(crawl4ai, 'AsyncWebCrawler', Crawler)

    async def run():
        runtime = CrawlRuntime()
        try:
            await runtime.fetch(payload('https://a.example/', crawl4ai_viewport_width=1440, crawl4ai_viewport_height=900))
            await runtime.fetch(payload('https://b.example/', crawl4ai_viewport_width=1440, crawl4ai_viewport_height=900))
            await runtime.fetch(payload('https://c.example/', crawl4ai_enable_stealth=False))
        finally:
            await runtime.close()

    asyncio.run(run())

    # Stealth called for both pages with enable_stealth=True, skipped when enable_stealth=False
    assert len(stealth_calls) == 2
    cfg0 = created_configs[0]
    assert cfg0.viewport_width == 1440
    assert cfg0.viewport_height == 900
    assert 'Chrome/153.0.0.0' in cfg0.user_agent
    assert '"153"' in cfg0.browser_hint
    assert '"153"' in cfg0.headers['sec-ch-ua']
    assert cfg0.headers['Accept-Language'] == 'en-US,en;q=0.9'
    stealth_obj = created_adapters[0]._stealth
    assert stealth_obj.navigator_platform_override == 'Linux x86_64'
    assert stealth_obj.navigator_user_agent_override == cfg0.user_agent
    assert stealth_obj.webgl_vendor is False


def test_crawl4ai_custom_firefox_ua_omits_sec_ch_ua_and_disables_stealth_sec_ch_ua(monkeypatch):
    import socket
    import crawl4ai
    import crawl4ai.async_dispatcher as dispatch_module
    import crawl4ai.utils as utils
    from crawl4ai.models import CrawlResult, MarkdownGenerationResult
    from backend.tools.fetch_worker_runtime import CrawlRuntime

    firefox_ua = 'Mozilla/5.0 (X11; Linux x86_64; rv:130.0) Gecko/20100101 Firefox/130.0'
    real_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if isinstance(host, str) and host.rstrip('.').lower().endswith('.example'):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', int(port or 443)))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, 'getaddrinfo', fake_getaddrinfo)
    monkeypatch.setattr(utils, 'get_true_memory_usage_percent', lambda: 10)
    monkeypatch.setattr(dispatch_module, 'get_true_memory_usage_percent', lambda: 10)
    official_many = crawl4ai.AsyncWebCrawler.arun_many

    created_configs = []
    created_adapters = []

    class Context:
        async def new_page(self):
            return SimpleNamespace(context=self)

        async def close(self):
            pass

    class FakeStealthAdapter:
        def __init__(self):
            self._stealth = object()

    class Manager:
        def __init__(self, browser_config):
            self.sessions = {}
            self.config = browser_config
            self.browser = SimpleNamespace(version='153.0.8010.12')
            self._stealth_adapter = FakeStealthAdapter()
            created_adapters.append(self._stealth_adapter)

        async def create_browser_context(self, config):
            return Context()

        async def setup_context(self, context, config):
            pass

        async def _apply_stealth_to_page(self, page):
            pass

    class Crawler:
        def __init__(self, **kwargs):
            self.browser_config = kwargs['config']
            created_configs.append(self.browser_config)
            self.crawler_strategy = SimpleNamespace(browser_manager=Manager(self.browser_config))

        async def start(self):
            pass

        async def close(self):
            pass

        async def arun_many(self, urls, config, dispatcher):
            return await official_many(self, urls, config=config, dispatcher=dispatcher)

        async def arun(self, url, config):
            return CrawlResult(
                url=url,
                html='<p>ok</p>',
                success=True,
                markdown=MarkdownGenerationResult(
                    raw_markdown='ok', markdown_with_citations='', references_markdown=''
                ),
                status_code=200,
            )

    monkeypatch.setattr(crawl4ai, 'AsyncWebCrawler', Crawler)

    async def run():
        runtime = CrawlRuntime()
        try:
            await runtime.fetch(payload('https://firefox.example/', crawl4ai_user_agent=firefox_ua))
        finally:
            await runtime.close()

    asyncio.run(run())

    cfg = created_configs[0]
    assert cfg.user_agent == firefox_ua
    assert cfg.browser_hint == ''
    assert 'sec-ch-ua' not in cfg.headers
    assert cfg.headers['Accept-Language'] == 'en-US,en;q=0.9'
    stealth_obj = created_adapters[0]._stealth
    assert stealth_obj.sec_ch_ua is False
    assert stealth_obj.navigator_user_agent_override == firefox_ua
    assert stealth_obj.navigator_platform_override == 'Linux x86_64'


def test_response_falls_back_to_html_when_markdown_generation_result_is_empty():
    from crawl4ai.models import CrawlResult, MarkdownGenerationResult
    from backend.tools.fetch_worker_runtime import _response

    empty_md = MarkdownGenerationResult(
        raw_markdown='', markdown_with_citations='', references_markdown='', fit_markdown='   '
    )
    res_cleaned = CrawlResult(
        url='https://example.com/a',
        html='<html><body>raw</body></html>',
        cleaned_html='<article>cleaned content</article>',
        success=True,
        markdown=empty_md,
        status_code=200,
    )
    out = _response(res_cleaned, 'https://example.com/a', 'chromium')
    assert out['content_type'] == 'text/html'
    assert out['body'] == '<article>cleaned content</article>'

    res_html = CrawlResult(
        url='https://example.com/b',
        html='<html><body>raw html body</body></html>',
        cleaned_html='',
        success=True,
        markdown=empty_md,
        status_code=200,
    )
    out_html = _response(res_html, 'https://example.com/b', 'chromium')
    assert out_html['content_type'] == 'text/html'
    assert out_html['body'] == '<html><body>raw html body</body></html>'

    res_text = SimpleNamespace(
        url='https://example.com/c',
        html='',
        cleaned_html='',
        text='plain fallback text',
        markdown=empty_md,
        status_code=200,
    )
    out_text = _response(res_text, 'https://example.com/c', 'chromium')
    assert out_text['content_type'] == 'text/plain'
    assert out_text['body'] == 'plain fallback text'


def test_post_crawl_ssrf_deduplicates_hosts_and_tolerates_unresolvable_subresource_dns(monkeypatch):
    import socket
    import crawl4ai
    import crawl4ai.async_dispatcher as dispatch_module
    import crawl4ai.utils as utils
    from crawl4ai.models import CrawlResult, MarkdownGenerationResult
    from backend.tools.fetch_worker_runtime import CrawlRuntime
    from backend.tools.web_tools import FetchSecurityError

    dns_calls = []

    def fake_getaddrinfo(host, port, *args, **kwargs):
        clean = str(host).rstrip('.').lower()
        dns_calls.append((clean, int(port or 0)))
        if clean == 'dead-tracker.example':
            raise socket.gaierror(-2, 'Name or service not known')
        if clean == 'dead-doc.example':
            raise socket.gaierror(-2, 'Name or service not known')
        if clean.endswith('.example'):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', int(port or 443)))]
        raise AssertionError(f'Unexpected DNS lookup for {host}')

    monkeypatch.setattr(socket, 'getaddrinfo', fake_getaddrinfo)
    monkeypatch.setattr(utils, 'get_true_memory_usage_percent', lambda: 10)
    monkeypatch.setattr(dispatch_module, 'get_true_memory_usage_percent', lambda: 10)
    official_many = crawl4ai.AsyncWebCrawler.arun_many

    mode = {'scenario': 'subresources'}

    class Context:
        def __init__(self):
            self.listeners = {}

        async def route(self, pattern, handler):
            pass

        def on(self, event, handler):
            self.listeners.setdefault(event, []).append(handler)

        async def new_page(self):
            return SimpleNamespace(context=self)

        async def close(self):
            pass

    class Manager:
        def __init__(self):
            self.sessions = {}

        async def create_browser_context(self, config):
            return Context()

        async def setup_context(self, context, config):
            pass

    class Crawler:
        def __init__(self, **kwargs):
            self.crawler_strategy = SimpleNamespace(browser_manager=Manager())

        async def start(self):
            pass

        async def close(self):
            pass

        async def arun_many(self, urls, config, dispatcher):
            return await official_many(self, urls, config=config, dispatcher=dispatcher)

        async def arun(self, url, config):
            ctx = self.crawler_strategy.browser_manager.sessions[config.session_id][0]
            listeners = ctx.listeners.get('response', [])
            if mode['scenario'] == 'subresources':
                responses = [
                    SimpleNamespace(
                        url='https://public.example/',
                        status=200,
                        headers={},
                        request=SimpleNamespace(resource_type='document'),
                    ),
                    SimpleNamespace(
                        url='https://cdn.example/a.js',
                        status=200,
                        headers={},
                        request=SimpleNamespace(resource_type='script'),
                    ),
                    SimpleNamespace(
                        url='https://cdn.example/b.js',
                        status=200,
                        headers={},
                        request=SimpleNamespace(resource_type='script'),
                    ),
                    SimpleNamespace(
                        url='https://cdn.example/c.css',
                        status=200,
                        headers={},
                        request=SimpleNamespace(resource_type='stylesheet'),
                    ),
                    SimpleNamespace(
                        url='https://dead-tracker.example/pixel.gif',
                        status=200,
                        headers={},
                        request=SimpleNamespace(resource_type='image'),
                    ),
                ]
            else:
                responses = [
                    SimpleNamespace(
                        url='https://public.example/',
                        status=302,
                        headers={'Location': 'https://dead-doc.example/landing'},
                        request=SimpleNamespace(resource_type='document'),
                    ),
                ]
            for resp in responses:
                for listener in listeners:
                    listener(resp)
            return CrawlResult(
                url='https://public.example/',
                html='<p>article content</p>',
                success=True,
                markdown=MarkdownGenerationResult(
                    raw_markdown='article content',
                    markdown_with_citations='',
                    references_markdown='',
                ),
                status_code=200,
            )

    monkeypatch.setattr(crawl4ai, 'AsyncWebCrawler', Crawler)

    async def run():
        runtime = CrawlRuntime()
        try:
            # 1. Multiple subresources on cdn.example deduplicate to 1 DNS check,
            # and unresolvable non-document subresource DNS does not kill the main page.
            value = await runtime.fetch(payload('https://public.example/'))
            assert value['status_code'] == 200
            assert 'article content' in value['body']
            assert dns_calls.count(('cdn.example', 443)) == 1
            assert dns_calls.count(('dead-tracker.example', 443)) == 1

            # 2. Main-document DNS failure MUST still raise FetchSecurityError.
            mode['scenario'] = 'dead_doc'
            with pytest.raises(FetchSecurityError, match='unable to resolve public network target via DNS'):
                await runtime.fetch(payload('https://public.example/'))
        finally:
            await runtime.close()

    asyncio.run(run())
