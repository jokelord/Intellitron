"""Real app gate coverage and fail-closed startup before any business service."""
from access_security_account_ids import ACCOUNT_ID
from dataclasses import replace
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_access_security_config import security_data
from test_access_security_sessions import runtime
from test_access_security_http import HEADERS, ORIGIN
from test_access_security_websocket import run_connection, scope_for, next_message
from backend.security.config import SecurityConfig


@pytest.mark.asyncio
async def test_missing_security_snapshot_fails_lifespan_before_services(monkeypatch):
    import backend.main as main
    app=FastAPI()
    monkeypatch.setattr(main,'config',replace(main.config,security=None))
    monkeypatch.setattr(main,'get_llm_service',lambda:pytest.fail('security rejection must precede LLM init'))
    with pytest.raises(ValueError,match='security'):
        async with main.lifespan(app): pass


@pytest.mark.asyncio
async def test_unprovisioned_security_fails_lifespan_before_services(monkeypatch,tmp_path):
    import backend.main as main
    from backend.security.config import load_security_config
    from test_access_security_config import write_config
    cfg=load_security_config(write_config(tmp_path),tmp_path)
    cfg=cfg.model_copy(update={"access":cfg.access.model_copy(update={"local_admin_bypass":False})})
    monkeypatch.setattr(main,'config',replace(main.config,security=cfg))
    monkeypatch.setattr(main,'get_llm_service',lambda:pytest.fail('private-file rejection must precede LLM init'))
    with pytest.raises(ValueError,match='private|missing|exist'):
        async with main.lifespan(FastAPI()): pass


@pytest.mark.parametrize(('method','path'),[
 ('GET','/config'),('GET','/health'),('GET','/docs'),('GET','/openapi.json'),
 ('GET','/redoc'),('GET','/v1/web-ui/assets/anything'),('GET','/v1/models'),
 ('POST','/v1/chat/completions'),('POST','/v1/agent/chat'),
 ('GET','/v1/session/session-security/events'),('GET','/v1/request-status/request-security'),
 ('DELETE','/v1/session/session-security'),('POST','/v1/chat/stop'),
 ('POST','/v1/agent/stop'),('POST','/v1/compact/run'),('POST','/v1/cycle/start'),
 ('GET','/new-route-is-protected-by-default'),
])
def test_global_gate_covers_existing_and_future_routes_before_sideeffects(monkeypatch,method,path):
    import backend.main as main
    obj,_=runtime(); monkeypatch.setattr(main.app.state,'access_security_runtime',obj,raising=False)
    monkeypatch.setattr(main,'reload_config',lambda:pytest.fail('anonymous /config cannot reload configuration'))
    client=TestClient(main.app,base_url='https://192.168.1.88:8443',client=('127.0.0.1',1234))
    response=client.request(method,path,headers={**HEADERS,**ORIGIN},json={})
    assert response.status_code == 401
    assert response.json() == {'error':'authentication_required'}


@pytest.mark.asyncio
async def test_global_asr_gate_rejects_before_socket_accept(monkeypatch):
    import backend.main as main
    obj,_=runtime(); monkeypatch.setattr(main.app.state,'access_security_runtime',obj,raising=False)
    task,queue=await run_connection(main.app,scope_for(main.app,path='/v1/asr/stream'))
    assert await next_message(queue) == {'type':'websocket.close','code':1008}
    await task


def test_internal_health_is_minimal_local_and_cannot_be_proxied(monkeypatch):
    import backend.main as main
    client=TestClient(main.app,client=('127.0.0.1',2345))
    assert client.get('/internal/healthz').json() == {'status':'ok'}
    assert client.get('/internal/healthz',headers=HEADERS).status_code == 403
    assert client.post('/internal/healthz').status_code == 403
    foreign=TestClient(main.app,client=('192.168.1.20',2345))
    assert foreign.get('/internal/healthz').status_code == 403


def test_config_response_has_no_security_secret_or_credential_registry(monkeypatch):
    import backend.main as main
    obj,_=runtime(); monkeypatch.setattr(main.app.state,'access_security_runtime',obj,raising=False)
    monkeypatch.setattr(main,'reload_config',lambda:main.config)
    client=TestClient(main.app,base_url='https://192.168.1.88:8443',client=('127.0.0.1',1234))
    login=client.post('/auth/login',headers={**HEADERS,**ORIGIN},json={'id':ACCOUNT_ID,'token':'valid-token'})
    assert login.status_code == 200
    response=client.get('/config',headers=HEADERS)
    assert response.status_code == 200
    assert all(secret not in response.text for secret in ['gateway-secret','token_sha256','credentials_file','bypass_ips','valid-token'])


@pytest.mark.asyncio
@pytest.mark.parametrize('host',['0.0.0.0','::1','localhost','192.168.1.88'])
async def test_direct_startup_rejects_nonliteral_ipv4_loopback_host_even_with_injected_runtime(monkeypatch,host):
    import backend.main as main
    obj,_=runtime();app=FastAPI();app.state.access_security_runtime=obj
    monkeypatch.setattr(main,'config',replace(main.config,server=replace(main.config.server,host=host)))
    monkeypatch.setattr(main,'get_llm_service',lambda:pytest.fail('listener rejection must precede services'))
    with pytest.raises(ValueError,match='loopback'):
        async with main.lifespan(app):pass


@pytest.mark.asyncio
async def test_direct_startup_validates_effective_override_before_private_files(monkeypatch):
    import backend.main as main
    monkeypatch.setenv('BACKEND_HOST_OVERRIDE','0.0.0.0')
    monkeypatch.setattr(main,'get_llm_service',lambda:pytest.fail('deployment rejection must precede services'))
    with pytest.raises(ValueError,match='loopback'):
        async with main.lifespan(FastAPI()):pass


def test_python_entrypoint_preserves_real_asgi_peer(monkeypatch):
    import backend.main as main
    captured={}
    monkeypatch.setattr('uvicorn.run',lambda *args,**kwargs:captured.update(kwargs))
    monkeypatch.setattr(main,'_validate_ocr_worker_count',lambda *_:None)
    main.main()
    assert captured.get('proxy_headers') is False
