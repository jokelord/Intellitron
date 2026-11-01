"""Exercise real bounded session state, absolute expiry and failure budgets."""
from access_security_account_ids import ACCOUNT_ID, SECOND_ACCOUNT_ID, UNKNOWN_ACCOUNT_ID
import hashlib
import pytest
from backend.security.config import SecurityConfig
from backend.security.sessions import AccessSecurityRuntime, AccessDenied
from test_access_security_config import security_data


def runtime(*, mutate=None):
    data = security_data()
    if mutate: mutate(data)
    now = [1000.0]
    obj = AccessSecurityRuntime(SecurityConfig.model_validate(data), credentials={ACCOUNT_ID: hashlib.sha256(b'valid-token').hexdigest()}, gateway_secret='g'*43, clock=lambda: now[0])
    return obj, now


def test_login_requires_registered_account():
    obj, _ = runtime()
    for id_, ip, token in [(SECOND_ACCOUNT_ID,'192.168.1.21','valid-token'),(SECOND_ACCOUNT_ID,'192.168.1.22','valid-token'),(ACCOUNT_ID,'192.168.1.21','wrong')]:
        with pytest.raises(AccessDenied) as error: obj.login(ip,id_,token)
        assert (error.value.status_code,error.value.code) == (401,'authentication_required')


def test_cookie_roams_approved_lan_and_expiry_is_absolute():
    obj, now = runtime()
    sid = obj.login('192.168.1.21',ACCOUNT_ID,'valid-token')
    assert obj.admit('192.168.1.21',sid).expires_at == 44200
    assert obj.admit('192.168.1.22',sid).authenticated
    assert not obj.admit('192.168.2.22',sid).authenticated
    now[0] = 44199
    assert obj.admit('192.168.1.21',sid).authenticated
    now[0] = 44200
    assert not obj.admit('192.168.1.21',sid).authenticated


def test_logout_revokes_cookie_but_not_allowlist():
    obj, _ = runtime(); sid = obj.login('192.168.1.21',ACCOUNT_ID,'valid-token')
    obj.logout(sid)
    assert not obj.admit('192.168.1.21',sid).authenticated
    assert obj.admit('192.168.1.20',sid).method == 'allowlist'


def test_sixth_failed_attempt_cools_down_and_then_recovers():
    obj, now = runtime()
    for _ in range(5):
        with pytest.raises(AccessDenied) as error: obj.login('192.168.1.21',ACCOUNT_ID,'wrong')
        assert error.value.status_code == 401
    with pytest.raises(AccessDenied) as error: obj.login('192.168.1.21',ACCOUNT_ID,'valid-token')
    assert error.value.status_code == 429
    now[0] += 301
    assert obj.login('192.168.1.21',ACCOUNT_ID,'valid-token')


def test_failure_window_resets_and_attempt_map_capacity_is_bounded():
    obj, now = runtime(mutate=lambda d:d['login'].update(max_tracked_ips=1))
    with pytest.raises(AccessDenied): obj.login('192.168.1.22',SECOND_ACCOUNT_ID,'wrong')
    with pytest.raises(AccessDenied) as error: obj.login('192.168.1.23',UNKNOWN_ACCOUNT_ID,'wrong')
    assert error.value.status_code == 503
    now[0] += 61
    with pytest.raises(AccessDenied) as error: obj.login('192.168.1.23',UNKNOWN_ACCOUNT_ID,'wrong')
    assert error.value.status_code == 401


def test_capacity_does_not_evict_valid_sessions():
    obj, now = runtime(mutate=lambda d:d['sessions'].update(max_total=1,max_per_ip=1))
    sid = obj.login('192.168.1.21',ACCOUNT_ID,'valid-token')
    with pytest.raises(AccessDenied) as error: obj.login('192.168.1.21',ACCOUNT_ID,'valid-token')
    assert error.value.status_code == 503
    assert obj.admit('192.168.1.21',sid).authenticated
    now[0] += 43201
    assert obj.login('192.168.1.21',ACCOUNT_ID,'valid-token') != sid


def password_runtime(*, max_verifications=2):
    from backend.security.passwords import hash_password
    data=security_data();data['login']['max_password_verifications']=max_verifications
    return AccessSecurityRuntime(SecurityConfig.model_validate(data),credentials={
        ACCOUNT_ID:hash_password(' sample password ',iterations=600000),
        SECOND_ACCOUNT_ID:hashlib.sha256(b'valid-token').hexdigest(),
    },gateway_secret='g'*43)


@pytest.mark.asyncio
async def test_async_password_login_preserves_lan_and_legacy_token_compatibility():
    obj=password_runtime()
    sid=await obj.login_async('192.168.1.21',ACCOUNT_ID,' sample password ')
    assert obj.admit('192.168.1.21',sid).method == 'token'
    assert obj.admit('192.168.1.22',sid).authenticated
    assert not obj.admit('192.168.2.22',sid).authenticated
    for ip,id_,secret in [('192.168.1.21',SECOND_ACCOUNT_ID,' sample password '),
                         ('192.168.1.21',ACCOUNT_ID,'sample password'),
                         ('192.168.1.23',UNKNOWN_ACCOUNT_ID,' sample password ')]:
        with pytest.raises(AccessDenied) as error:await obj.login_async(ip,id_,secret)
        assert error.value.status_code == 401
    assert await obj.login_async('192.168.1.22',SECOND_ACCOUNT_ID,'valid-token')


@pytest.mark.asyncio
async def test_password_work_is_bounded_lock_free_and_cancelled_call_does_not_release_slot_early(monkeypatch):
    import asyncio
    import threading
    import backend.security.sessions as sessions
    from backend.security.passwords import verify_password
    obj=password_runtime(max_verifications=1)
    token_sid=await obj.login_async('192.168.1.22',SECOND_ACCOUNT_ID,'valid-token')
    started=threading.Event();release=threading.Event()
    def controlled_verify(secret,encoded):
        started.set()
        if not release.wait(3):raise RuntimeError('test KDF release timed out')
        return verify_password(secret,encoded)
    monkeypatch.setattr(sessions,'verify_password',controlled_verify)
    first=asyncio.create_task(obj.login_async('192.168.1.21',ACCOUNT_ID,' sample password '))
    try:
        assert await asyncio.to_thread(started.wait,1)
        # Existing admissions remain responsive; every credential uses capacity.
        with pytest.raises(AccessDenied) as error:
            await obj.login_async('192.168.1.22',SECOND_ACCOUNT_ID,'valid-token')
        assert error.value.status_code == 503
        assert (await asyncio.wait_for(asyncio.to_thread(obj.admit,'192.168.1.22',token_sid),0.5)).authenticated
        first.cancel()
        with pytest.raises(asyncio.CancelledError):await first
        with pytest.raises(AccessDenied) as error:
            await asyncio.wait_for(obj.login_async('192.168.1.21',ACCOUNT_ID,' sample password '),0.5)
        assert (error.value.status_code,error.value.code) == (503,'capacity_exceeded')
    finally:
        release.set()
        await asyncio.gather(first,return_exceptions=True)
    # Wait for the actual worker (not cancelled requester) to release capacity.
    deadline=asyncio.get_running_loop().time()+2
    while True:
        try:
            sid=await obj.login_async('192.168.1.21',ACCOUNT_ID,' sample password ')
            break
        except AccessDenied as error:
            assert error.status_code == 503
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.01)
    assert obj.admit('192.168.1.21',sid).authenticated


@pytest.mark.asyncio
async def test_default_password_verification_capacity_allows_two_workers_then_rejects(monkeypatch):
    import asyncio
    import threading
    import backend.security.sessions as sessions
    obj=password_runtime()
    release=threading.Event();both_started=threading.Event();lock=threading.Lock();started=0
    real_verify=sessions.verify_password
    def controlled_verify(secret,encoded):
        nonlocal started
        with lock:
            started+=1
            if started==2:both_started.set()
        if not release.wait(3):raise RuntimeError('test KDF release timed out')
        return real_verify(secret,encoded)
    monkeypatch.setattr(sessions,'verify_password',controlled_verify)
    requests=[asyncio.create_task(obj.login_async('192.168.1.21',ACCOUNT_ID,' sample password ')) for _ in range(2)]
    try:
        assert await asyncio.to_thread(both_started.wait,1)
        with pytest.raises(AccessDenied) as error:await obj.login_async('192.168.1.21',ACCOUNT_ID,'wrong')
        assert error.value.status_code==503
    finally:release.set()
    assert all(obj.admit('192.168.1.21',sid).authenticated for sid in await asyncio.gather(*requests))


@pytest.mark.asyncio
async def test_password_failures_use_same_cooldown_as_tokens():
    obj=password_runtime()
    for _ in range(5):
        with pytest.raises(AccessDenied) as error:await obj.login_async('192.168.1.21',ACCOUNT_ID,'wrong')
        assert error.value.status_code==401
    with pytest.raises(AccessDenied) as error:await obj.login_async('192.168.1.21',ACCOUNT_ID,' sample password ')
    assert error.value.status_code==429


def test_runtime_preserves_credential_snapshot_capacity_limit():
    data=security_data()
    data['network'].update(ingress_ipv4='10.0.0.1',allowed_lan_cidrs=['10.0.0.0/8'],
                           allowed_hosts=['10.0.0.1:8443'],allowed_origins=['https://10.0.0.1:8443'])
    data['access']['bypass_ips']=[];data['tls']['subject_alt_names']=['10.0.0.1']
    from uuid import UUID
    credentials={str(UUID(int=n+1)):'a'*64 for n in range(65537)}
    with pytest.raises(ValueError,match='credentials'):
        AccessSecurityRuntime(SecurityConfig.model_validate(data),credentials=credentials,gateway_secret='g'*43)


@pytest.mark.parametrize('credentials',[
    {ACCOUNT_ID:'PRIVATE_SNAPSHOT_SENTINEL'}, {'PRIVATE_SNAPSHOT_SENTINEL\n':'a'*64},
])
def test_invalid_runtime_credentials_never_echo_private_input(credentials):
    with pytest.raises(ValueError) as error:
        AccessSecurityRuntime(SecurityConfig.model_validate(security_data()),credentials=credentials,gateway_secret='g'*43)
    assert str(error.value)=='invalid private credentials snapshot'
    assert 'PRIVATE_SNAPSHOT_SENTINEL' not in str(error.value) and 'input_value' not in str(error.value)


@pytest.mark.parametrize('source', ['127.0.0.1', '127.0.0.2', '192.168.1.88', '::ffff:127.0.0.1'])
def test_local_admin_defaults_to_allowlist_without_cookie_or_explicit_row(source):
    obj, now = runtime(mutate=lambda d:d['access'].update(bypass_ips=[]))
    admission = obj.admit(source, None)
    assert admission.authenticated and admission.method == 'allowlist'
    assert admission.expires_at is None and admission.session_id is None
    now[0] += 9999999
    assert obj.admit(source, None).authenticated
    assert not obj.admit('192.168.1.21', None).authenticated


def test_disabling_local_admin_restores_explicit_policy_and_lan_credentials_stay_required():
    obj, _ = runtime(mutate=lambda d:d['access'].update(local_admin_bypass=False))
    assert not obj.admit('127.0.0.1', None).authenticated
    assert not obj.admit('192.168.1.88', None).authenticated
    assert obj.admit('192.168.1.20', None).method == 'allowlist'
    sid = obj.login('192.168.1.21', ACCOUNT_ID, 'valid-token')
    assert obj.admit('192.168.1.21', sid).method == 'token'
    # An IP-shaped account name grants no matching network exception.
    named = AccessSecurityRuntime(obj.config,
        credentials={'127.0.0.1': hashlib.sha256(b'custom-token').hexdigest()}, gateway_secret='g'*43)
    named_sid = named.login('192.168.1.21', '127.0.0.1', 'custom-token')
    assert named.admit('192.168.1.22', named_sid).account_id == '127.0.0.1'
    assert not named.admit('127.0.0.1', named_sid).authenticated
    assert not named.admit('8.8.8.8', named_sid).authenticated
