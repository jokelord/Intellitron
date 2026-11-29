from access_security_account_ids import ACCOUNT_ID
from pathlib import Path
import subprocess

import pytest
import yaml


def deployment_fixture(tmp_path):
    root = Path(__file__).resolve().parents[1]
    security = yaml.safe_load((root / "config/config-security.yaml").read_text())
    (tmp_path / "security.yaml").write_text(yaml.safe_dump(security))
    documents = {
        "server": {"server": {"host": "127.0.0.1", "port": 18090, "workers": 1}, "frontend": {"host": "127.0.0.1", "dev_port": 13000, "api_base_url": "/api/backend"}, "ocr": {"host": "127.0.0.1", "port": 18118, "base_url": "http://127.0.0.1:18118"}},
        "infer": {"sglang": {"host": "127.0.0.1", "port": 13001}, "vllm": {"host": "127.0.0.1", "port": 18000}, "container": {"api_url": "http://127.0.0.1:18000/v1"}},
        "asr": {"sglang": {"host": "127.0.0.1", "port": 13003}, "transport": {"public_websocket_url": None}},
        "vision": {"limits": {"max_request_body_mib": 136}},
    }
    overall = {"security": "security.yaml"}
    for name, content in documents.items():
        (tmp_path / f"{name}.yaml").write_text(yaml.safe_dump(content))
        overall[name] = f"{name}.yaml"
    path = tmp_path / "overall.yaml"
    path.write_text(yaml.safe_dump(overall))
    from backend.security.config import load_security_config
    return load_security_config(path, tmp_path), path


def test_preflight_uses_selected_configuration_ports(tmp_path):
    from backend.security.deployment import effective_deployment
    cfg, overall = deployment_fixture(tmp_path)
    result = effective_deployment(cfg, overall_path=overall, project_root=tmp_path, environ={})
    assert result.backend_port == 18090
    assert result.frontend_port == 13000
    assert result.vision_body_bytes == 142606336


@pytest.mark.parametrize("section", ["server", "frontend"])
def test_preflight_rejects_upstream_address_that_renderer_cannot_reach(tmp_path, section):
    from backend.security.deployment import effective_deployment
    cfg, overall = deployment_fixture(tmp_path)
    path = tmp_path / "server.yaml"
    document = yaml.safe_load(path.read_text())
    document[section]["host"] = "127.0.0.2"
    path.write_text(yaml.safe_dump(document))
    with pytest.raises(ValueError):
        effective_deployment(cfg, overall_path=overall, project_root=tmp_path, environ={})


@pytest.mark.parametrize("key,value", [
    ("BACKEND_HOST_OVERRIDE", "0.0.0.0"), ("BACKEND_WORKERS_OVERRIDE", "2"),
    ("FRONTEND_API_BASE_URL_OVERRIDE", "http://example.com"),
    ("NEXT_PUBLIC_API_BASE_URL", "http://127.0.0.1:8090"),
    ("SGLANG_API_URL", "http://192.168.1.88:30000/v1"),
    ("OCR_HOST", "::"), ("VLLM_API_URL", "http://example.com/v1"),
])
def test_preflight_rejects_effective_unsafe_override(tmp_path, key, value):
    from backend.security.deployment import effective_deployment
    cfg, overall = deployment_fixture(tmp_path)
    with pytest.raises(ValueError):
        effective_deployment(cfg, overall_path=overall, project_root=tmp_path, environ={key: value})


@pytest.mark.parametrize("arguments", [
    ["--host", "0.0.0.0", "--no-proxy-headers"],
    ["--host=::", "--no-proxy-headers"],
    ["--host", "127.0.0.2", "--no-proxy-headers"],
    ["--host", "127.0.0.1", "--workers", "2", "--no-proxy-headers"],
    ["--host", "127.0.0.1"],
    ["--host", "127.0.0.1", "--proxy-headers", "--no-proxy-headers"],
    ["--host", "127.0.0.1", "--port", "19999", "--no-proxy-headers"],
])
def test_direct_uvicorn_cli_cannot_override_deployment_boundary(tmp_path, arguments):
    from backend.security.deployment import validate_effective_deployment
    cfg, overall = deployment_fixture(tmp_path)
    with pytest.raises(ValueError):
        validate_effective_deployment(cfg, overall_path=overall, project_root=tmp_path,
            environ={}, argv=["uvicorn", "backend.main:app", "--port", "18090", *arguments])


def test_direct_uvicorn_defaults_cannot_silently_change_checked_upstream_port(tmp_path):
    from backend.security.deployment import validate_effective_deployment
    cfg, overall = deployment_fixture(tmp_path)
    with pytest.raises(ValueError):
        validate_effective_deployment(cfg, overall_path=overall, project_root=tmp_path,
            environ={}, argv=["uvicorn", "backend.main:app", "--no-proxy-headers"])


def test_rendered_nginx_config_is_accepted_by_real_nginx(tmp_path):
    from ipaddress import ip_address
    import os
    import shutil
    import socket
    from backend.security.config import SecurityConfig
    from backend.security.deployment import render_nginx_config
    from backend.security.tls import init_ca, issue_server
    cfg, _ = deployment_fixture(tmp_path)
    # Some Nginx builds bind during -t, so the illustrative checked-in ingress
    # must be replaced only in this temporary policy by an existing LAN address.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(("192.168.1.1", 9))  # Route lookup only; sends no datagram.
        host = probe.getsockname()[0]
    assert ip_address(host).is_private and not ip_address(host).is_loopback
    with socket.socket() as probe:
        probe.bind((host, 0))
        port = probe.getsockname()[1]
    raw = cfg.model_dump()
    raw["network"] = dict(ingress_ipv4=host, ingress_port=port, allowed_lan_cidrs=[host+"/32"],
                          allowed_hosts=[f"{host}:{port}"], allowed_origins=[f"https://{host}:{port}"])
    raw["access"]["bypass_ips"] = []
    raw["tls"]["subject_alt_names"] = [host]
    cfg = SecurityConfig.model_validate(raw)
    init_ca(cfg)
    issue_server(cfg)
    binary = os.environ.get("NGINX_BINARY") or shutil.which("nginx")
    if not binary:
        pytest.skip("real Nginx unavailable; not a gateway verification")
    content = render_nginx_config(cfg, gateway_key="a" * 43, backend_port=18090, frontend_port=13000,
                                  runtime_directory=tmp_path / "nginx")
    path = tmp_path / "nginx.conf"
    path.write_text(content)
    result = subprocess.run([binary, "-t", "-c", str(path), "-p", str(tmp_path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("environment,cli_workers,accepted", [
    ({"UVICORN_WORKERS": "2"}, None, False),
    ({"WEB_CONCURRENCY": "2"}, None, False),
    ({"UVICORN_WORKERS": "2", "WEB_CONCURRENCY": "1"}, None, False),
    ({"UVICORN_WORKERS": "1", "WEB_CONCURRENCY": "2"}, None, True),
    ({"UVICORN_WORKERS": "2", "WEB_CONCURRENCY": "2"}, "1", True),
    ({"UVICORN_WORKERS": "invalid", "WEB_CONCURRENCY": "invalid"}, "1", True),
    ({"UVICORN_WORKERS": "1"}, "2", False),
])
def test_direct_uvicorn_uses_effective_worker_precedence(tmp_path, environment, cli_workers, accepted):
    from backend.security.deployment import validate_effective_deployment
    cfg, overall = deployment_fixture(tmp_path)
    argv = ["uvicorn", "backend.main:app", "--port", "18090", "--no-proxy-headers"]
    if cli_workers is not None:
        argv += ["--workers", cli_workers]
    def check():
        validate_effective_deployment(cfg, overall_path=overall, project_root=tmp_path,
                                      environ=environment, argv=argv)
    if accepted:
        check()
    else:
        with pytest.raises(ValueError, match="worker"):
            check()


@pytest.mark.asyncio
async def test_lifespan_checks_uvicorn_env_worker_count_before_services(monkeypatch):
    import backend.main as main
    from fastapi import FastAPI
    from test_access_security_sessions import runtime
    obj, _ = runtime()
    app = FastAPI()
    app.state.access_security_runtime = obj
    monkeypatch.setattr(main.sys, "argv", ["uvicorn", "backend.main:app", "--port", "8090", "--no-proxy-headers"])
    monkeypatch.setenv("UVICORN_WORKERS", "2")
    monkeypatch.setattr(main, "get_llm_service", lambda: pytest.fail("worker rejection must precede services"))
    with pytest.raises(ValueError, match="worker"):
        async with main.lifespan(app):
            pass


@pytest.mark.parametrize("environment", [
    {"UVICORN_WORKERS": "2", "WEB_CONCURRENCY": "2"},
    {"UVICORN_WORKERS": "invalid", "WEB_CONCURRENCY": "invalid"},
])
def test_programmatic_entrypoint_explicit_worker_ignores_cli_environment(environment):
    from backend.security.deployment import effective_backend_workers
    assert effective_backend_workers(1, environ=environment, argv=["backend/main.py"]) == 1


def test_https_default_port_renderer_accepts_both_equivalent_host_authorities(tmp_path):
    from backend.security.deployment import render_nginx_config
    cfg, _ = deployment_fixture(tmp_path)
    raw = cfg.model_dump()
    raw["network"].update(ingress_port=443, allowed_hosts=["192.168.1.88:443"],
                          allowed_origins=["https://192.168.1.88:443"])
    from backend.security.config import SecurityConfig
    cfg = SecurityConfig.model_validate(raw)
    content = render_nginx_config(cfg, gateway_key="g"*43, backend_port=18090,
                                  frontend_port=13000, runtime_directory=tmp_path/"nginx")
    assert '"192.168.1.88" 1;' in content
    assert '"192.168.1.88:443" 1;' in content
    assert '"192.168.1.88:443:443"' not in content


@pytest.mark.parametrize("enabled", [True, False])
def test_renderer_allows_loopback_sources_only_with_local_admin_enabled(tmp_path, enabled):
    from backend.security.config import SecurityConfig
    from backend.security.deployment import render_nginx_config
    cfg, _ = deployment_fixture(tmp_path)
    raw = cfg.model_dump()
    raw["access"]["local_admin_bypass"] = enabled
    cfg = SecurityConfig.model_validate(raw)
    content = render_nginx_config(cfg, gateway_key="g" * 43, backend_port=18090,
                                  frontend_port=13000, runtime_directory=tmp_path / "nginx")
    assert ("allow 127.0.0.0/8;" in content) is enabled
    assert "deny all;" in content
    assert all(f"allow {cidr};" in content for cidr in cfg.network.allowed_lan_cidrs)


@pytest.mark.asyncio
async def test_lifespan_passes_checked_actual_ports_and_local_only_permission_to_runtime(monkeypatch, tmp_path):
    import backend.main as main
    from dataclasses import replace
    from fastapi import FastAPI
    cfg, overall = deployment_fixture(tmp_path)
    monkeypatch.setattr(main, "config", replace(main.config, security=cfg))
    monkeypatch.setattr(main, "PROJECT_ROOT", tmp_path)
    monkeypatch.setenv("CONFIG_OVERALL_PATH", str(overall))
    monkeypatch.delenv("LLM_OVERALL_CONFIG", raising=False)
    monkeypatch.setenv("BACKEND_PORT_OVERRIDE", "18091")
    monkeypatch.setenv("FRONTEND_DEV_PORT_OVERRIDE", "13001")
    monkeypatch.setattr(main.sys, "argv", ["backend/main.py"])
    captured = {}
    class CapturedFactory(Exception): pass
    def factory(cls, config, **kwargs):
        captured.update(kwargs)
        raise CapturedFactory
    monkeypatch.setattr(main.AccessSecurityRuntime, "from_config", classmethod(factory))
    with pytest.raises(CapturedFactory):
        async with main.lifespan(FastAPI()):
            pass
    assert captured == {"local_frontend_port":13001, "local_backend_port":18091, "allow_local_only":True}


def test_config_reports_runtime_backend_port_for_local_websocket(monkeypatch):
    import backend.main as main
    from fastapi.testclient import TestClient
    from test_access_security_sessions import runtime
    from test_access_security_http import HEADERS, ORIGIN
    obj, _ = runtime()
    monkeypatch.setattr(obj, "local_backend_port", 18091, raising=False)
    monkeypatch.setattr(main.app.state, "access_security_runtime", obj, raising=False)
    monkeypatch.setattr(main, "reload_config", lambda: main.config)
    client = TestClient(main.app, base_url="https://192.168.1.88:8443", client=("127.0.0.1", 1234))
    response = client.post("/auth/login", headers={**HEADERS, **ORIGIN}, json={"id":ACCOUNT_ID, "token":"valid-token"})
    assert response.status_code == 200
    response = client.get("/config", headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["server"]["port"] == 18091


@pytest.mark.asyncio
async def test_lifespan_reaches_services_in_explicit_local_only_mode_without_web_files(monkeypatch, tmp_path, caplog):
    import logging
    import backend.main as main
    from dataclasses import replace
    from fastapi import FastAPI
    cfg, overall = deployment_fixture(tmp_path)
    monkeypatch.setattr(main, "config", replace(main.config, security=cfg))
    monkeypatch.setattr(main, "PROJECT_ROOT", tmp_path)
    monkeypatch.setenv("CONFIG_OVERALL_PATH", str(overall))
    monkeypatch.delenv("LLM_OVERALL_CONFIG", raising=False)
    monkeypatch.setattr(main.sys, "argv", ["backend/main.py"])
    app = FastAPI()
    class ServicesReached(Exception): pass
    def service(): raise ServicesReached
    monkeypatch.setattr(main, "get_llm_service", service)
    with caplog.at_level(logging.WARNING):
        with pytest.raises(ServicesReached):
            async with main.lifespan(app):
                pass
    assert app.state.access_security_runtime.gateway_ready is False
    assert app.state.access_security_runtime.local_frontend_port == 13000
    assert app.state.access_security_runtime.local_backend_port == 18090
    assert "only validated local access" in caplog.text
    assert not cfg.access.password_book_file.exists()
    assert not cfg.gateway.shared_secret_file.exists()
    assert not cfg.tls.private_key_path.exists()


@pytest.mark.parametrize("port,target", [(443,"https://192.168.1.88"), (8443,"https://192.168.1.88:8443")])
def test_plain_http_redirect_uses_fixed_configured_https_authority(tmp_path, port, target):
    from backend.security.config import SecurityConfig
    from backend.security.deployment import render_nginx_config
    cfg, _ = deployment_fixture(tmp_path)
    raw = cfg.model_dump()
    raw["network"].update(
        ingress_ipv4="192.168.1.88",
        ingress_port=port,
        allowed_lan_cidrs=["192.168.1.0/24"],
        allowed_hosts=[f"192.168.1.88:{port}"],
        allowed_origins=[f"https://192.168.1.88:{port}"],
    )
    raw["access"]["bypass_ips"] = []
    cfg = SecurityConfig.model_validate(raw)
    content = render_nginx_config(cfg, gateway_key="g"*43, backend_port=18090,
                                  frontend_port=13000, runtime_directory=tmp_path/"nginx")
    assert "error_page 497 = @http_to_https;" in content
    assert "location @http_to_https {" in content
    assert "if ($llm_allowed_lan = 0) { return 403; }" in content
    assert f"return 308 {target}$request_uri;" in content
    assert "https://$host" not in content
    assert "proxy_request_buffering off;" in content
    assert "add_header X-Content-Type-Options nosniff always;" in content
    assert "add_header Referrer-Policy no-referrer always;" in content


@pytest.mark.parametrize(
    "arguments,environ",
    [
        (["--host", "127.0.0.1", "--no-proxy-headers", "--uds=/tmp/uvicorn.sock"], {}),
        (["--host", "127.0.0.1", "--no-proxy-headers", "--fd=3"], {}),
        (["--host", "127.0.0.1", "--no-proxy-headers"], {"UVICORN_UDS": "/tmp/uvicorn.sock"}),
        (["--host", "127.0.0.1", "--no-proxy-headers"], {"UVICORN_FD": "3"}),
        (["--host", "127.0.0.1", "--no-proxy-headers"], {"UVICORN_RELOAD": "true"}),
    ],
)
def test_direct_uvicorn_rejects_listener_equals_flags_and_env_overrides(
    tmp_path, arguments, environ
):
    from backend.security.deployment import validate_effective_deployment

    cfg, overall = deployment_fixture(tmp_path)
    with pytest.raises(ValueError, match="Unsupported Uvicorn"):
        validate_effective_deployment(
            cfg,
            overall_path=overall,
            project_root=tmp_path,
            environ=environ,
            argv=["uvicorn", "backend.main:app", "--port", "18090", *arguments],
        )


def test_searxng_docker_compose_defaults_host_binding_to_loopback():
    compose_path = Path(__file__).resolve().parents[1] / "deploy/searxng/docker-compose.yml"
    compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    ports = compose["services"]["core"]["ports"]
    assert any("${SEARXNG_HOST:-127.0.0.1}:" in str(entry) for entry in ports)
