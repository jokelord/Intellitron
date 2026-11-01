from access_security_account_ids import ACCOUNT_ID, SECOND_ACCOUNT_ID
import hashlib
import os
from pathlib import Path
import subprocess
import sys

import yaml
import pytest

from test_access_security_deployment import deployment_fixture as _deployment_fixture


def deployment_fixture(tmp_path):
    """These tests exercise explicitly selected canonical compatibility commands."""
    from backend.security.config import load_security_config
    _, overall = _deployment_fixture(tmp_path)
    policy = tmp_path / 'security.yaml'
    document = yaml.safe_load(policy.read_text())
    document['security']['access']['credential_source'] = 'canonical'
    policy.write_text(yaml.safe_dump(document))
    return load_security_config(overall, tmp_path), overall

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/security_admin.py"


def command(tmp_path, *args):
    return subprocess.run([sys.executable, str(SCRIPT), "--overall", str(tmp_path / "overall.yaml"),
                           "--project-root", str(tmp_path), *args], capture_output=True, text=True)


def test_admin_issues_once_and_stores_only_digest_then_revokes(tmp_path):
    cfg, _ = deployment_fixture(tmp_path)
    assert command(tmp_path, "init-private-files").returncode == 0
    result = command(tmp_path, "issue-token", "--ip", ACCOUNT_ID)
    assert result.returncode == 0, result.stderr
    token = result.stdout.strip()
    assert len(token) == 43
    content = cfg.access.credentials_file.read_text()
    assert token not in content
    assert yaml.safe_load(content) == {"credentials": [{"ip": ACCOUNT_ID, "token_sha256": hashlib.sha256(token.encode()).hexdigest()}]}
    assert cfg.access.credentials_file.stat().st_mode & 0o777 == 0o600
    assert cfg.access.credentials_file.parent.stat().st_mode & 0o777 == 0o700
    assert command(tmp_path, "revoke-token", "--ip", ACCOUNT_ID).returncode == 0
    assert yaml.safe_load(cfg.access.credentials_file.read_text()) == {"credentials": []}


def test_admin_does_not_initialize_on_help_or_accept_blank_id(tmp_path):
    cfg, _ = deployment_fixture(tmp_path)
    assert command(tmp_path, "--help").returncode == 0
    assert not cfg.access.credentials_file.exists()
    assert not cfg.gateway.shared_secret_file.exists()
    assert command(tmp_path, "init-private-files").returncode == 0
    secret = cfg.gateway.shared_secret_file.read_bytes()
    assert command(tmp_path, "init-private-files").returncode == 0
    assert cfg.gateway.shared_secret_file.read_bytes() == secret
    assert command(tmp_path, "issue-token", "--ip", " ").returncode != 0


def test_preflight_fails_unprovisioned_and_passes_provisioned(tmp_path):
    cfg, _ = deployment_fixture(tmp_path)
    assert command(tmp_path, "preflight").returncode != 0
    for action in ("init-private-files", "init-ca", "issue-server"):
        result = command(tmp_path, action)
        assert result.returncode == 0, result.stderr
    result = command(tmp_path, "preflight")
    assert result.returncode == 0, result.stderr


def test_cli_without_explicit_overall_uses_checked_environment_selection(tmp_path):
    cfg, overall = deployment_fixture(tmp_path)
    environment = {**os.environ, "CONFIG_OVERALL_PATH": str(overall)}
    environment.pop("LLM_OVERALL_CONFIG", None)
    result = subprocess.run([sys.executable, str(SCRIPT), "--project-root", str(tmp_path), "init-private-files"],
                            capture_output=True, text=True, env=environment)
    assert result.returncode == 0, result.stderr
    assert cfg.access.credentials_file.is_file()
    assert cfg.gateway.shared_secret_file.is_file()


def test_malformed_private_store_never_echoes_sensitive_input(tmp_path):
    cfg, _ = deployment_fixture(tmp_path)
    assert command(tmp_path, "init-private-files").returncode == 0
    sentinel = "PRIVATE_TOKEN_MUST_NEVER_BE_LOGGED"
    cfg.access.credentials_file.write_text(yaml.safe_dump({"credentials":[{"ip":ACCOUNT_ID, "token_sha256":sentinel}]}))
    result = command(tmp_path, "issue-token", "--ip", ACCOUNT_ID)
    assert result.returncode != 0
    assert sentinel not in result.stdout + result.stderr


def test_password_book_import_merges_by_id_and_does_not_create_web_material(tmp_path):
    from backend.security.passwords import verify_password
    cfg, _ = deployment_fixture(tmp_path)
    assert command(tmp_path, "init-password-book").returncode == 0
    assert yaml.safe_load(cfg.access.password_book_file.read_text()) == {"users":[]}
    assert not cfg.access.credentials_file.exists()
    assert not cfg.gateway.shared_secret_file.exists()
    book = {"users":[{"id":ACCOUNT_ID, "password":"short-test-password"}]}
    cfg.access.password_book_file.write_text(yaml.safe_dump(book))
    applied = command(tmp_path, "import-password-book")
    assert applied.returncode == 0, applied.stderr
    rows = yaml.safe_load(cfg.access.credentials_file.read_text())["credentials"]
    assert rows[0]["ip"] == ACCOUNT_ID and "token_sha256" not in rows[0]
    assert verify_password("short-test-password",rows[0]["password_hash"])
    assert "short-test-password" not in cfg.access.credentials_file.read_text()
    assert not cfg.gateway.shared_secret_file.exists() and not cfg.tls.ca_certificate_path.exists()
    assert cfg.access.password_book_file.stat().st_mode & 0o777 == 0o600
    assert command(tmp_path, "issue-token", "--ip", SECOND_ACCOUNT_ID).returncode == 0
    before = yaml.safe_load(cfg.access.credentials_file.read_text())["credentials"]
    other = next(row for row in before if row["ip"]==SECOND_ACCOUNT_ID)
    assert command(tmp_path, "import-password-book").returncode == 0
    after = yaml.safe_load(cfg.access.credentials_file.read_text())["credentials"]
    assert next(row for row in after if row["ip"]==SECOND_ACCOUNT_ID) == other
    cfg.access.password_book_file.write_text("users: []\n")
    assert command(tmp_path, "import-password-book").returncode == 0
    assert len(yaml.safe_load(cfg.access.credentials_file.read_text())["credentials"]) == 2
    assert command(tmp_path, "revoke-token", "--ip", ACCOUNT_ID).returncode == 0
    assert yaml.safe_load(cfg.access.credentials_file.read_text())["credentials"] == [other]


@pytest.mark.parametrize("users", [
    [{"id":ACCOUNT_ID,"password":"PRIVATE_BOOK_SENTINEL","extra":True}],
    [{"id":ACCOUNT_ID,"password":"PRIVATE_BOOK_SENTINEL"}]*2,
    [{"id":" ","password":"PRIVATE_BOOK_SENTINEL"}],
])
def test_invalid_password_book_is_atomic_and_never_echoes_secrets(tmp_path, users):
    cfg,_=deployment_fixture(tmp_path)
    assert command(tmp_path,"init-private-files").returncode==0
    assert command(tmp_path,"init-password-book").returncode==0
    original=cfg.access.credentials_file.read_bytes()
    cfg.access.password_book_file.write_text(yaml.safe_dump({"users":users}))
    result=command(tmp_path,"import-password-book")
    assert result.returncode!=0
    assert "PRIVATE_BOOK_SENTINEL" not in result.stdout+result.stderr
    assert cfg.access.credentials_file.read_bytes()==original


def test_password_book_import_rejects_public_mode_and_supports_private_alternate_file(tmp_path):
    cfg,_=deployment_fixture(tmp_path)
    assert command(tmp_path,"init-password-book").returncode==0
    cfg.access.password_book_file.chmod(0o644)
    assert command(tmp_path,"import-password-book").returncode!=0
    alternate=cfg.access.password_book_file.parent/"alternate.yaml"
    alternate.write_text("users: []\n")
    alternate.chmod(0o600)
    assert command(tmp_path,"import-password-book","--file",str(alternate)).returncode==0


def test_merge_capacity_error_suppresses_private_hashed_rows_and_keeps_store(tmp_path, monkeypatch):
    from pydantic import BaseModel, Field
    from backend.security.config import Credential
    import scripts.security_admin as admin
    cfg,_=deployment_fixture(tmp_path)
    admin.initialize_password_book(cfg)
    cfg.access.password_book_file.write_text("users: [{id: '192.168.1.30', password: 'private-test-value'}]\n")
    cfg.access.credentials_file.write_text("credentials: []\n")
    cfg.access.credentials_file.chmod(0o600)
    original=cfg.access.credentials_file.read_bytes()
    class CapacityReached(BaseModel):
        credentials: list[Credential] = Field(max_length=0)
    monkeypatch.setattr(admin,"CredentialsFile",CapacityReached)
    with pytest.raises(ValueError) as error:
        admin.import_password_book(cfg)
    message=str(error.value)
    assert "suppressed" in message
    assert "password_hash" not in message and "pbkdf2_sha256" not in message
    assert cfg.access.credentials_file.read_bytes()==original
