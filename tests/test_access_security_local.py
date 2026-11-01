"""Local HTTP/SSE/WS works independently, without turning Next into a LAN gateway."""
import pytest
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.api.auth import router
from backend.security.config import SecurityConfig, load_security_config
from backend.security.middleware import AccessSecurityMiddleware
from backend.security.sessions import AccessSecurityRuntime
from test_access_security_config import security_data, write_config

FRONTEND_PORT = 13000
BACKEND_PORT = 18090
LOCAL_ORIGIN = 'http://localhost:13000'


def local_runtime(tmp_path, *, enabled=True):
    data = security_data()
    data['access']['local_admin_bypass'] = enabled
    cfg = load_security_config(write_config(tmp_path, data), tmp_path)
    return AccessSecurityRuntime.from_config(cfg, local_frontend_port=FRONTEND_PORT,
                                             local_backend_port=BACKEND_PORT, allow_local_only=True)


def local_client(tmp_path, *, peer='127.0.0.1'):
    app = FastAPI()
    app.state.access_security_runtime = local_runtime(tmp_path)
    app.state.effects = 0
    app.include_router(router)
    @app.api_route('/business', methods=['GET', 'POST', 'DELETE'])
    async def business(request: Request):
        app.state.effects += 1
        return request.state.access_admission.as_status()
    @app.get('/config')
    async def config():
        return {'server': {'port': BACKEND_PORT}}
    @app.get('/stream')
    async def stream():
        app.state.effects += 1
        async def frames():
            yield 'data: local stream\n\n'
        return StreamingResponse(frames(), media_type='text/event-stream')
    @app.websocket('/socket')
    async def socket(websocket: WebSocket):
        app.state.effects += 1
        await websocket.accept()
        await websocket.send_json(websocket.state.access_admission.as_status())
        await websocket.close()
    app.add_middleware(AccessSecurityMiddleware)
    client = TestClient(app, base_url=LOCAL_ORIGIN, client=(peer, 12345))
    return app, client


def test_explicit_local_only_factory_needs_no_web_files_and_never_grants_lan(tmp_path):
    obj = local_runtime(tmp_path)
    assert obj.gateway_ready is False
    assert obj.local_frontend_port == FRONTEND_PORT
    assert obj.local_backend_port == BACKEND_PORT
    assert obj._credentials == {}
    assert not obj.gateway_matches('g'*43)
    for source in ('192.168.1.88', '192.168.1.20', '192.168.1.21'):
        assert not obj.admit(source, None).authenticated
    assert not (tmp_path/'data').exists()


def test_local_only_is_explicit_and_flag_false_keeps_fail_closed(tmp_path):
    cfg = load_security_config(write_config(tmp_path), tmp_path)
    with pytest.raises(ValueError, match='missing'):
        AccessSecurityRuntime.from_config(cfg)
    with pytest.raises(ValueError, match='missing'):
        local_runtime(tmp_path, enabled=False)
    with pytest.raises(TypeError):
        AccessSecurityRuntime.from_config(security_data(), allow_local_only=True)


def test_factory_revalidates_typed_metadata_and_does_not_mask_programming_errors(tmp_path, monkeypatch):
    import backend.security.sessions as sessions
    cfg = load_security_config(write_config(tmp_path), tmp_path)
    unsafe = cfg.model_copy(update={'gateway': cfg.gateway.model_copy(update={'trusted_peer_ipv4':'192.168.1.21'})})
    with pytest.raises(ValueError):
        AccessSecurityRuntime.from_config(unsafe, local_frontend_port=FRONTEND_PORT, allow_local_only=True)
    def bug(_):
        raise RuntimeError('programming error must propagate')
    monkeypatch.setattr(sessions, 'validate_runtime_config', bug)
    with pytest.raises(RuntimeError, match='programming error'):
        AccessSecurityRuntime.from_config(cfg, local_frontend_port=FRONTEND_PORT, allow_local_only=True)


def provision_temp_web_files(cfg):
    from backend.security.tls import init_ca, issue_server
    cfg.access.credentials_file.parent.mkdir(parents=True, mode=0o700)
    cfg.access.credentials_file.write_text('credentials: []\n')
    cfg.access.credentials_file.chmod(0o600)
    cfg.gateway.shared_secret_file.write_text('g'*43)
    cfg.gateway.shared_secret_file.chmod(0o600)
    init_ca(cfg)
    issue_server(cfg)


def test_ready_web_material_uses_full_snapshot_and_both_channels(tmp_path):
    cfg = load_security_config(write_config(tmp_path), tmp_path)
    provision_temp_web_files(cfg)
    obj = AccessSecurityRuntime.from_config(cfg, local_frontend_port=FRONTEND_PORT,
                                             local_backend_port=BACKEND_PORT, allow_local_only=True)
    assert obj.gateway_ready and obj.gateway_matches('g'*43)
    assert obj.admit('192.168.1.20', None).method == 'allowlist'
    _, client = local_client(tmp_path)
    assert client.get('/business').status_code == 200
    assert client.get('/business', headers={'host':'192.168.1.88:8443', 'x-llm-gateway-key':'g'*43,
                                           'x-llm-client-ip':'192.168.1.20'}).status_code == 200


def test_disabling_local_flag_rejects_direct_channel_even_with_complete_web_snapshot(tmp_path):
    cfg = load_security_config(write_config(tmp_path), tmp_path)
    provision_temp_web_files(cfg)
    cfg = cfg.model_copy(update={'access':cfg.access.model_copy(update={'local_admin_bypass':False})})
    obj = AccessSecurityRuntime.from_config(cfg, local_frontend_port=FRONTEND_PORT,
                                             local_backend_port=BACKEND_PORT, allow_local_only=True)
    assert obj.gateway_ready
    app, client = local_client(tmp_path)
    app.state.access_security_runtime = obj
    assert client.get('/business').status_code == 403
    assert client.post('/business', headers={'origin':LOCAL_ORIGIN}).status_code == 403
    assert app.state.effects == 0


def test_invalid_web_material_can_only_disable_gateway_without_writes_or_secret_logging(tmp_path, capsys):
    cfg = load_security_config(write_config(tmp_path), tmp_path)
    cfg.access.credentials_file.parent.mkdir(parents=True, mode=0o700)
    cfg.access.credentials_file.write_text('credentials: PRIVATE_SENTINEL\n')
    cfg.access.credentials_file.chmod(0o600)
    before = cfg.access.credentials_file.read_bytes()
    obj = AccessSecurityRuntime.from_config(cfg, local_frontend_port=FRONTEND_PORT,
                                             local_backend_port=BACKEND_PORT, allow_local_only=True)
    assert not obj.gateway_ready and obj._credentials == {}
    assert cfg.access.credentials_file.read_bytes() == before
    assert not cfg.gateway.shared_secret_file.exists()
    captured = capsys.readouterr()
    assert 'PRIVATE_SENTINEL' not in captured.out + captured.err


@pytest.mark.parametrize('port', [True, 0, 65536, '13000'])
def test_factory_local_ports_are_strict_and_bounded(tmp_path, port):
    cfg = load_security_config(write_config(tmp_path), tmp_path)
    with pytest.raises(ValueError):
        AccessSecurityRuntime.from_config(cfg, local_frontend_port=port, allow_local_only=True)


@pytest.mark.parametrize('host', ['localhost:13000', '127.0.0.1:13000', '[::1]:13000', 'localhost:18090', '127.0.0.1:18090', '[::1]:18090'])
def test_local_status_and_shared_business_need_no_cookie_or_gateway(tmp_path, host):
    app, client = local_client(tmp_path)
    status = client.get('/auth/status', headers={'host':host})
    assert status.status_code == 200
    assert status.json() == {'authenticated':True, 'client_ip':'127.0.0.1', 'method':'allowlist', 'expires_at':None,'account_id':None,'allowlist_reason':'local'}
    assert client.get('/config', headers={'host':host}).json()['server']['port'] == BACKEND_PORT
    assert client.get('/business', headers={'host':host}).status_code == 200
    assert client.post('/business', headers={'host':host, 'origin':LOCAL_ORIGIN}).status_code == 200
    assert app.state.effects == 2
    assert not client.cookies


def test_local_stream_and_backend_websocket_work_without_nginx(tmp_path):
    app, client = local_client(tmp_path)
    stream = client.get('/stream')
    assert stream.status_code == 200
    assert stream.text == 'data: local stream\n\n'
    with client.websocket_connect('/socket', headers={'host':'127.0.0.1:18090', 'origin':LOCAL_ORIGIN}) as socket:
        assert socket.receive_json() == {'authenticated':True, 'client_ip':'127.0.0.1', 'method':'allowlist', 'expires_at':None,'account_id':None,'allowlist_reason':'local'}
    assert app.state.effects == 2


@pytest.mark.parametrize('origin', ['http://localhost:13000', 'http://127.0.0.1:13000', 'http://[::1]:13000'])
def test_matching_local_frontend_origins_can_write(tmp_path, origin):
    _, client = local_client(tmp_path)
    assert client.post('/business', headers={'origin':origin}).status_code == 200


@pytest.mark.parametrize('origin', [None, 'null', 'http://evil.example:13000', 'http://localhost:18090', 'https://localhost:13000', 'http://localhost:3000', 'http://localhost:13000/', 'http://localhost:13000@evil.example'])
def test_local_writes_and_websocket_reject_missing_or_foreign_origin(tmp_path, origin):
    app, client = local_client(tmp_path)
    headers = {} if origin is None else {'origin':origin}
    assert client.post('/business', headers=headers).status_code == 403
    with pytest.raises(WebSocketDisconnect) as error:
        with client.websocket_connect('/socket', headers=headers):
            pytest.fail('invalid local WebSocket accepted')
    assert error.value.code == 1008
    assert app.state.effects == 0
    if origin is not None:
        assert client.get('/business', headers=headers).status_code == 403


@pytest.mark.parametrize('host', ['192.168.1.88:8443', 'evil.example:13000', 'localhost:3000', 'localhost:13000.evil', 'localhost:13000@evil', 'localhost:013000', 'localhost', 'localhost:13000,evil'])
def test_local_peer_is_not_enough_without_exact_actual_local_authority(tmp_path, host):
    app, client = local_client(tmp_path)
    assert client.get('/business', headers={'host':host}).status_code == 403
    assert app.state.effects == 0


@pytest.mark.parametrize('headers', [
    {'x-llm-client-ip':'127.0.0.1'}, {'x-llm-gateway-key':'g'*43},
    {'x-llm-client-ip':'192.168.1.88', 'x-llm-gateway-key':'g'*43},
    {'forwarded':'for=127.0.0.1'}, {'x-forwarded-for':'127.0.0.1'},
    {'x-forwarded-host':'localhost:13000'}, {'x-real-ip':'127.0.0.1'},
])
def test_local_branch_rejects_every_gateway_or_forwarded_identity_header(tmp_path, headers):
    app, client = local_client(tmp_path)
    assert client.get('/business', headers=headers).status_code == 403
    assert app.state.effects == 0


@pytest.mark.parametrize('headers', [[('host','localhost:13000'),('host','localhost:13000')],
                                      [('origin',LOCAL_ORIGIN),('origin',LOCAL_ORIGIN)]])
def test_local_duplicate_authority_or_origin_is_rejected(tmp_path, headers):
    app, client = local_client(tmp_path)
    assert client.post('/business', headers=headers).status_code == 403
    assert app.state.effects == 0


def test_lan_peer_cannot_impersonate_local_frontend(tmp_path):
    app, client = local_client(tmp_path, peer='192.168.1.21')
    assert client.get('/business').status_code == 403
    assert client.post('/business', headers={'origin':LOCAL_ORIGIN}).status_code == 403
    assert app.state.effects == 0


@pytest.mark.parametrize('allow_local_only,local_admin,allowed', [(True,True,True),(False,True,False),(True,False,False)])
def test_openssl_timeout_downgrades_only_explicit_local_channel(tmp_path, monkeypatch, allow_local_only, local_admin, allowed):
    import subprocess
    import backend.security.tls as tls
    cfg = load_security_config(write_config(tmp_path), tmp_path)
    provision_temp_web_files(cfg)
    cfg = cfg.model_copy(update={'access':cfg.access.model_copy(update={'local_admin_bypass':local_admin})})
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(['PRIVATE_COMMAND_SENTINEL'],30,output=b'PRIVATE_OUTPUT_SENTINEL')
    monkeypatch.setattr(tls.subprocess, 'run', timeout)
    if allowed:
        obj = AccessSecurityRuntime.from_config(cfg, allow_local_only=allow_local_only,
                                                local_frontend_port=FRONTEND_PORT)
        assert not obj.gateway_ready
        assert obj.admit('127.0.0.1',None).authenticated
        assert not obj.admit('192.168.1.88',None).authenticated
    else:
        with pytest.raises(ValueError) as error:
            AccessSecurityRuntime.from_config(cfg, allow_local_only=allow_local_only,
                                              local_frontend_port=FRONTEND_PORT)
        assert 'PRIVATE' not in str(error.value)
