"""Real TLS proxy regression. Requires NGINX_BINARY or a discoverable Nginx."""
import asyncio
from contextlib import contextmanager
import hashlib
import http.client
import json
from ipaddress import ip_address
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import threading
import time

import httpx
import pytest
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import Response, StreamingResponse
import uvicorn
import yaml

from backend.api.auth import router
from backend.security.config import SecurityConfig
from backend.security.deployment import render_nginx_config
from backend.security.middleware import AccessSecurityMiddleware
from backend.security.sessions import AccessSecurityRuntime
from backend.security.tls import init_ca, issue_server


GATEWAY_ACCOUNT_ID = " 研发 Alice #1 👩‍💻 "
UNKNOWN_GATEWAY_ACCOUNT_ID = "未登记的帐号"


BUFFERED_ASSET = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 6144


LARGE_BODY_PATHS = (
    "/v1/chat/completions", "/v1/agent/chat", "/v1/responses",
    "/v1/process-image", "/v1/process-image-binary", "/v1/compact/run",
)


def test_large_budget_location_paths_exist_in_real_backend_router():
    import re
    from backend.api.chat import router as chat_router
    from backend.api.agent import router as agent_router
    from backend.api.compact import router as compact_router
    routes = FastAPI()
    for api_router in (chat_router, agent_router, compact_router):
        routes.include_router(api_router)
    actual = {path for path, methods in routes.openapi()["paths"].items() if "post" in methods}
    template = (Path(__file__).resolve().parents[1]/"deploy/nginx/llm-access.conf.template").read_text()
    pattern = re.search(r"location ~ (\S+) \{\s+client_max_body_size @@BODY_MAX@@;", template).group(1)
    # Enumerate the regex language from its fixed URI prefix and finite alternatives.
    # The template deliberately has no wildcard or nested alternatives for this policy.
    assert pattern.startswith("^/api/backend/v1/(") and pattern.endswith(")$")
    paths = {"/v1/" + leaf for leaf in pattern[len("^/api/backend/v1/("):-2].split("|")}
    assert paths == set(LARGE_BODY_PATHS)
    assert paths <= actual


def _assert_large_budget_parity(post_paths, nginx_pattern, policy_path):
    import re
    result = subprocess.run([
        "node", "--experimental-strip-types", "--input-type=module", "-e", """
        import {readFileSync} from 'node:fs';
        const {getBackendProxyBodyLimit} = await import(process.argv[1]);
        const paths = JSON.parse(readFileSync(0, 'utf8'));
        process.stdout.write(JSON.stringify(Object.fromEntries(paths.map(path => [path,
          getBackendProxyBodyLimit({method:'POST',path:path.slice(1).split('/'),contentType:'application/json'})
        ]))));
        """, policy_path.as_uri(),
    ], input=json.dumps(sorted(post_paths)), capture_output=True, text=True, check=True)
    next_limits = json.loads(result.stdout)
    mismatches = {
        path: {"next_limit": next_limits[path], "nginx_large": bool(re.fullmatch(nginx_pattern, "/api/backend" + path))}
        for path in post_paths
        if (next_limits[path] == 142606336) != bool(re.fullmatch(nginx_pattern, "/api/backend" + path))
    }
    assert not mismatches, f"Next/Nginx large-body classification differs: {mismatches}"


def test_large_budget_policy_matches_next_for_every_real_backend_post_route():
    import re
    from backend.main import app
    root = Path(__file__).resolve().parents[1]
    # OpenAPI flattens the application's actual included routers without starting
    # its lifespan, producer workers, or any inference services.
    post_paths = {path for path, methods in app.openapi()["paths"].items() if "post" in methods}
    assert set(LARGE_BODY_PATHS) <= post_paths
    assert "/v1/agent/stop" in post_paths
    template = (root / "deploy/nginx/llm-access.conf.template").read_text()
    pattern = re.search(r"location ~ (\S+) \{\s+client_max_body_size @@BODY_MAX@@;", template).group(1)
    _assert_large_budget_parity(post_paths, pattern, root / "frontend/src/lib/backend-proxy-policy.ts")


def free_port(host="127.0.0.1"):
    with socket.socket() as probe:
        probe.bind((host, 0))
        return probe.getsockname()[1]


@contextmanager
def serve(app, port):
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, proxy_headers=False, log_level="error", ws="websockets-sansio"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(.01)
    assert server.started
    try:
        yield
    finally:
        server.should_exit = True
        thread.join(timeout=5)


@pytest.fixture
def gateway(tmp_path, request):
    binary = os.environ.get("NGINX_BINARY") or shutil.which("nginx")
    if not binary:
        pytest.skip("real Nginx unavailable; gateway behavior not verified")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(("192.168.1.1", 9))  # Route lookup only: no datagram is sent.
        host = probe.getsockname()[0]
    if not ip_address(host).is_private or ip_address(host).is_loopback:
        pytest.skip("No existing private IPv4 available for strict LAN integration")
    port, backend_port, frontend_port = free_port(host), free_port(), free_port()
    public = f"https://{host}:{port}"
    raw = yaml.safe_load((Path(__file__).resolve().parents[1] / "config/config-security.yaml").read_text())["security"]
    raw["network"] = dict(ingress_ipv4=host, ingress_port=port, allowed_lan_cidrs=[host+"/32"])
    raw["tls"].pop("subject_alt_names", None)
    raw["tls"].update(ca_certificate_path=str(tmp_path/"ca.crt"), certificate_path=str(tmp_path/"server.crt"), private_key_path=str(tmp_path/"server.key"))
    raw["sessions"]["connection_recheck_seconds"] = .05
    if getattr(request, "param", None) == "small_login_budget":
        raw["login"]["max_body_bytes"] = 128
    raw["access"]["bypass_ips"] = []
    local_admin_mode = getattr(request, "param", None) == "local_admin"
    if local_admin_mode:
        raw["access"].pop("local_admin_bypass", None)  # Exercise typed default true.
        raw["access"]["bypass_ips"] = []
    else:
        raw["access"]["local_admin_bypass"] = False
    if getattr(request, "param", False) is True:
        raw["access"]["bypass_ips"] = [host]
    password_book_mode = getattr(request, "param", None) == "password_book"
    raw["access"]["credential_source"] = "password_book" if password_book_mode else "canonical"
    raw["access"]["credentials_file"] = str(tmp_path / "private/credentials.yaml")
    raw["access"]["password_book_file"] = str(tmp_path / "private/password-book.yaml")
    raw["gateway"]["shared_secret_file"] = str(tmp_path / "private/gateway-secret.local")
    cfg = SecurityConfig.model_validate(raw)
    gateway_key = "g" * 43
    if not password_book_mode:
        init_ca(cfg)
        issue_server(cfg)
    token = "token-that-is-only-a-test-credential"
    credentials = {GATEWAY_ACCOUNT_ID: hashlib.sha256(token.encode()).hexdigest()}
    if getattr(request, "param", None) in ("maximum_ascii_password", "maximum_unicode_password"):
        from backend.security.passwords import hash_password
        token = ("x" if request.param == "maximum_ascii_password" else "😀") * 4096
        credentials = {GATEWAY_ACCOUNT_ID: hash_password(token, iterations=cfg.login.password_hash_iterations)}
    if getattr(request, "param", None) == "password":
        from scripts.security_admin import initialize_password_book, import_password_book
        from backend.security.config import load_credentials
        token = "short-integration-password"
        initialize_password_book(cfg)
        cfg.access.password_book_file.write_text(yaml.safe_dump({"users":[{"id":GATEWAY_ACCOUNT_ID,"password":token}]}))
        import_password_book(cfg)
        credentials = load_credentials(cfg)
    if password_book_mode:
        from scripts.security_admin import setup
        from backend.security.config import load_gateway_secret
        setup(cfg)
        assert not cfg.access.credentials_file.exists()
        token = "new-book-integration-password"
        cfg.access.password_book_file.write_text(yaml.safe_dump({"users":[{"id":GATEWAY_ACCOUNT_ID,"password":token}]}))
        runtime = AccessSecurityRuntime.from_config(cfg)
        gateway_key = load_gateway_secret(cfg)
    else:
        runtime = AccessSecurityRuntime(cfg, credentials=credentials, gateway_secret=gateway_key)
    app = FastAPI()
    app.state.access_security_runtime = runtime
    app.include_router(router)
    side_effects = 0
    @app.get("/side-effects")
    async def observed_side_effects():
        return {"count": side_effects}
    @app.post("/side-effects")
    async def mutate_side_effects():
        nonlocal side_effects
        side_effects += 1
        return {"count": side_effects}
    @app.get("/business")
    async def business():
        return {"ok": True}
    async def body(request: Request):
        return {"bytes": len(await request.body())}
    for path in LARGE_BODY_PATHS:
        app.add_api_route(path, body, methods=["POST"])
    @app.get("/events")
    async def events():
        async def chunks():
            yield "data: first\n\n"
            await asyncio.sleep(.6)
            yield "data: second\n\n"
        return StreamingResponse(chunks(), media_type="text/event-stream")
    @app.websocket("/v1/asr/stream")
    async def websocket(ws: WebSocket):
        await ws.accept()
        await ws.send_text("ready")
        while True:
            await asyncio.sleep(.1)
    app.add_middleware(AccessSecurityMiddleware)
    ui = FastAPI()
    @ui.get("/{path:path}")
    async def shell(request: Request, path: str):
        if path == "buffered-test-asset.png":
            return Response(BUFFERED_ASSET, media_type="image/png",
                            headers={"X-Accel-Limit-Rate":"262144"})
        return {"shell": True, "key": request.headers.get("x-llm-gateway-key"), "ip": request.headers.get("x-llm-client-ip")}
    conf = tmp_path / "nginx.conf"
    content = render_nginx_config(cfg, gateway_key=gateway_key, backend_port=backend_port,
                                  frontend_port=frontend_port, runtime_directory=tmp_path/"nginx")
    if getattr(request, "param", None) == "slow_asset":
        # Match a nonroot distro launcher whose compiled proxy_temp directory is
        # inaccessible. Force a small response-buffer window so the upstream's
        # rate-limited response must spill, rather than fitting in kernel buffers.
        blocked_temp = tmp_path / "proxy_temp"
        blocked_temp.mkdir(mode=0o500)
        request.addfinalizer(lambda: blocked_temp.chmod(0o700))
        content = content.replace("        location / {", """        location / {
            proxy_buffers 2 4k;
            proxy_buffer_size 4k;
            proxy_busy_buffers_size 4k;
            proxy_temp_file_write_size 8k;""")
    conf.write_text(content)
    log = (tmp_path / "nginx.log").open("w+")
    with serve(app, backend_port), serve(ui, frontend_port):
        process = subprocess.Popen([binary, "-p", str(tmp_path)+"/", "-c", str(conf), "-g", "daemon off;"], stdout=log, stderr=log)
        client = httpx.Client(base_url=public, verify=ssl.create_default_context(cafile=str(cfg.tls.ca_certificate_path)), trust_env=False, timeout=5)
        deadline = time.monotonic()+5
        while time.monotonic() < deadline:
            try:
                client.get("/")
                break
            except httpx.ConnectError:
                if process.poll() is not None:
                    log.seek(0)
                    pytest.fail(log.read())
                time.sleep(.02)
        try:
            yield client, host, public, token, cfg, app.state.access_security_runtime
        finally:
            client.close()
            process.terminate()
            process.wait(timeout=5)
            log.close()


def login(client, account_id, public, token):
    response = client.post("/api/backend/auth/login", json={"id":account_id, "token":token}, headers={"Origin":public})
    assert response.status_code == 200, response.text
    return response


def test_real_gateway_cookie_origin_header_sanitization_and_media(gateway):
    client, host, public, token, _, _ = gateway
    shell = client.get("/", headers={"X-LLM-Gateway-Key":"g"*43, "X-LLM-Client-IP":"192.168.1.20"})
    assert shell.json() == {"shell":True, "key":None, "ip":None}
    assert shell.headers["x-frame-options"] == "DENY"
    assert shell.headers["content-security-policy"] == "frame-ancestors 'none'"
    assert shell.headers["x-content-type-options"] == "nosniff"
    assert shell.headers["referrer-policy"] == "no-referrer"
    forged = client.get("/api/backend/business", headers={"X-LLM-Client-IP":"192.168.1.20", "X-LLM-Gateway-Key":"g"*43, "X-Forwarded-For":"192.168.1.20", "X-Forwarded-Port":"443"})
    assert forged.status_code == 401
    assert forged.json() == {"error":"authentication_required"}
    assert client.get("/api/backend/internal/healthz").status_code == 404
    assert client.get("/api/backend/%69nternal/healthz").status_code == 404
    assert client.get("/v1/asr/stream").status_code == 404
    response = login(client, GATEWAY_ACCOUNT_ID, public, token)
    assert "Secure" in response.headers["set-cookie"]
    assert client.get("/api/backend/business").json() == {"ok":True}
    assert client.post("/api/backend/business").status_code == 403
    for path in LARGE_BODY_PATHS:
        response = client.post("/api/backend"+path, content=b"x"*1048577, headers={"Origin":public})
        assert response.status_code == 200 and response.json() == {"bytes":1048577}, (path, response.text)
    for path in ("/process-image", "/process-image-binary", "/unknown-api"):
        assert client.post("/api/backend" + path, content=b"small", headers={"Origin": public}).status_code == 404
        assert client.post("/api/backend" + path, content=b"x"*1048577, headers={"Origin": public}).status_code == 413
    # Header-only oversized requests prove the configured upper bound without
    # allocating or uploading a 136 MiB body in the test process.
    for path in LARGE_BODY_PATHS:
        connection = http.client.HTTPSConnection(host, gateway[4].network.ingress_port,
            context=ssl.create_default_context(cafile=str(gateway[4].tls.ca_certificate_path)), timeout=5)
        try:
            connection.putrequest("POST", "/api/backend" + path)
            connection.putheader("Content-Length", str(gateway[4].gateway.max_body_bytes + 1))
            connection.endheaders()
            assert connection.getresponse().status == 413
        finally:
            connection.close()
    assert client.post("/api/backend/auth/login", content=b"x"*(gateway[4].login.max_body_bytes+1), headers={"Origin":public}).status_code == 413
    assert client.post("/api/backend/business", content=b"x"*1048577, headers={"Origin":public}).status_code == 413
    assert client.post("/api/backend/auth/logout", headers={"Origin":public}).status_code == 200
    assert client.get("/api/backend/business").status_code == 401
    outside_transport = httpx.HTTPTransport(local_address="127.0.0.1", verify=ssl.create_default_context(cafile=str(gateway[4].tls.ca_certificate_path)))
    with httpx.Client(transport=outside_transport, trust_env=False) as outside:
        assert outside.get(public + "/").status_code == 403


@pytest.mark.parametrize("gateway", ["maximum_ascii_password", "maximum_unicode_password"], indirect=True)
def test_real_gateway_login_accepts_maximum_password_utf8_and_escaped_json(gateway):
    client, _, public, password, cfg, _ = gateway
    for ensure_ascii in (False, True):
        body = json.dumps({"id": GATEWAY_ACCOUNT_ID, "password": password}, ensure_ascii=ensure_ascii).encode()
        assert 4096 < len(body) <= cfg.login.max_body_bytes
        response = client.post("/api/backend/auth/login", content=body,
                               headers={"Origin": public, "Content-Type": "application/json"})
        assert response.status_code == 200, response.text
        assert response.json()["authenticated"] is True
        assert client.get("/api/backend/business").status_code == 200


@pytest.mark.parametrize("gateway", ["small_login_budget"], indirect=True)
def test_real_gateway_respects_operator_lower_login_transport_budget(gateway):
    client, _, public, _, cfg, _ = gateway
    response = client.post("/api/backend/auth/login", content=b"x" * (cfg.login.max_body_bytes + 1), headers={"Origin": public})
    assert response.status_code == 413


def test_real_gateway_sse_chunks_and_wss_cookie_revocation(gateway):
    from websockets.asyncio.client import connect
    from websockets.exceptions import ConnectionClosedError, InvalidStatus
    client, host, public, token, cfg, _ = gateway
    login(client, GATEWAY_ACCOUNT_ID, public, token)
    started = time.monotonic()
    with client.stream("GET", "/api/backend/events") as response:
        assert next(response.iter_lines()) == "data: first"
        assert time.monotonic()-started < .5
    context = ssl.create_default_context(cafile=str(cfg.tls.ca_certificate_path))
    url = public.replace("https:", "wss:") + "/api/backend/v1/asr/stream"
    cookie = "; ".join(f"{name}={value}" for name,value in client.cookies.items())

    async def check_websocket():
        # Keep TLS WebSocket I/O on one event loop, without a sync receiver thread.
        with pytest.raises(InvalidStatus):
            async with connect(url, ssl=context, origin="https://evil.example", proxy=None):
                pytest.fail("Foreign Origin admitted")
        async with connect(url, ssl=context, origin=public, additional_headers={"Cookie":cookie}, proxy=None) as ws:
            assert await asyncio.wait_for(ws.recv(), timeout=2) == "ready"
            assert client.post("/api/backend/auth/logout", headers={"Origin":public}).status_code == 200
            with pytest.raises(ConnectionClosedError) as error:
                await asyncio.wait_for(ws.recv(), timeout=2)
            assert error.value.rcvd.code == 1008

    asyncio.run(check_websocket())


@pytest.mark.parametrize("gateway", [True], indirect=True)
def test_real_gateway_allowlist_needs_no_cookie_and_never_changes_certificate(gateway):
    client, host, public, token, cfg, _ = gateway
    ca, leaf = cfg.tls.ca_certificate_path.read_bytes(), cfg.tls.certificate_path.read_bytes()
    assert not client.cookies
    assert client.get("/api/backend/business").json() == {"ok":True}
    status = client.get("/api/backend/auth/status").json()
    assert status["method"] == "allowlist"
    assert status["account_id"] is None
    assert client.post("/api/backend/business", headers={"Origin":"https://evil.example"}).status_code == 403
    login(client, GATEWAY_ACCOUNT_ID, public, token)
    assert cfg.tls.ca_certificate_path.read_bytes() == ca
    assert cfg.tls.certificate_path.read_bytes() == leaf


@pytest.mark.parametrize("gateway", ["password"], indirect=True)
def test_real_gateway_uses_imported_password_hash_with_identical_cookie_policy(gateway):
    client,host,public,password,cfg,_=gateway
    assert password not in cfg.access.credentials_file.read_text()
    rejected=client.post("/api/backend/auth/login",headers={"Origin":public},json={"id":GATEWAY_ACCOUNT_ID,"password":"incorrect"})
    assert rejected.status_code==401
    response=client.post("/api/backend/auth/login",headers={"Origin":public},json={"id":GATEWAY_ACCOUNT_ID,"password":password})
    assert response.status_code==200,response.text
    assert "HttpOnly" in response.headers["set-cookie"] and "Secure" in response.headers["set-cookie"]
    assert client.get("/api/backend/business").json()=={"ok":True}


@pytest.mark.parametrize("gateway", ["password_book"], indirect=True)
def test_real_gateway_setup_and_edited_password_book_need_no_canonical_store(gateway):
    client, host, public, password, cfg, runtime = gateway
    assert cfg.access.credential_source == "password_book"
    assert not cfg.access.credentials_file.exists()
    assert cfg.access.password_book_file.stat().st_mode & 0o777 == 0o600
    assert client.get("/api/backend/business").status_code == 401
    rejected = client.post("/api/backend/auth/login", headers={"Origin": public},
                           json={"id": GATEWAY_ACCOUNT_ID, "password": "incorrect"})
    assert rejected.status_code == 401
    response = client.post("/api/backend/auth/login", headers={"Origin": public},
                           json={"id": GATEWAY_ACCOUNT_ID, "password": password})
    assert response.status_code == 200, response.text
    cookie = response.headers["set-cookie"]
    assert "HttpOnly" in cookie and "Secure" in cookie
    assert client.get("/api/backend/business").json() == {"ok": True}
    assert client.post("/api/backend/auth/logout", headers={"Origin": public}).status_code == 200
    assert client.get("/api/backend/business").status_code == 401
    assert not cfg.access.credentials_file.exists()


@pytest.mark.parametrize("gateway", ["local_admin"], indirect=True)
def test_real_gateway_local_admin_default_allows_ingress_and_loopback_without_cookie(gateway):
    client, host, public, _, cfg, _ = gateway
    assert cfg.access.local_admin_bypass is True
    assert not cfg.access.bypass_ips
    assert not client.cookies
    status = client.get("/api/backend/auth/status")
    assert status.status_code == 200
    assert status.json()["authenticated"] is True
    assert status.json()["method"] == "allowlist"
    assert status.json()["account_id"] is None
    assert status.json()["client_ip"] == host
    assert client.get("/api/backend/business").json() == {"ok": True}
    assert not client.cookies
    assert client.post("/api/backend/business", headers={"Origin":"https://evil.example"}).status_code == 403
    transport = httpx.HTTPTransport(local_address="127.0.0.1",
        verify=ssl.create_default_context(cafile=str(cfg.tls.ca_certificate_path)))
    with httpx.Client(transport=transport, trust_env=False) as local:
        status = local.get(public + "/api/backend/auth/status",
                           headers={"X-LLM-Client-IP":"192.168.200.200", "X-Forwarded-For":"192.168.200.200"})
        assert status.status_code == 200
        assert status.json()["authenticated"] is True
        assert status.json()["method"] == "allowlist"
        assert status.json()["account_id"] is None
        assert status.json()["client_ip"] == "127.0.0.1"
        assert local.get(public + "/api/backend/business").json() == {"ok": True}
        assert not local.cookies


@pytest.mark.parametrize("gateway", ["password_book"], indirect=True)
def test_real_gateway_plain_http_on_tls_port_redirects_without_executing_api(gateway):
    client, host, public, password, cfg, _ = gateway
    plain_url = public.replace("https://", "http://")
    path = "/vision?source=android&name=qwen%203&nested=%2Fvision"
    with httpx.Client(base_url=plain_url, trust_env=False, follow_redirects=False, timeout=5) as plain:
        for method in ("GET", "HEAD"):
            response = plain.request(method, path)
            assert response.status_code == 308
            assert response.headers["location"] == public + path
            if method == "HEAD":
                assert not response.content
        # An attacker-controlled Host must never enter the redirect authority;
        # @http_to_https rejects unapproved Hosts with 444.
        with pytest.raises(httpx.RemoteProtocolError):
            plain.get(path, headers={"Host": "untrusted.example:8443"})
        # Non-LAN plain HTTP clients must be rejected with 403 rather than redirected.
        outside_plain_transport = httpx.HTTPTransport(local_address="127.0.0.1")
        with httpx.Client(
            transport=outside_plain_transport,
            trust_env=False,
            follow_redirects=False,
            timeout=5,
        ) as outside_plain:
            outside_resp = outside_plain.get(plain_url + path)
            assert outside_resp.status_code == 403
            assert "location" not in outside_resp.headers
        response = plain.post("/api/backend/auth/login", headers={"Origin":public},
                              json={"id":GATEWAY_ACCOUNT_ID, "password":password})
        assert response.status_code == 308
        assert response.headers["location"] == public + "/api/backend/auth/login"
        assert "set-cookie" not in response.headers
        assert client.get("/api/backend/business").status_code == 401
        response = client.post("/api/backend/auth/login", headers={"Origin":public},
                               json={"id":GATEWAY_ACCOUNT_ID, "password":password})
        assert response.status_code == 200, response.text
        assert client.get("/api/backend/side-effects").json() == {"count":0}
        cookie = "; ".join(f"{name}={value}" for name,value in client.cookies.items())
        response = plain.post("/api/backend/side-effects", content=b"must not execute over HTTP",
                              headers={"Origin":public, "Cookie":cookie})
        assert response.status_code == 308
        assert response.headers["location"] == public + "/api/backend/side-effects"
        assert "set-cookie" not in response.headers
        assert client.get("/api/backend/side-effects").json() == {"count":0}
        assert client.post("/api/backend/side-effects", headers={"Origin":public}).json() == {"count":1}
        assert client.post("/api/backend/side-effects", headers={"Origin":"https://evil.example"}).status_code == 403
        assert client.get("/api/backend/side-effects").json() == {"count":1}


@pytest.mark.parametrize("gateway", ["slow_asset"], indirect=True)
def test_real_gateway_slow_large_ui_asset_uses_private_response_temp(gateway):
    client, _, _, _, cfg, _ = gateway
    payload = bytearray()
    with client.stream("GET", "/buffered-test-asset.png") as response:
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/png"
        assert int(response.headers["content-length"]) == len(BUFFERED_ASSET) > 1024*1024
        try:
            for chunk in response.iter_bytes():
                payload.extend(chunk)
        except httpx.RemoteProtocolError:
            pytest.fail(f"UI response truncated after {len(payload)} of {len(BUFFERED_ASSET)} bytes")
    assert len(payload) == len(BUFFERED_ASSET)
    assert hashlib.sha256(payload).digest() == hashlib.sha256(BUFFERED_ASSET).digest()
    temporary_root = cfg.tls.certificate_path.parent
    private_temp = temporary_root / "nginx/proxy"
    assert private_temp.is_dir()
    assert private_temp.stat().st_mode & 0o777 == 0o700
    assert (temporary_root / "proxy_temp").stat().st_mode & 0o777 == 0o500
    log = (temporary_root / "nginx.log").read_text()
    assert "buffered to a temporary file" in log  # Prove the spill path was exercised.
    assert str(private_temp) in log
    assert "Permission denied" not in log


@pytest.mark.parametrize("gateway", ["password_book"], indirect=True)
def test_real_gateway_custom_account_login_is_independent_of_observed_client_ip(gateway):
    client, host, public, password, cfg, _ = gateway
    assert GATEWAY_ACCOUNT_ID != host
    assert cfg.access.bypass_ips == ()
    assert cfg.access.local_admin_bypass is False
    assert not cfg.access.credentials_file.exists()
    assert not client.cookies
    status = client.get("/api/backend/auth/status")
    assert status.status_code == 200
    assert status.json()["client_ip"] == host
    assert status.json()["account_id"] is None
    assert status.json()["authenticated"] is False
    assert client.get("/api/backend/business").status_code == 401
    wrong_account = client.post("/api/backend/auth/login", headers={"Origin":public},
                                json={"id":UNKNOWN_GATEWAY_ACCOUNT_ID, "password":password})
    wrong_password = client.post("/api/backend/auth/login", headers={"Origin":public},
                                 json={"id":GATEWAY_ACCOUNT_ID, "password":"incorrect"})
    assert wrong_account.status_code == wrong_password.status_code == 401
    assert wrong_account.json() == wrong_password.json()
    assert not client.cookies
    assert client.get("/api/backend/business").status_code == 401
    # Custom spelling, including whitespace and emoji, is retained exactly.
    response = client.post("/api/backend/auth/login", headers={"Origin":public},
                           json={"id":GATEWAY_ACCOUNT_ID, "password":password})
    assert response.status_code == 200, response.text
    assert "Secure" in response.headers["set-cookie"] and "HttpOnly" in response.headers["set-cookie"]
    status = client.get("/api/backend/auth/status")
    assert status.json()["authenticated"] is True
    assert status.json()["method"] == "token"
    assert status.json()["account_id"] == GATEWAY_ACCOUNT_ID
    assert status.json()["client_ip"] == host
    assert password not in status.text
    assert client.get("/api/backend/business").json() == {"ok":True}
    assert client.post("/api/backend/auth/logout", headers={"Origin":public}).status_code == 200
    assert client.get("/api/backend/auth/status").json()["account_id"] is None
    assert client.get("/api/backend/business").status_code == 401
