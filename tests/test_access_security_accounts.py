"""Account identity is independent of real network identity and LAN admission."""
import hashlib

import pytest
import yaml
from access_security_account_ids import ACCOUNT_ID, SECOND_ACCOUNT_ID, UNKNOWN_ACCOUNT_ID

from backend.security.config import load_credentials, load_security_config, SecurityConfig
from backend.security.sessions import AccessSecurityRuntime, AccessDenied
from test_access_security_config import security_data, write_config
from test_access_security_http import app_client, ORIGIN


def book_snapshot(tmp_path, users):
    data = security_data()
    data['access']['credential_source'] = 'password_book'
    cfg = load_security_config(write_config(tmp_path, data), tmp_path)
    cfg.access.password_book_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    cfg.access.password_book_file.write_text(yaml.safe_dump({'users':users}, allow_unicode=False))
    cfg.access.password_book_file.chmod(0o600)
    return cfg, load_credentials(cfg)


@pytest.mark.asyncio
@pytest.mark.parametrize('account', ['alice', 'Alice', '张三', ' 研发 A#1 👩‍💻 ', 'a  b', '192.168.1.66', '::ffff:192.168.1.21', '550e8400-e29b-41d4-a716-446655440000', '{550E8400-E29B-41D4-A716-446655440000}', 'e\u0301', 'é', '\ufeff', '\u200d', '😀'*128])
async def test_book_account_logs_in_from_different_ips_and_cookie_roams_within_lan(tmp_path, account):
    cfg, credentials = book_snapshot(tmp_path, [{'id':account, 'password':' exact password '}])
    runtime = AccessSecurityRuntime(cfg, credentials=credentials, gateway_secret='g'*43)
    sid = await runtime.login_async('192.168.1.21', account, ' exact password ')
    for source in ('192.168.1.21', '192.168.1.22'):
        status = runtime.admit(source, sid).as_status()
        assert status['authenticated'] and status['account_id'] == account
        assert status['client_ip'] == source and status['method'] == 'token'
    assert await runtime.login_async('192.168.1.23', account, ' exact password ')
    for source in ('192.168.2.21', '8.8.8.8'):
        assert not runtime.admit(source, sid).authenticated
    runtime.logout(sid)
    assert not runtime.admit('192.168.1.22', sid).authenticated
    assert runtime.admit('192.168.1.20', sid).as_status()['account_id'] is None


@pytest.mark.parametrize('account', ['', ' ', '\u3000', 'a'*129, '😀'*129, 'a\tb', 'a\nb', 'a\x00b', 'a\x7fb', 'a\x85b', 'a\u2028b', 'a\u2029b', 'a\ud800b', 123, None])
def test_invalid_account_ids_rejected_consistently_without_echo(tmp_path, account):
    from backend.api.auth import LoginBody
    from backend.security.accounts import normalize_account_id
    from backend.security.config import Credential
    for operation in (lambda: book_snapshot(tmp_path, [{'id':account, 'password':'PRIVATE_SENTINEL'}]),
                      lambda: LoginBody.model_validate({'id':account, 'password':'PRIVATE_SENTINEL'}),
                      lambda: Credential.from_value(account, 'a'*64),
                      lambda: normalize_account_id(account)):
        with pytest.raises(ValueError):
            operation()


@pytest.mark.parametrize('password', ['PRIVATE_FIRST', 'PRIVATE_SECOND'])
def test_exact_duplicate_ids_rejected_before_hashing_even_with_same_password(tmp_path, monkeypatch, password):
    from backend.security.config import CredentialsFile
    def no_hash(*args, **kwargs):
        pytest.fail('Duplicate book must be rejected before password hashing')
    monkeypatch.setattr('backend.security.config.hash_password', no_hash)
    with pytest.raises(ValueError) as error:
        book_snapshot(tmp_path, [{'id':'研发 Alice 👩‍💻','password':'PRIVATE_FIRST'}, {'id':'研发 Alice 👩‍💻','password':password}])
    assert 'PRIVATE_FIRST' not in str(error.value) and 'PRIVATE_SECOND' not in str(error.value)
    with pytest.raises(ValueError):
        CredentialsFile.model_validate({'credentials':[{'ip':'Alice','token_sha256':'a'*64}]*2})


@pytest.mark.parametrize(('first', 'second'), [('alice','Alice'), ('alice',' alice'), ('alice','alice '), ('a b','a  b'), ('é','e\u0301'),
    ('550e8400-e29b-41d4-a716-446655440000','550E8400-E29B-41D4-A716-446655440000'),
    ('550e8400-e29b-41d4-a716-446655440000','550e8400e29b41d4a716446655440000')])
def test_distinct_exact_spellings_are_independent_password_records(tmp_path, first, second):
    from backend.api.auth import LoginBody
    from backend.security.accounts import normalize_account_id
    from backend.security.config import Credential
    cfg, credentials = book_snapshot(tmp_path, [{'id':first,'password':'one'}, {'id':second,'password':'two'}])
    assert set(credentials) == {first, second}
    runtime = AccessSecurityRuntime(cfg, credentials=credentials, gateway_secret='g'*43)
    for account, secret in ((first,'one'), (second,'two')):
        assert normalize_account_id(account) == account
        assert LoginBody.model_validate({'id':account,'password':secret}).id == account
        assert Credential.from_value(account, 'a'*64).ip == account
        sid = runtime.login('192.168.1.21', account, secret)
        assert runtime.admit('192.168.1.22', sid).account_id == account
    with pytest.raises(AccessDenied):
        runtime.login('192.168.1.21', first, 'two')


def test_http_account_status_and_cookie_survive_dhcp_but_trust_checks_remain(tmp_path):
    cfg, credentials = book_snapshot(tmp_path, [{'id':ACCOUNT_ID,'password':'account-password'}])
    app, client, _, _ = app_client()
    app.state.access_security_runtime = AccessSecurityRuntime(cfg, credentials=credentials, gateway_secret='g'*43)
    response = client.post('/auth/login', headers=ORIGIN, json={'id':ACCOUNT_ID,'password':'account-password'})
    assert response.status_code == 200, response.text
    assert response.json()['account_id'] == ACCOUNT_ID
    status = client.get('/auth/status', headers={'x-llm-client-ip':'192.168.1.22'})
    assert status.json()['account_id'] == ACCOUNT_ID
    assert status.json()['client_ip'] == '192.168.1.22'
    assert client.get('/business', headers={'x-llm-client-ip':'192.168.1.22'}).status_code == 200
    assert client.get('/business', headers={'x-llm-client-ip':'8.8.8.8'}).status_code == 403
    assert client.get('/business', headers={'x-forwarded-for':'192.168.1.22'}).status_code == 403
    assert client.post('/business', headers={'origin':'https://evil.example'}).status_code == 403
    assert client.post('/auth/logout', headers={**ORIGIN,'x-llm-client-ip':'192.168.1.22'}).status_code == 200
    assert client.get('/business').status_code == 401


def test_source_ip_failure_limits_cannot_be_bypassed_by_switching_account():
    cfg = SecurityConfig.model_validate(security_data())
    runtime = AccessSecurityRuntime(cfg, credentials={ACCOUNT_ID:hashlib.sha256(b'good').hexdigest()}, gateway_secret='g'*43)
    for index in range(5):
        with pytest.raises(AccessDenied) as error:
            runtime.login('192.168.1.21', f'unknown-{index}', 'wrong')
        assert error.value.status_code == 401
    with pytest.raises(AccessDenied) as error:
        runtime.login('192.168.1.21', ACCOUNT_ID, 'good')
    assert error.value.status_code == 429
    assert runtime.login('192.168.1.22', ACCOUNT_ID, 'good')


def test_session_capacity_stays_with_issuing_source_after_ip_roaming():
    data = security_data(); data['sessions'].update(max_per_ip=1, max_total=4)
    runtime = AccessSecurityRuntime(SecurityConfig.model_validate(data),
        credentials={ACCOUNT_ID:hashlib.sha256(b'good').hexdigest()}, gateway_secret='g'*43)
    sid = runtime.login('192.168.1.21', ACCOUNT_ID, 'good')
    assert runtime.admit('192.168.1.22', sid).authenticated
    with pytest.raises(AccessDenied) as error:
        runtime.login('192.168.1.21', ACCOUNT_ID, 'good')
    assert error.value.status_code == 503
    assert runtime.login('192.168.1.22', ACCOUNT_ID, 'good')


def test_custom_identifiers_import_without_corrupting_existing_store(tmp_path):
    from scripts.security_admin import initialize_password_book, import_password_book
    cfg = load_security_config(write_config(tmp_path), tmp_path)
    initialize_password_book(cfg)
    cfg.access.credentials_file.write_text(yaml.safe_dump({'credentials':[{'ip':SECOND_ACCOUNT_ID, 'token_sha256':hashlib.sha256(b'legacy').hexdigest()}]}))
    cfg.access.credentials_file.chmod(0o600)
    cfg.access.password_book_file.write_text(yaml.safe_dump({'users':[{'id':ACCOUNT_ID,'password':'new-password'}]}))
    import_password_book(cfg)
    loaded = load_credentials(cfg)
    assert set(loaded) == {ACCOUNT_ID,SECOND_ACCOUNT_ID}
    runtime = AccessSecurityRuntime(cfg, credentials=loaded, gateway_secret='g'*43)
    assert runtime.login('192.168.1.21', SECOND_ACCOUNT_ID, 'legacy')
    assert runtime.login('192.168.1.22', ACCOUNT_ID, 'new-password')
    assert 'new-password' not in cfg.access.credentials_file.read_text()


def test_custom_snapshot_and_duplicate_canonical_file_validation(tmp_path):
    cfg = load_security_config(write_config(tmp_path), tmp_path)
    digest = hashlib.sha256(b'good').hexdigest()
    account = ' 研发 Alice 👩‍💻 '
    runtime = AccessSecurityRuntime(cfg, credentials={account:digest}, gateway_secret='g'*43)
    sid = runtime.login('192.168.1.21', account, 'good')
    assert runtime.admit('192.168.1.22', sid).account_id == account
    with pytest.raises(AccessDenied):
        runtime.login('192.168.1.21', account.strip(), 'good')
    cfg.access.credentials_file.parent.mkdir(parents=True, mode=0o700)
    cfg.access.credentials_file.write_text(yaml.safe_dump({'credentials':[
        {'ip':account, 'token_sha256':digest}, {'ip':account, 'token_sha256':'b'*64}]}))
    cfg.access.credentials_file.chmod(0o600)
    with pytest.raises(ValueError) as error:
        load_credentials(cfg)
    assert str(cfg.access.credentials_file) in str(error.value)
    assert 'UUID' not in str(error.value) and account not in str(error.value)


@pytest.mark.parametrize('account', ['192.168.1.66', '::ffff:192.168.1.21', '550E8400-E29B-41D4-A716-446655440000'])
def test_ip_and_uuid_shaped_ids_are_ordinary_exact_strings(tmp_path, account):
    cfg, credentials = book_snapshot(tmp_path, [{'id':account, 'password':'PRIVATE_SENTINEL'}])
    assert set(credentials) == {account}
    cfg = load_security_config(write_config(tmp_path), tmp_path)
    cfg.access.credentials_file.write_text(yaml.safe_dump({'credentials':[{'ip':account,'token_sha256':'a'*64}]}))
    cfg.access.credentials_file.chmod(0o600)
    assert load_credentials(cfg) == {account:'a'*64}


def test_existing_token_commands_preserve_custom_id_exactly(tmp_path):
    from test_access_security_admin import command, deployment_fixture
    cfg, _ = deployment_fixture(tmp_path)
    account = ' 研发 Alice 👩‍💻 '
    assert command(tmp_path, 'init-private-files').returncode == 0
    issued = command(tmp_path, 'issue-token', '--id', account)
    assert issued.returncode == 0, issued.stderr
    assert yaml.safe_load(cfg.access.credentials_file.read_text())['credentials'][0]['ip'] == account
    assert command(tmp_path, 'revoke-token', '--id', account.strip()).returncode == 0
    assert len(yaml.safe_load(cfg.access.credentials_file.read_text())['credentials']) == 1
    revoked = command(tmp_path, 'revoke-token', '--id', account)
    assert revoked.returncode == 0, revoked.stderr
    assert yaml.safe_load(cfg.access.credentials_file.read_text()) == {'credentials':[]}
