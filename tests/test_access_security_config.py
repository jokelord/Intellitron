"""Security metadata must reject broad trust without requiring provisioning."""
from access_security_account_ids import ACCOUNT_ID, SECOND_ACCOUNT_ID
from pathlib import Path
import pytest
import yaml
from backend.security.config import SecurityConfig, load_security_config


def security_data():
    return {
        'network': {'ingress_ipv4': '192.168.1.88', 'ingress_port': 8443,
                    'allowed_lan_cidrs': ['192.168.1.0/24'],
                    'allowed_hosts': ['192.168.1.88:8443'],
                    'allowed_origins': ['https://192.168.1.88:8443']},
        'access': {'bypass_ips': ['192.168.1.20'], 'credentials_file': 'data/security/credentials.local.yaml'},
        'gateway': {'shared_secret_file': 'data/security/gateway-secret.local', 'trusted_peer_ipv4': '127.0.0.1'},
        'sessions': {}, 'login': {},
        'tls': {'enabled': True, 'subject_alt_names': ['192.168.1.88'],
                'ca_certificate_path': 'data/security/tls/ca.crt',
                'certificate_path': 'data/security/tls/server.crt',
                'private_key_path': 'data/security/tls/server.key'},
    }


def write_config(tmp_path, data=None):
    (tmp_path/'overall.yaml').write_text(yaml.safe_dump({'security': 'security.yaml'}))
    (tmp_path/'security.yaml').write_text(yaml.safe_dump({'security': data or security_data()}))
    return tmp_path/'overall.yaml'


def test_metadata_load_does_not_require_runtime_files(tmp_path):
    cfg = load_security_config(write_config(tmp_path), tmp_path)
    assert cfg.access.credentials_file == tmp_path/'data/security/credentials.local.yaml'
    assert cfg.sessions.max_total == 512


def test_login_default_budget_fits_maximum_json_escaped_secret(tmp_path):
    import json
    from backend.api.auth import LoginBody
    cfg = load_security_config(write_config(tmp_path), tmp_path)
    body = {'id': '😀' * 128, 'password': '😀' * 4096}
    assert LoginBody.model_validate(body).secret == body['password']
    assert len(json.dumps(body, ensure_ascii=True).encode()) <= cfg.login.max_body_bytes


@pytest.mark.parametrize('value', [128, 4096, 65536])
def test_explicit_login_transport_budget_is_bounded_and_preserved(tmp_path, value):
    data = security_data()
    data['login']['max_body_bytes'] = value
    assert load_security_config(write_config(tmp_path, data), tmp_path).login.max_body_bytes == value


@pytest.mark.parametrize('value', [127, 65537, True])
def test_login_transport_budget_rejects_out_of_range_or_boolean(tmp_path, value):
    data = security_data()
    data['login']['max_body_bytes'] = value
    with pytest.raises(ValueError):
        load_security_config(write_config(tmp_path, data), tmp_path)


def test_runtime_validation_requires_private_files(tmp_path):
    with pytest.raises(ValueError, match='private|missing|exist'):
        load_security_config(write_config(tmp_path), tmp_path, validate_runtime_files=True)


@pytest.mark.parametrize(('section','key','value'), [
    ('network','allowed_lan_cidrs',['0.0.0.0/0']),
    ('network','allowed_lan_cidrs',['100.64.0.0/10']),
    ('network','ingress_ipv4','0.0.0.0'), ('network','ingress_ipv4','8.8.8.8'),
    ('gateway','trusted_peer_ipv4','192.168.1.1'),
    ('network','allowed_hosts',['192.168.1.88']),
    ('network','allowed_origins',['http://192.168.1.88:8443']),
    ('network','allowed_origins',['https://evil.example:8443']),
    ('network','allowed_origins',['https://192.168.1.88:8443','https://192.168.1.88:8443']),
    ('access','bypass_ips',['192.168.2.20']),
    ('access','bypass_ips',['192.168.1.20','::ffff:192.168.1.20']),
    ('sessions','connection_recheck_seconds',0), ('login','max_body_bytes',-1),
    ('tls','enabled',False),
])
def test_invalid_trust_or_budget_rejected(section,key,value,tmp_path):
    data = security_data(); data[section][key] = value
    with pytest.raises(ValueError):
        load_security_config(write_config(tmp_path,data), tmp_path)


def test_missing_security_reference_rejected(tmp_path):
    (tmp_path/'overall.yaml').write_text('{}')
    with pytest.raises(ValueError, match='security'):
        load_security_config(tmp_path/'overall.yaml', tmp_path)


def test_nonnull_legacy_api_key_requires_migration(tmp_path):
    from backend.config import ConfigLoader
    (tmp_path/'overall.yaml').write_text(yaml.safe_dump({'server': str(tmp_path/'server.yaml')}))
    (tmp_path/'server.yaml').write_text('server:\n  api_key: old-secret\n')
    with pytest.raises(ValueError, match='api_key.*security'):
        ConfigLoader(tmp_path/'overall.yaml').load()


def test_overall_environment_selection_is_shared_and_conflicts_fail(monkeypatch,tmp_path):
    from backend.config import ConfigLoader
    path=tmp_path/'selected.yaml'; path.write_text('{}')
    monkeypatch.setenv('LLM_OVERALL_CONFIG',str(path))
    monkeypatch.delenv('CONFIG_OVERALL_PATH',raising=False)
    assert ConfigLoader().config_path == path
    monkeypatch.setenv('CONFIG_OVERALL_PATH',str(tmp_path/'other.yaml'))
    with pytest.raises(ValueError,match='conflict'):
        ConfigLoader()


def test_policy_paths_are_lexically_normalized_without_resolving_secret_symlinks(tmp_path):
    data=security_data(); data['access']['credentials_file']='data/unused/../security/credentials.local.yaml'
    cfg=load_security_config(write_config(tmp_path,data),tmp_path)
    assert cfg.access.credentials_file == tmp_path/'data/security/credentials.local.yaml'


def test_private_file_rejects_symlinked_ancestor(tmp_path):
    from backend.security.config import validate_private_file
    real=tmp_path/'real'; real.mkdir(mode=0o700)
    private=real/'nested';private.mkdir(mode=0o700)
    secret=private/'secret';secret.write_text('private');secret.chmod(0o600)
    link=tmp_path/'link';link.symlink_to(real,target_is_directory=True)
    with pytest.raises(ValueError,match='symlink'):
        validate_private_file(link/'nested/secret')


@pytest.mark.parametrize(('section','key','value'),[
    ('sessions','connection_recheck_seconds',True),
    ('network','ingress_ipv4','::ffff:192.168.1.88'),
    ('gateway','trusted_peer_ipv4','::ffff:127.0.0.1'),
])
def test_deployment_addresses_and_numeric_controls_are_strict(section,key,value,tmp_path):
    data=security_data();data[section][key]=value
    with pytest.raises(ValueError):load_security_config(write_config(tmp_path,data),tmp_path)


def test_shared_overall_resolution_normalizes_aliases_and_explicit_wins(tmp_path):
    from backend.security.config import resolve_overall_config_path
    env={'CONFIG_OVERALL_PATH':'config/selected.yaml','LLM_OVERALL_CONFIG':str(tmp_path/'config/./selected.yaml')}
    assert resolve_overall_config_path(None,tmp_path,env) == tmp_path/'config/selected.yaml'
    env['LLM_OVERALL_CONFIG']='config/other.yaml'
    with pytest.raises(ValueError,match='conflict'):resolve_overall_config_path(None,tmp_path,env)
    assert resolve_overall_config_path(Path('explicit.yaml'),tmp_path,env) == tmp_path/'explicit.yaml'
    assert resolve_overall_config_path(None,tmp_path,{}) == tmp_path/'config/config-overall.yaml'


def test_invalid_credential_errors_do_not_reveal_file_contents(tmp_path):
    from backend.security.config import load_credentials
    cfg=load_security_config(write_config(tmp_path),tmp_path)
    cfg.access.credentials_file.parent.mkdir(parents=True,mode=0o700)
    cfg.access.credentials_file.write_text('credentials:\n- ip: 8daee8fa-3228-4e4d-8b46-61c78be766aa\n  token_sha256: secret-must-never-be-logged\n')
    cfg.access.credentials_file.chmod(0o600)
    with pytest.raises(ValueError) as error:load_credentials(cfg)
    assert 'secret-must-never-be-logged' not in str(error.value)


@pytest.mark.parametrize(('section','field','same_section','same_field'),[
    ('access','credentials_file','gateway','shared_secret_file'),
    ('tls','certificate_path','tls','ca_certificate_path'),
    ('tls','private_key_path','tls','ca_certificate_path'),
])
def test_private_operational_paths_must_be_distinct(tmp_path,section,field,same_section,same_field):
    data=security_data(); data[section][field]=data[same_section][same_field]
    with pytest.raises(ValueError,match='distinct'):
        load_security_config(write_config(tmp_path,data),tmp_path)


def test_leaf_key_cannot_overwrite_inferred_ca_private_key(tmp_path):
    data=security_data();data['tls']['private_key_path']='data/security/tls/ca.key'
    with pytest.raises(ValueError,match='distinct'):
        load_security_config(write_config(tmp_path,data),tmp_path)


def test_password_book_metadata_is_absolute_and_not_a_runtime_input(tmp_path):
    from backend.security.sessions import AccessSecurityRuntime
    from backend.security.tls import init_ca, issue_server
    cfg=load_security_config(write_config(tmp_path),tmp_path)
    assert cfg.access.password_book_file == tmp_path/'data/security/password-book.local.yaml'
    assert cfg.login.password_hash_iterations == 600000 and cfg.login.max_password_verifications == 2
    cfg.access.credentials_file.parent.mkdir(parents=True,mode=0o700)
    cfg.access.credentials_file.write_text('credentials: []\n');cfg.access.credentials_file.chmod(0o600)
    cfg.gateway.shared_secret_file.write_text('g'*43);cfg.gateway.shared_secret_file.chmod(0o600)
    init_ca(cfg);issue_server(cfg)
    assert not cfg.access.password_book_file.exists()
    assert AccessSecurityRuntime.from_config(cfg).admit('192.168.1.20',None).authenticated
    # The optional source book is never parsed or required to have runtime modes.
    cfg.access.password_book_file.write_text('invalid offline source book')
    cfg.access.password_book_file.chmod(0o644)
    assert AccessSecurityRuntime.from_config(cfg).admit('192.168.1.20',None).authenticated


@pytest.mark.parametrize(('key','value'),[('password_hash_iterations',599999),('password_hash_iterations',2000001),
    ('password_hash_iterations',True),('max_password_verifications',0),('max_password_verifications',9)])
def test_password_kdf_controls_are_bounded(tmp_path,key,value):
    data=security_data();data['login'][key]=value
    with pytest.raises(ValueError):load_security_config(write_config(tmp_path,data),tmp_path)


def test_mixed_credentials_load_as_one_encoded_value_per_ip(tmp_path):
    from backend.security.passwords import hash_password
    from backend.security.config import load_credentials
    encoded=hash_password('test-password',iterations=600000)
    cfg=load_security_config(write_config(tmp_path),tmp_path)
    cfg.access.credentials_file.parent.mkdir(parents=True,mode=0o700)
    cfg.access.credentials_file.write_text(yaml.safe_dump({'credentials':[
        {'ip':ACCOUNT_ID,'password_hash':encoded}, {'ip':SECOND_ACCOUNT_ID,'token_sha256':'a'*64}]}))
    cfg.access.credentials_file.chmod(0o600)
    assert load_credentials(cfg) == {ACCOUNT_ID:encoded,SECOND_ACCOUNT_ID:'a'*64}


@pytest.mark.parametrize('row',[
    {'ip':ACCOUNT_ID}, {'ip':ACCOUNT_ID,'token_sha256':'a'*64,'password_hash':'secret-sentinel'},
    {'ip':ACCOUNT_ID,'password_hash':None}, {'ip':ACCOUNT_ID,'password_hash':'secret-sentinel'},
    {'ip':ACCOUNT_ID,'token_sha256':'a'*64,'password_hash':None},
])
def test_canonical_credentials_require_exactly_one_valid_secret_without_echo(tmp_path,row):
    from backend.security.config import load_credentials
    cfg=load_security_config(write_config(tmp_path),tmp_path)
    cfg.access.credentials_file.parent.mkdir(parents=True,mode=0o700)
    cfg.access.credentials_file.write_text(yaml.safe_dump({'credentials':[row]}));cfg.access.credentials_file.chmod(0o600)
    with pytest.raises(ValueError) as error:load_credentials(cfg)
    assert 'secret-sentinel' not in str(error.value) and 'input_value' not in str(error.value)


def test_missing_runtime_file_is_distinct_from_wrong_mode(tmp_path):
    from backend.security.config import validate_private_file
    path=tmp_path/'secret'
    with pytest.raises(ValueError,match='missing.*setup') as error:validate_private_file(path)
    assert str(path) in str(error.value)
    path.write_text('not-a-real-secret');path.chmod(0o644)
    with pytest.raises(ValueError,match='0600'):validate_private_file(path)


def test_local_admin_bypass_defaults_true_but_accepts_explicit_false(tmp_path):
    data = security_data()
    assert load_security_config(write_config(tmp_path, data), tmp_path).access.local_admin_bypass is True
    data['access']['local_admin_bypass'] = False
    assert load_security_config(write_config(tmp_path, data), tmp_path).access.local_admin_bypass is False


@pytest.mark.parametrize('value', ['true', 1, None])
def test_local_admin_bypass_is_strict_boolean(tmp_path, value):
    data = security_data()
    data['access']['local_admin_bypass'] = value
    with pytest.raises(ValueError):
        load_security_config(write_config(tmp_path, data), tmp_path)
