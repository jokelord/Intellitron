"""Deterministic regressions for admission cost and revocation transport races."""
import asyncio
import hashlib
import threading

import pytest

from backend.security.config import SecurityConfig
from backend.security.middleware import AccessSecurityMiddleware
from backend.security.passwords import hash_password
from backend.security.sessions import AccessDenied, AccessSecurityRuntime
from test_access_security_config import security_data
from test_access_security_sessions import runtime


@pytest.mark.parametrize('source,reason', [
    ('127.0.0.2', 'local'), ('::ffff:127.0.0.1', 'local'),
    ('192.168.1.88', 'ingress'), ('192.168.1.20', 'bypass'),
])
def test_status_has_explicit_allowlist_reason_and_preserves_priority(source, reason):
    obj, _ = runtime()
    assert obj.admit(source, None).as_status()['allowlist_reason'] == reason
    assert obj.admit(source, None).method == 'allowlist'
    assert obj.admit('192.168.1.21', None).as_status()['allowlist_reason'] is None
    sid = obj.login('192.168.1.21', next(iter(obj._credentials)), 'valid-token')
    assert obj.admit('192.168.1.21', sid).as_status()['allowlist_reason'] is None


@pytest.mark.asyncio
@pytest.mark.parametrize('configured,high_cost', [(650000, 750000), (800000, 750000)])
async def test_every_valid_id_uses_same_snapshot_kdf_budget_off_loop(monkeypatch, configured, high_cost):
    data = security_data()
    data['login']['password_hash_iterations'] = configured
    records = {
        'Exact Low': hash_password('right', iterations=600000),
        'Exact High': hash_password('right', iterations=high_cost),
        'Exact Token': hashlib.sha256(b'right').hexdigest(),
    }
    obj = AccessSecurityRuntime(SecurityConfig.model_validate(data), credentials=records, gateway_secret='g'*43)
    # Mutating caller-owned records cannot alter the startup work budget.
    records.clear()
    loop_thread = threading.get_ident()
    work = []
    real_kdf = hashlib.pbkdf2_hmac
    def measured_kdf(name, secret, salt, iterations, **kwargs):
        work.append((iterations, threading.get_ident()))
        return real_kdf(name, secret, salt, iterations, **kwargs)
    monkeypatch.setattr(hashlib, 'pbkdf2_hmac', measured_kdf)
    for account, secret, expected in [
        ('Exact Low', 'right', 200), ('Exact High', 'wrong', 401),
        ('Exact Token', 'right', 200), ('Exact Token', 'wrong', 401),
        ('Unknown Exact', 'right', 401), ('Exact High', 'right', 200),
    ]:
        work.clear()
        if expected == 200:
            sid = await obj.login_async('192.168.1.21', account, secret)
            assert obj.admit('192.168.1.21', sid).account_id == account
        else:
            with pytest.raises(AccessDenied) as error:
                await obj.login_async('192.168.1.21', account, secret)
            assert error.value.status_code == expected
        assert sum(cost for cost, _ in work) == max(configured, high_cost)
        assert work and all(worker != loop_thread for _, worker in work)


@pytest.mark.asyncio
@pytest.mark.parametrize('account,secret', [('Exact Token', 'right'), ('Unknown Exact', 'wrong')])
async def test_token_and_unknown_cancelled_workers_keep_shared_capacity(monkeypatch, account, secret):
    data = security_data(); data['login']['max_password_verifications'] = 1
    obj = AccessSecurityRuntime(SecurityConfig.model_validate(data), credentials={
        'Exact Token': hashlib.sha256(b'right').hexdigest(),
        'Exact Password': hash_password('right', iterations=600000),
    }, gateway_secret='g'*43)
    existing = obj.login('192.168.1.21', 'Exact Token', 'right')
    entered = threading.Event(); release = threading.Event(); finished = threading.Event()
    real_kdf = hashlib.pbkdf2_hmac
    def blocking_kdf(*args, **kwargs):
        entered.set()
        try:
            if not release.wait(5): raise AssertionError('KDF barrier timed out')
            return real_kdf(*args, **kwargs)
        finally: finished.set()
    monkeypatch.setattr(hashlib, 'pbkdf2_hmac', blocking_kdf)
    task = asyncio.create_task(obj.login_async('192.168.1.22', account, secret))
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        for candidate in ('Exact Token', 'Unknown Exact', 'Exact Password'):
            with pytest.raises(AccessDenied) as error:
                await obj.login_async('192.168.1.23', candidate, 'right')
            assert (error.value.status_code, error.value.code) == (503, 'capacity_exceeded')
        assert obj.admit('192.168.1.21', existing).authenticated
        obj.logout(existing)
        assert not obj.admit('192.168.1.21', existing).authenticated
        task.cancel()
        with pytest.raises(asyncio.CancelledError): await task
        with pytest.raises(AccessDenied) as error:
            await obj.login_async('192.168.1.23', 'Unknown Exact', 'wrong')
        assert error.value.status_code == 503
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.to_thread(finished.wait, 5)
    assert not obj._sessions


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['http', 'websocket'])
@pytest.mark.parametrize('inflight_terminal', [False, True])
async def test_revocation_cancels_and_settles_inflight_send_before_single_terminal(kind, inflight_terminal):
    obj, _ = runtime(mutate=lambda d:d['sessions'].update(connection_recheck_seconds=0.01))
    sid = obj.login('192.168.1.21', next(iter(obj._credentials)), 'valid-token')
    admission = obj.admit('192.168.1.21', sid)
    entered = asyncio.Event(); cancelled = asyncio.Event(); cleanup_release = asyncio.Event(); cleaned = asyncio.Event()
    messages = []; active = 0; overlap = False
    terminal = ({'type':'websocket.close', 'code':1000} if kind == 'websocket' else
                {'type':'http.response.body', 'body':b'end', 'more_body':False})
    frame = terminal if inflight_terminal else ({'type':'websocket.send', 'text':'old'} if kind == 'websocket' else
                {'type':'http.response.body', 'body':b'old', 'more_body':True})
    async def send(message):
        nonlocal active, overlap
        active += 1
        overlap |= active > 1
        try:
            if message is frame:
                entered.set()
                try: await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    await cleanup_release.wait()
            messages.append(message)
        finally: active -= 1
    async def application(scope, receive, app_send):
        await app_send({'type':'websocket.accept'} if kind == 'websocket' else
                       {'type':'http.response.start','status':200,'headers':[(b'content-type',b'text/event-stream')]})
        try: await app_send(frame)
        finally:
            # Cleanup may attempt its own terminal and late data after revocation.
            await app_send(terminal)
            await app_send({'type':'websocket.send','text':'late'} if kind == 'websocket' else
                           {'type':'http.response.body','body':b'late','more_body':True})
            cleaned.set()
    middleware = AccessSecurityMiddleware(application)
    task = asyncio.create_task(middleware._with_recheck({'type':kind}, None, send, obj, admission))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        obj.logout(sid)
        await asyncio.wait_for(cancelled.wait(), 1)
        assert not overlap
        assert len(messages) == 1
    finally:
        cleanup_release.set()
        await asyncio.wait_for(task, 2)
    assert cleaned.is_set() and not overlap
    endings = [m for m in messages if m['type'] == 'websocket.close' or
               m['type'] == 'http.response.body' and not m.get('more_body', False)]
    assert len(endings) == 1
    assert messages[-1] is endings[0]
    if kind == 'websocket' and not inflight_terminal: assert endings[0]['code'] == 1008
    assert not any(m.get('text') == 'late' or m.get('body') == b'late' for m in messages)
