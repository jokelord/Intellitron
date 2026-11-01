"""Derived public identities must reach the real gateway, admission, and TLS paths."""
from copy import deepcopy
import ssl

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.security.config import load_security_config
from backend.security.deployment import render_nginx_config
from backend.security.middleware import AccessSecurityMiddleware
from backend.security.policy import valid_host, valid_origin
from backend.security.sessions import AccessSecurityRuntime
from backend.security.tls import init_ca, issue_server, renew_server, validate_runtime_tls


def simplified_policy():
    return {
        "network": {"ingress_ipv4": "192.168.1.88", "ingress_port": 8443,
                    "allowed_lan_cidrs": ["192.168.1.0/24"]},
        "access": {"bypass_ips": ["192.168.1.20"], "local_admin_bypass": False,
                   "credentials_file": "private/credentials.yaml"},
        "gateway": {"shared_secret_file": "private/gateway-secret"},
        "sessions": {}, "login": {},
        "tls": {"enabled": True, "ca_certificate_path": "private/tls/ca.crt",
                "certificate_path": "private/tls/server.crt", "private_key_path": "private/tls/server.key"},
    }


def load_simplified_policy(tmp_path, data):
    overall = tmp_path / "overall.yaml"
    overall.write_text("security: security.yaml\n")
    (tmp_path / "security.yaml").write_text(yaml.safe_dump({"security": data}))
    return load_security_config(overall, tmp_path)


def admitted_client(config):
    app = FastAPI()
    app.state.access_security_runtime = AccessSecurityRuntime(config, credentials={}, gateway_secret="g" * 43)
    app.state.effects = 0

    @app.post("/business")
    async def business():
        app.state.effects += 1
        return {"effects": app.state.effects}

    app.add_middleware(AccessSecurityMiddleware)
    authority = config.network.allowed_hosts[0]
    client = TestClient(app, base_url="https://" + authority, client=("127.0.0.1", 12345))
    client.headers.update({"host": authority, "origin": "https://" + authority,
                           "x-llm-client-ip": "192.168.1.20", "x-llm-gateway-key": "g" * 43})
    return app, client


def test_omitted_identities_flow_from_yaml_through_nginx_and_http_admission(tmp_path):
    data = simplified_policy()
    before = deepcopy(data)
    config = load_simplified_policy(tmp_path, data)
    assert data == before
    assert config.network.allowed_hosts == ("192.168.1.88:8443",)
    assert config.network.allowed_origins == ("https://192.168.1.88:8443",)
    assert config.tls.subject_alt_names == ("192.168.1.88",)
    rendered = render_nginx_config(config, gateway_key="g" * 43, backend_port=18090,
                                   frontend_port=13000, runtime_directory=tmp_path / "nginx")
    assert "listen 192.168.1.88:8443 ssl;" in rendered
    assert '"192.168.1.88:8443" 1;' in rendered
    assert "allow 192.168.1.0/24;" in rendered
    assert "@@" not in rendered
    app, client = admitted_client(config)
    assert client.post("/business").json() == {"effects": 1}
    assert client.post("/business", headers={"host": "192.168.1.89:8443"}).status_code == 403
    assert client.post("/business", headers={"origin": "https://192.168.1.89:8443"}).status_code == 403
    assert client.post("/business", headers={"x-llm-client-ip": "192.168.2.20"}).status_code == 403
    assert app.state.effects == 1


def test_ingress_only_change_updates_all_derived_identities_and_rejects_old_authority(tmp_path):
    data = simplified_policy()
    old = load_simplified_policy(tmp_path, data)
    data["network"]["ingress_ipv4"] = "192.168.1.89"
    current = load_simplified_policy(tmp_path, data)
    assert current.network.allowed_hosts == ("192.168.1.89:8443",)
    assert current.network.allowed_origins == ("https://192.168.1.89:8443",)
    assert current.tls.subject_alt_names == ("192.168.1.89",)
    assert current.network.allowed_lan_cidrs == old.network.allowed_lan_cidrs
    assert current.access.bypass_ips == old.access.bypass_ips
    assert valid_host(current, "192.168.1.89:8443")
    assert valid_origin(current, "https://192.168.1.89:8443")
    assert not valid_host(current, "192.168.1.88:8443")
    assert not valid_origin(current, "https://192.168.1.88:8443")
    app, client = admitted_client(current)
    assert client.post("/business").status_code == 200
    assert client.post("/business", headers={"host": "192.168.1.88:8443"}).status_code == 403
    assert client.post("/business", headers={"origin": "https://192.168.1.88:8443"}).status_code == 403
    assert app.state.effects == 1
    rendered = render_nginx_config(current, gateway_key="g" * 43, backend_port=18090,
                                   frontend_port=13000, runtime_directory=tmp_path / "nginx")
    assert "listen 192.168.1.89:8443 ssl;" in rendered
    assert '"192.168.1.89:8443" 1;' in rendered
    assert '"192.168.1.88:8443" 1;' not in rendered
    data["network"]["ingress_ipv4"] = "192.168.2.89"
    with pytest.raises(ValueError, match="allowed LAN"):
        load_simplified_policy(tmp_path, data)


def test_explicit_dns_aliases_derive_origins_and_tls_sans_at_default_https_port(tmp_path):
    data = simplified_policy()
    data["network"].update(ingress_port=443, allowed_hosts=["192.168.1.88:443", "gateway.lan:443"])
    config = load_simplified_policy(tmp_path, data)
    assert config.network.allowed_hosts == ("192.168.1.88", "gateway.lan")
    assert config.network.allowed_origins == ("https://192.168.1.88", "https://gateway.lan")
    assert config.tls.subject_alt_names == ("192.168.1.88", "gateway.lan")
    rendered = render_nginx_config(config, gateway_key="g" * 43, backend_port=18090,
                                   frontend_port=13000, runtime_directory=tmp_path / "nginx")
    for host in ("192.168.1.88", "192.168.1.88:443", "gateway.lan", "gateway.lan:443"):
        assert f'"{host}" 1;' in rendered
    app, client = admitted_client(config)
    assert client.post("/business", headers={"host": "gateway.lan:443", "origin": "https://gateway.lan:443"}).status_code == 200
    assert client.post("/business", headers={"host": "gateway.lan:8443", "origin": "https://gateway.lan:8443"}).status_code == 403
    assert app.state.effects == 1
    init_ca(config)
    issue_server(config)
    validate_runtime_tls(config)


def test_changed_derived_certificate_identity_requires_explicit_renewal_and_keeps_ca(tmp_path):
    from scripts.security_admin import setup
    data = simplified_policy()
    old = load_simplified_policy(tmp_path, data)
    (tmp_path / "private").mkdir(mode=0o700)
    init_ca(old)
    issue_server(old)
    validate_runtime_tls(old)
    ca = old.tls.ca_certificate_path.read_bytes()
    ca_key = old.tls.ca_certificate_path.with_suffix(".key").read_bytes()
    leaf = old.tls.certificate_path.read_bytes()
    leaf_key = old.tls.private_key_path.read_bytes()
    data["network"]["ingress_ipv4"] = "192.168.1.89"
    current = load_simplified_policy(tmp_path, data)
    with pytest.raises(ValueError, match="SAN"):
        validate_runtime_tls(current)
    with pytest.raises(ValueError, match="renew-server"):
        setup(current)
    assert current.tls.ca_certificate_path.read_bytes() == ca
    assert current.tls.ca_certificate_path.with_suffix(".key").read_bytes() == ca_key
    assert current.tls.certificate_path.read_bytes() == leaf
    assert current.tls.private_key_path.read_bytes() == leaf_key
    renew_server(current)
    validate_runtime_tls(current)
    assert current.tls.ca_certificate_path.read_bytes() == ca
    assert current.tls.ca_certificate_path.with_suffix(".key").read_bytes() == ca_key
    assert current.tls.certificate_path.read_bytes() != leaf
    decoded = ssl._ssl._test_decode_cert(str(current.tls.certificate_path))
    assert decoded["subjectAltName"] == (("IP Address", "192.168.1.89"),)
    with pytest.raises(ValueError, match="SAN"):
        validate_runtime_tls(old)
