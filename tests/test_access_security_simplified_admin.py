"""The recommended flow uses one editable book and one idempotent setup."""
from access_security_account_ids import ACCOUNT_ID
import hashlib
from pathlib import Path

import pytest
import yaml

from backend.security.config import load_credentials, load_security_config
from backend.security.passwords import verify_password
from backend.security.policy import valid_host, valid_origin
from backend.security.sessions import AccessDenied, AccessSecurityRuntime
from test_access_security_admin import command
from test_access_security_config import security_data, write_config
from test_access_security_deployment import deployment_fixture


def book_config(tmp_path):
    data = security_data()
    data['access']['credential_source'] = 'password_book'
    return load_security_config(write_config(tmp_path, data), tmp_path)


def write_book(cfg, users):
    cfg.access.password_book_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    cfg.access.password_book_file.write_text(yaml.safe_dump({'users': users}))
    cfg.access.password_book_file.chmod(0o600)


def test_book_mode_uses_read_only_memory_hashes_and_restart_snapshot(tmp_path):
    cfg = book_config(tmp_path)
    write_book(cfg, [{'id': ACCOUNT_ID, 'password': 'first-password'}])
    # An unrelated old store never becomes an implicit fallback or merge.
    cfg.access.credentials_file.write_text('credentials: [{ip: "8daee8fa-3228-4e4d-8b46-61c78be766bb", token_sha256: "' + 'a'*64 + '"}]')
    cfg.access.credentials_file.chmod(0o600)
    before = {p: p.read_bytes() for p in cfg.access.password_book_file.parent.iterdir()}
    credentials = load_credentials(cfg)
    assert {p: p.read_bytes() for p in cfg.access.password_book_file.parent.iterdir()} == before
    assert set(credentials) == {ACCOUNT_ID}
    assert verify_password('first-password', credentials[ACCOUNT_ID])
    runtime = AccessSecurityRuntime(cfg, credentials=credentials, gateway_secret='g'*43)
    sid = runtime.login('192.168.1.21', ACCOUNT_ID, 'first-password')
    write_book(cfg, [{'id': ACCOUNT_ID, 'password': 'second-password'}])
    fresh = AccessSecurityRuntime(cfg, credentials=load_credentials(cfg), gateway_secret='g'*43)
    assert runtime.admit('192.168.1.21', sid).authenticated
    with pytest.raises(AccessDenied):
        fresh.login('192.168.1.21', ACCOUNT_ID, 'first-password')
    assert fresh.login('192.168.1.21', ACCOUNT_ID, 'second-password')
    write_book(cfg, [])
    assert load_credentials(cfg) == {}
    assert cfg.access.credentials_file.read_bytes() == before[cfg.access.credentials_file]
    assert set(cfg.access.password_book_file.parent.iterdir()) == set(before)
    assert 'first-password' not in repr(runtime.__dict__)
    assert 'second-password' not in repr(fresh.__dict__)


@pytest.mark.parametrize('users', [
    [{'id': ACCOUNT_ID, 'password': 'PRIVATE_SENTINEL', 'extra': True}],
    [{'id': ACCOUNT_ID, 'password': 'PRIVATE_SENTINEL'}]*2,
    [{'id': ' ', 'password': 'PRIVATE_SENTINEL'}],
    [{'id': 'bad\u2028name', 'password': 'PRIVATE_SENTINEL'}],
    [{'id': ACCOUNT_ID, 'password': 123}],
])
def test_runtime_book_schema_is_strict_and_errors_never_echo_secrets(tmp_path, users):
    cfg = book_config(tmp_path)
    write_book(cfg, users)
    with pytest.raises(ValueError) as error:
        load_credentials(cfg)
    assert 'PRIVATE_SENTINEL' not in str(error.value)
    assert str(cfg.access.password_book_file) in str(error.value)
    assert not cfg.access.credentials_file.exists()


def test_book_missing_or_bad_permissions_never_falls_back_to_canonical(tmp_path):
    cfg = book_config(tmp_path)
    with pytest.raises(ValueError) as error:
        load_credentials(cfg)
    assert str(cfg.access.password_book_file) in str(error.value)
    write_book(cfg, [])
    cfg.access.password_book_file.chmod(0o644)
    with pytest.raises(ValueError, match='0600'):
        load_credentials(cfg)


def test_setup_first_run_prints_paths_and_repeat_preserves_every_material(tmp_path):
    cfg, _ = deployment_fixture(tmp_path)
    doc = yaml.safe_load((tmp_path/'security.yaml').read_text())
    doc['security']['access']['credential_source'] = 'password_book'
    (tmp_path/'security.yaml').write_text(yaml.safe_dump(doc))
    cfg = load_security_config(tmp_path/'overall.yaml', tmp_path)
    result = command(tmp_path, 'setup')
    assert result.returncode == 0, result.stderr
    for expected in (str(cfg.access.password_book_file), str(cfg.tls.ca_certificate_path), 'https://192.168.1.88:8443', 'restart'):
        assert expected in result.stdout
    assert not cfg.access.credentials_file.exists()
    paths = [cfg.access.password_book_file, cfg.gateway.shared_secret_file,
             cfg.tls.ca_certificate_path, cfg.tls.ca_certificate_path.with_suffix('.key'),
             cfg.tls.certificate_path, cfg.tls.private_key_path]
    original = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}
    assert yaml.safe_load(cfg.access.password_book_file.read_text()) == {'users': []}
    repeated = command(tmp_path, 'setup')
    assert repeated.returncode == 0, repeated.stderr
    assert {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths} == original
    assert cfg.access.password_book_file.stat().st_mode & 0o777 == 0o600
    assert command(tmp_path, 'preflight').returncode == 0


@pytest.mark.parametrize('case', ['partial-ca', 'partial-leaf', 'invalid-ca', 'invalid-book', 'unsafe-directory'])
def test_setup_does_not_overwrite_or_repair_invalid_existing_material(tmp_path, case):
    cfg, _ = deployment_fixture(tmp_path)
    cfg.access.password_book_file.parent.mkdir(parents=True, mode=0o700)
    cfg.tls.ca_certificate_path.parent.mkdir(parents=True, mode=0o700)
    if case == 'partial-ca':
        cfg.tls.ca_certificate_path.write_text('existing ca')
    elif case == 'partial-leaf':
        cfg.tls.certificate_path.write_text('existing leaf')
    elif case == 'invalid-ca':
        cfg.tls.ca_certificate_path.write_text('invalid ca')
        cfg.tls.ca_certificate_path.with_suffix('.key').write_text('invalid key')
        cfg.tls.ca_certificate_path.with_suffix('.key').chmod(0o600)
    elif case == 'invalid-book':
        cfg.access.password_book_file.write_text('users: [{id: "192.168.1.21", password: "PRIVATE_SENTINEL", extra: true}]')
        cfg.access.password_book_file.chmod(0o600)
    else:
        cfg.access.password_book_file.parent.chmod(0o755)
    before = {path: path.read_bytes() for path in tmp_path.rglob('*') if path.is_file()}
    result = command(tmp_path, 'setup')
    assert result.returncode != 0
    assert 'invalid choice' not in result.stderr
    assert 'PRIVATE_SENTINEL' not in result.stdout + result.stderr
    assert {path: path.read_bytes() for path in before} == before
    assert not cfg.gateway.shared_secret_file.exists()
    if case == 'unsafe-directory':
        assert cfg.access.password_book_file.parent.stat().st_mode & 0o777 == 0o755


@pytest.mark.parametrize('operation', [('import-password-book',), ('issue-token','--ip',ACCOUNT_ID), ('revoke-token','--ip',ACCOUNT_ID)])
def test_legacy_mutations_in_book_mode_fail_with_effective_book_path_and_restart_guidance(tmp_path, operation):
    cfg, _ = deployment_fixture(tmp_path)
    doc = yaml.safe_load((tmp_path/'security.yaml').read_text())
    doc['security']['access']['credential_source'] = 'password_book'
    (tmp_path/'security.yaml').write_text(yaml.safe_dump(doc))
    result = command(tmp_path, *operation)
    assert result.returncode != 0
    assert str(cfg.access.password_book_file) in result.stderr
    assert 'restart' in result.stderr
    assert not cfg.access.credentials_file.exists()


def test_existing_book_initializer_always_reports_actual_path(tmp_path):
    cfg, _ = deployment_fixture(tmp_path)
    for _ in range(2):
        result = command(tmp_path, 'init-password-book')
        assert result.returncode == 0, result.stderr
        assert str(cfg.access.password_book_file) in result.stdout


def test_setup_preserves_existing_users_and_inactive_canonical_store(tmp_path):
    cfg, _ = deployment_fixture(tmp_path)
    write_book(cfg, [{'id': ACCOUNT_ID, 'password': 'PRIVATE_SENTINEL'}])
    cfg.access.credentials_file.write_text('old canonical data remains untouched')
    before = cfg.access.password_book_file.read_bytes(), cfg.access.credentials_file.read_bytes()
    result = command(tmp_path, 'setup')
    assert result.returncode == 0, result.stderr
    assert 'PRIVATE_SENTINEL' not in result.stdout + result.stderr
    assert (cfg.access.password_book_file.read_bytes(), cfg.access.credentials_file.read_bytes()) == before


def test_setup_with_existing_ca_only_issues_leaf_without_rotating_ca(tmp_path):
    from backend.security.tls import init_ca
    cfg, _ = deployment_fixture(tmp_path)
    cfg.access.password_book_file.parent.mkdir(parents=True, mode=0o700)
    init_ca(cfg)
    existing = {path: path.read_bytes() for path in (cfg.tls.ca_certificate_path, cfg.tls.ca_certificate_path.with_suffix('.key'))}
    result = command(tmp_path, 'setup')
    assert result.returncode == 0, result.stderr
    assert {path: path.read_bytes() for path in existing} == existing
    assert cfg.tls.certificate_path.is_file()


def test_preflight_validates_book_without_kdf_and_runtime_derives_once(tmp_path, monkeypatch):
    import backend.security.config as security_config
    cfg, _ = deployment_fixture(tmp_path)
    result = command(tmp_path, 'setup')
    assert result.returncode == 0, result.stderr
    write_book(cfg, [{'id': ACCOUNT_ID, 'password': 'private-test-value'}])
    original = security_config.hash_password
    calls = []
    def observed_hash(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)
    monkeypatch.setattr(security_config, 'hash_password', observed_hash)
    security_config.validate_runtime_config(cfg)
    assert calls == []
    AccessSecurityRuntime.from_config(cfg)
    assert len(calls) == 1


def test_setup_does_not_generate_any_material_for_invalid_deployment(tmp_path):
    cfg, _ = deployment_fixture(tmp_path)
    server_path = tmp_path/'server.yaml'
    data = yaml.safe_load(server_path.read_text())
    data['server']['host'] = '0.0.0.0'
    server_path.write_text(yaml.safe_dump(data))
    result = command(tmp_path, 'setup')
    assert result.returncode != 0
    assert not cfg.access.password_book_file.exists()
    assert not cfg.gateway.shared_secret_file.exists()
    assert not cfg.tls.ca_certificate_path.exists()


def test_unknown_credential_source_is_rejected_and_old_default_remains_canonical(tmp_path):
    cfg = load_security_config(write_config(tmp_path), tmp_path)
    assert cfg.access.credential_source == 'canonical'
    data = security_data()
    data['access']['credential_source'] = 'auto'
    with pytest.raises(ValueError):
        load_security_config(write_config(tmp_path, data), tmp_path)


@pytest.mark.parametrize('configured', ['192.168.1.88', '192.168.1.88:443'])
def test_https_default_port_is_canonical_for_browser_host_and_origin(tmp_path, configured):
    data = security_data()
    data['network'].update(ingress_port=443, allowed_hosts=[configured], allowed_origins=['https://'+configured])
    cfg = load_security_config(write_config(tmp_path, data), tmp_path)
    assert cfg.network.allowed_hosts == ('192.168.1.88',)
    assert cfg.network.allowed_origins == ('https://192.168.1.88',)
    for host in ('192.168.1.88', '192.168.1.88:443'):
        assert valid_host(cfg, host)
        assert valid_origin(cfg, 'https://'+host)
    for bad in ('192.168.1.88:8443', '192.168.1.88.evil', '192.168.1.88:443/', '192.168.1.88:443@evil', '192.168.1.88:443,evil'):
        assert not valid_host(cfg, bad)
        assert not valid_origin(cfg, 'https://'+bad)
    for bad in ('null', 'http://192.168.1.88', 'https://192.168.1.88/', 'https://192.168.1.88?x', 'HTTPS://192.168.1.88'):
        assert not valid_origin(cfg, bad)


@pytest.mark.parametrize(('port', 'authority'), [(443, '192.168.1.88:0443'), (8443, '192.168.1.88:08443')])
def test_noncanonical_port_spelling_is_rejected_in_policy_and_requests(tmp_path, port, authority):
    data = security_data()
    cfg = load_security_config(write_config(tmp_path, data), tmp_path)
    assert not valid_host(cfg, authority)
    assert not valid_origin(cfg, 'https://' + authority)
    ingress = '192.168.1.88' if port == 443 else '192.168.1.88:8443'
    data['network'].update(ingress_port=port, allowed_hosts=[ingress, authority],
                           allowed_origins=['https://'+ingress, 'https://'+authority])
    with pytest.raises(ValueError):
        load_security_config(write_config(tmp_path, data), tmp_path)


def test_setup_and_preflight_accept_custom_book_without_rewriting_or_hashing(tmp_path, monkeypatch):
    from scripts.security_admin import setup
    cfg, _ = deployment_fixture(tmp_path)
    document = yaml.safe_load((tmp_path/'security.yaml').read_text())
    document['security']['access']['credential_source'] = 'password_book'
    (tmp_path/'security.yaml').write_text(yaml.safe_dump(document))
    cfg = load_security_config(tmp_path/'overall.yaml', tmp_path)
    write_book(cfg, [{'id':' 研发 Alice #1 👩‍💻 ', 'password':' exact password '}])
    original = cfg.access.password_book_file.read_bytes()
    def no_hash(*args, **kwargs):
        pytest.fail('Offline setup/preflight must not derive runtime hashes')
    monkeypatch.setattr('backend.security.config.hash_password', no_hash)
    setup(cfg)
    result = command(tmp_path, 'preflight')
    assert result.returncode == 0, result.stderr
    assert cfg.access.password_book_file.read_bytes() == original
    assert not cfg.access.credentials_file.exists()
