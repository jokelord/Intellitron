"""Catch accidental CA rotation, mismatched keys, and unenforced edge identity."""
from pathlib import Path
from types import SimpleNamespace

import pytest


def tls_config(tmp_path: Path):
    return SimpleNamespace(
        tls=SimpleNamespace(enabled=True, subject_alt_names=["192.168.1.88"],
            ca_certificate_path=tmp_path / "ca.crt", certificate_path=tmp_path / "server.crt",
            private_key_path=tmp_path / "server.key"),
        network=SimpleNamespace(ingress_ipv4="192.168.1.88"),
    )


def test_leaf_renewal_preserves_trusted_ca(tmp_path):
    from backend.security.tls import init_ca, issue_server, renew_server, validate_runtime_tls
    cfg = tls_config(tmp_path)
    init_ca(cfg)
    original_ca = cfg.tls.ca_certificate_path.read_bytes()
    issue_server(cfg)
    original_leaf = cfg.tls.certificate_path.read_bytes()
    renew_server(cfg)
    validate_runtime_tls(cfg)
    assert cfg.tls.ca_certificate_path.read_bytes() == original_ca
    assert cfg.tls.certificate_path.read_bytes() != original_leaf
    assert cfg.tls.private_key_path.stat().st_mode & 0o777 == 0o600


def test_init_never_overwrites_existing_ca(tmp_path):
    from backend.security.tls import init_ca
    cfg = tls_config(tmp_path)
    init_ca(cfg)
    original_ca = cfg.tls.ca_certificate_path.read_bytes()
    with pytest.raises(ValueError, match="already"):
        init_ca(cfg)
    assert cfg.tls.ca_certificate_path.read_bytes() == original_ca


def test_runtime_rejects_wrong_identity_and_private_key(tmp_path):
    from backend.security.tls import init_ca, issue_server, validate_runtime_tls
    cfg = tls_config(tmp_path)
    init_ca(cfg)
    issue_server(cfg)
    cfg.tls.subject_alt_names = ["192.168.1.54"]
    with pytest.raises(ValueError, match="SAN"):
        validate_runtime_tls(cfg)
    cfg.tls.subject_alt_names = ["192.168.1.88"]
    cfg.tls.private_key_path.write_text("invalid private key")
    with pytest.raises(ValueError, match="key"):
        validate_runtime_tls(cfg)


def test_runtime_rejects_untrusted_ca_and_readable_private_key(tmp_path):
    from backend.security.tls import init_ca, issue_server, validate_runtime_tls
    cfg = tls_config(tmp_path)
    init_ca(cfg)
    issue_server(cfg)
    cfg.tls.private_key_path.chmod(0o644)
    with pytest.raises(ValueError, match="permission"):
        validate_runtime_tls(cfg)
    cfg.tls.private_key_path.chmod(0o600)
    other = tls_config(tmp_path / "other")
    init_ca(other)
    cfg.tls.ca_certificate_path.write_bytes(other.tls.ca_certificate_path.read_bytes())
    with pytest.raises(ValueError, match="CA"):
        validate_runtime_tls(cfg)


def test_explicit_ca_rotation_changes_ca_and_invalidates_old_leaf(tmp_path):
    from backend.security.tls import init_ca, issue_server, rotate_ca, validate_runtime_tls
    cfg = tls_config(tmp_path)
    init_ca(cfg)
    issue_server(cfg)
    old_ca = cfg.tls.ca_certificate_path.read_bytes()
    rotate_ca(cfg)
    assert cfg.tls.ca_certificate_path.read_bytes() != old_ca
    with pytest.raises(ValueError, match="CA"):
        validate_runtime_tls(cfg)


def test_configured_ca_is_exclusive_of_platform_trust(tmp_path, monkeypatch):
    import subprocess
    from backend.security.tls import init_ca, issue_server, validate_runtime_tls
    cfg = tls_config(tmp_path)
    init_ca(cfg)
    issue_server(cfg)
    trusted = tmp_path / "trusted.crt"
    trusted.write_bytes(cfg.tls.ca_certificate_path.read_bytes())
    trust_dir = tmp_path / "platform"
    trust_dir.mkdir()
    subject_hash = subprocess.check_output(["openssl", "x509", "-in", str(trusted), "-hash", "-noout"], text=True).strip()
    (trust_dir / (subject_hash + ".0")).symlink_to(trusted)
    monkeypatch.setenv("SSL_CERT_DIR", str(trust_dir))
    other = tls_config(tmp_path / "other")
    init_ca(other)
    cfg.tls.ca_certificate_path.write_bytes(other.tls.ca_certificate_path.read_bytes())
    with pytest.raises(ValueError, match="CA"):
        validate_runtime_tls(cfg)


def test_openssl_timeout_is_controlled_without_private_command_or_output(monkeypatch):
    import subprocess
    import backend.security.tls as tls
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(['openssl', 'PRIVATE_COMMAND_SENTINEL'], 30,
                                        output=b'PRIVATE_STDOUT_SENTINEL', stderr=b'PRIVATE_STDERR_SENTINEL')
    monkeypatch.setattr(tls.subprocess, 'run', timeout)
    with pytest.raises(ValueError) as error:
        tls._openssl('PRIVATE_ARGUMENT_SENTINEL')
    assert str(error.value) == 'OpenSSL TLS operation timed out'
    assert error.value.__suppress_context__
    assert not any(value in str(error.value) for value in ('PRIVATE', 'stdout', 'stderr'))


def test_san_identity_change_explains_explicit_leaf_renewal_without_ca_rotation(tmp_path):
    from backend.security.tls import init_ca, issue_server, validate_runtime_tls
    cfg = tls_config(tmp_path)
    init_ca(cfg)
    issue_server(cfg)
    materials = {path: path.read_bytes() for path in (
        cfg.tls.ca_certificate_path, cfg.tls.certificate_path, cfg.tls.private_key_path,
    )}
    cfg.network.ingress_ipv4 = '192.168.1.89'
    cfg.tls.subject_alt_names = ['192.168.1.89']
    with pytest.raises(ValueError) as error:
        validate_runtime_tls(cfg)
    message = str(error.value)
    assert 'SAN must exactly match configured edge identities' in message
    assert 'intentional server identity changes' in message
    assert 'scripts/security_admin.py renew-server' in message
    assert 'restart the gateway' in message
    assert 'do not rotate the CA' in message
    assert all(path.read_bytes() == original for path, original in materials.items())
