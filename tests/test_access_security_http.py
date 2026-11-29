"""Real ASGI routing must stay behind identity, Origin and cookie admission."""
from access_security_account_ids import ACCOUNT_ID
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from backend.api.auth import router
from backend.security.middleware import AccessSecurityMiddleware
from test_access_security_sessions import runtime

HEADERS = {'host':'192.168.1.88:8443','x-llm-client-ip':'192.168.1.21','x-llm-gateway-key':'g'*43}
ORIGIN = {'origin':'https://192.168.1.88:8443'}


def app_client(*, ip='192.168.1.21'):
    app = FastAPI(); obj, now = runtime(); app.state.access_security_runtime = obj
    app.include_router(router)
    app.state.effects = 0
    @app.api_route('/business', methods=['GET','POST','DELETE'])
    def business():
        app.state.effects += 1
        return {'ok':True}
    app.add_middleware(AccessSecurityMiddleware)
    client = TestClient(app,base_url='https://192.168.1.88:8443',client=('127.0.0.1',12345))
    client.headers.update(HEADERS); client.headers['x-llm-client-ip'] = ip
    return app, client, obj, now


def login(client):
    return client.post('/auth/login',headers=ORIGIN,json={'id':ACCOUNT_ID,'token':'valid-token'})


def test_anonymous_does_not_enter_handler_and_gate_key_is_not_authorization():
    app, client, _, _ = app_client()
    denied = client.get('/business')
    assert denied.status_code == 401
    assert denied.json() == {'error':'authentication_required'}
    assert app.state.effects == 0
    assert client.get('/auth/status').json() == {'authenticated':False,'client_ip':'192.168.1.21','method':None,'expires_at':None,'account_id':None,'allowlist_reason':None}


def test_cookie_flags_and_account_identity_survive_source_change():
    app, client, _, _ = app_client(); response = login(client)
    assert response.status_code == 200
    cookie = response.headers['set-cookie']
    for flag in ['__Host-llm_access=','HttpOnly','Secure','SameSite=strict','Path=/']:
        assert flag in cookie
    assert 'Domain=' not in cookie
    assert response.json() == {'authenticated':True,'client_ip':'192.168.1.21','method':'token','expires_at':44200,'account_id':ACCOUNT_ID,'allowlist_reason':None}
    assert client.get('/business').status_code == 200
    assert client.get('/business',headers={'x-llm-client-ip':'192.168.1.22'}).status_code == 200
    assert app.state.effects == 2
    assert client.post('/auth/logout',headers=ORIGIN).json()['authenticated'] is False
    assert client.get('/business').status_code == 401


@pytest.mark.parametrize('headers', [
    {'x-forwarded-for':'192.168.1.20'}, {'forwarded':'for=192.168.1.20'},
    {'x-llm-client-ip':'192.168.1.20,192.168.1.21'}, {'x-llm-gateway-key':'wrong'},
    {'host':'127.0.0.1:8090'}, {'x-llm-client-ip':'8.8.8.8'},
])
def test_foreign_or_ambiguous_gateway_identity_fails_before_handler(headers):
    app, client, _, _ = app_client()
    assert client.get('/business',headers=headers).status_code == 403
    assert app.state.effects == 0


def test_duplicate_identity_header_is_rejected():
    app, client, _, _ = app_client()
    response = client.get('/business',headers=[('x-llm-client-ip','192.168.1.20'),('x-llm-client-ip','192.168.1.21')])
    assert response.status_code == 403 and app.state.effects == 0


@pytest.mark.parametrize('origin',[None,'null','https://evil.example','https://192.168.1.88'])
def test_all_writes_need_exact_origin_even_allowlist(origin):
    app, client, _, _ = app_client(ip='192.168.1.20')
    headers = {} if origin is None else {'origin':origin}
    for path in ['/business','/auth/login','/auth/logout']:
        assert client.post(path,headers=headers,json={}).status_code == 403
    assert app.state.effects == 0


def test_login_body_is_bounded_before_parsing_and_auth_exemptions_are_exact():
    app, client, obj, _ = app_client()
    assert client.post('/auth/login',headers=ORIGIN,content=b'x'*(obj.config.login.max_body_bytes+1)).status_code == 413
    assert client.get('/auth/anything').status_code == 401
    assert client.get('/auth/logout').status_code == 401
    assert app.state.effects == 0


def test_direct_backend_peer_cannot_self_assert_identity():
    app, _, _, _ = app_client()
    with TestClient(app,base_url='https://192.168.1.88:8443',client=('192.168.1.20',12345)) as client:
        assert client.get('/business',headers=HEADERS).status_code == 403


@pytest.mark.parametrize('field',['password','token'])
def test_new_and_legacy_secret_fields_accept_registered_password(field):
    from test_access_security_sessions import password_runtime
    app,client,_,_=app_client();app.state.access_security_runtime=password_runtime()
    response=client.post('/auth/login',headers=ORIGIN,json={'id':ACCOUNT_ID,field:' sample password '})
    assert response.status_code == 200 and response.json()['method'] == 'token'
    assert client.get('/business').status_code == 200
    assert client.get('/business',headers={'x-llm-client-ip':'192.168.1.22'}).status_code == 200


def test_password_field_keeps_old_random_token_usable():
    _,client,_,_=app_client()
    assert client.post('/auth/login',headers=ORIGIN,json={'id':ACCOUNT_ID,'password':'valid-token'}).status_code == 200


@pytest.mark.parametrize('body',[
    {'id':ACCOUNT_ID}, {'id':ACCOUNT_ID,'password':'secret-sentinel','token':'secret-sentinel'},
    {'id':ACCOUNT_ID,'password':None}, {'id':ACCOUNT_ID,'password':'valid-token','token':None},
])
def test_login_requires_exactly_one_string_secret_without_error_echo(body):
    _,client,_,_=app_client()
    response=client.post('/auth/login',headers=ORIGIN,json=body)
    assert response.status_code == 400 and response.json() == {'error':'invalid_login_request'}
    assert 'secret-sentinel' not in response.text


@pytest.mark.asyncio
async def test_password_verification_does_not_block_other_http_requests_or_queue(monkeypatch):
    import asyncio
    import threading
    from httpx import AsyncClient,ASGITransport
    from test_access_security_sessions import password_runtime
    import backend.security.sessions as sessions
    from backend.security.passwords import verify_password
    app,_,_,_=app_client();app.state.access_security_runtime=password_runtime(max_verifications=1)
    started=threading.Event();release=threading.Event()
    def controlled_verify(secret,encoded):
        started.set()
        if not release.wait(3):raise RuntimeError('test KDF release timed out')
        return verify_password(secret,encoded)
    monkeypatch.setattr(sessions,'verify_password',controlled_verify)
    async with AsyncClient(transport=ASGITransport(app=app,client=('127.0.0.1',1234)),
                           base_url='https://192.168.1.88:8443',headers={**HEADERS,**ORIGIN}) as client:
        first=asyncio.create_task(client.post('/auth/login',json={'id':ACCOUNT_ID,'password':' sample password '}))
        try:
            assert await asyncio.to_thread(started.wait,1)
            status=await asyncio.wait_for(client.get('/auth/status'),0.5)
            assert status.status_code == 200 and status.json()['authenticated'] is False
            denied=await asyncio.wait_for(client.post('/auth/login',json={'id':ACCOUNT_ID,'password':'wrong'}),0.5)
            assert denied.status_code == 503
            assert app.state.effects == 0
        finally:release.set()
        assert (await first).status_code == 200


def test_login_rejects_invalid_unicode_secret_without_server_error():
    _,client,_,_=app_client()
    response=client.post('/auth/login',headers=ORIGIN,content=b'{"id":"8daee8fa-3228-4e4d-8b46-61c78be766aa","password":"\\ud800"}')
    assert response.status_code == 400 and response.json() == {'error':'invalid_login_request'}


@pytest.mark.parametrize('source', ['127.0.0.1', '127.0.0.2', '192.168.1.88'])
def test_gateway_verified_local_admin_has_full_shared_http_access_without_cookie(source):
    app, client, obj, _ = app_client(ip=source)
    assert source not in obj.config.access.bypass_ips
    response = client.get('/auth/status')
    assert response.status_code == 200
    assert response.json() == {'authenticated':True, 'client_ip':source, 'method':'allowlist', 'expires_at':None,'account_id':None,
                               'allowlist_reason':'ingress' if source == '192.168.1.88' else 'local'}
    assert client.get('/business').status_code == 200
    assert client.post('/business', headers=ORIGIN).status_code == 200
    assert client.delete('/business', headers=ORIGIN).status_code == 200
    assert app.state.effects == 3
    assert not client.cookies


@pytest.mark.parametrize('source, expected', [('127.0.0.1',403), ('192.168.1.88',401)])
def test_local_admin_can_be_explicitly_disabled_without_widening_other_lan(source, expected):
    app, client, _, _ = app_client(ip=source)
    app.state.access_security_runtime = runtime(mutate=lambda d:d['access'].update(local_admin_bypass=False))[0]
    assert client.get('/business').status_code == expected
    assert app.state.effects == 0


@pytest.mark.parametrize('source', ['127.0.0.1', '192.168.1.88'])
@pytest.mark.parametrize('headers', [
    {'x-llm-gateway-key':'wrong'}, {'x-forwarded-for':'127.0.0.1'},
    {'forwarded':'for=127.0.0.1'}, {'x-real-ip':'192.168.1.88'},
    {'host':'localhost:3000'}, {'host':'127.0.0.1:8090'},
])
def test_local_admin_still_requires_gateway_and_public_host(source, headers):
    app, client, _, _ = app_client(ip=source)
    assert client.get('/business', headers=headers).status_code == 403
    assert app.state.effects == 0


@pytest.mark.parametrize('source', ['127.0.0.1', '192.168.1.88'])
@pytest.mark.parametrize('origin', [None, 'null', 'http://localhost:3000', 'https://evil.example'])
def test_local_admin_writes_still_require_exact_public_origin(source, origin):
    app, client, _, _ = app_client(ip=source)
    headers = {} if origin is None else {'origin': origin}
    assert client.post('/business', headers=headers).status_code == 403
    assert app.state.effects == 0


@pytest.mark.parametrize('headers', [{}, {'host':'192.168.1.88:8443', 'x-llm-client-ip':'127.0.0.1'}])
def test_direct_loopback_backend_or_old_next_proxy_is_never_admin(headers):
    app, _, _, _ = app_client()
    with TestClient(app, base_url='http://127.0.0.1:8090', client=('127.0.0.1',12345)) as direct:
        assert direct.get('/business', headers=headers).status_code == 403
    assert app.state.effects == 0


@pytest.mark.parametrize('origin', ['null', 'https://evil.example', 'https://192.168.1.88'])
def test_gateway_get_rejects_foreign_origin_header(origin):
    app, client, _, _ = app_client(ip='192.168.1.20')
    response = client.get('/business', headers={'origin': origin})
    assert response.status_code == 403
    assert response.json() == {'error': 'origin_rejected'}
    assert app.state.effects == 0


def test_relogin_revokes_prior_session_without_leaking_per_ip_capacity():
    app, client, _, _ = app_client(ip='192.168.1.21')
    obj, _ = runtime(mutate=lambda d: d['sessions'].update(max_total=1, max_per_ip=1))
    app.state.access_security_runtime = obj

    first = login(client)
    assert first.status_code == 200
    first_cookie = client.cookies.get('__Host-llm_access')
    assert first_cookie

    # Failed re-login must NOT revoke the existing valid session.
    failed = client.post('/auth/login', headers=ORIGIN, json={'id': ACCOUNT_ID, 'token': 'wrong'})
    assert failed.status_code == 401
    assert obj.admit('192.168.1.21', first_cookie).authenticated

    # Successful re-login with prior cookie replaces the prior session cleanly without hitting 503.
    second = login(client)
    assert second.status_code == 200
    second_cookie = client.cookies.get('__Host-llm_access')
    assert second_cookie and second_cookie != first_cookie
    assert not obj.admit('192.168.1.21', first_cookie).authenticated
    assert obj.admit('192.168.1.21', second_cookie).authenticated
    assert len(obj._sessions) == 1
