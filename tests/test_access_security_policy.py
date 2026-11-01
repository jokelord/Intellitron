import pytest
from backend.security.config import SecurityConfig
from backend.security.policy import canonical_client_ipv4, is_allowed_lan, is_bypass_ip, valid_host, valid_origin
from test_access_security_config import security_data


def test_exact_ip_bypass_does_not_grant_entire_lan():
    cfg = SecurityConfig.model_validate(security_data())
    assert is_allowed_lan(cfg,'192.168.1.21')
    assert is_bypass_ip(cfg,'192.168.1.20')
    assert not is_bypass_ip(cfg,'192.168.1.21')
    assert not is_allowed_lan(cfg,'192.168.2.20')


def test_mapped_ipv4_normalizes():
    assert canonical_client_ipv4('::ffff:192.168.1.20') == '192.168.1.20'


@pytest.mark.parametrize('value',['192.168.1.20,192.168.1.21','192.168.1.20:80','::1','::abcd',' 192.168.1.20','192.168.001.20',''])
def test_ambiguous_identity_rejected(value):
    with pytest.raises(ValueError): canonical_client_ipv4(value)


def test_authority_and_origin_include_public_port():
    cfg = SecurityConfig.model_validate(security_data())
    assert valid_host(cfg,'192.168.1.88:8443')
    assert valid_origin(cfg,'https://192.168.1.88:8443')
    assert not valid_host(cfg,'192.168.1.88')
    assert not valid_origin(cfg,'https://192.168.1.88')
    assert not valid_origin(cfg,'http://127.0.0.1:8090')


@pytest.mark.parametrize('enabled', [True, False])
def test_local_admin_source_is_exact_and_never_changes_lan_credential_policy(enabled):
    from backend.security.policy import is_local_admin_source
    data = security_data()
    data['access']['local_admin_bypass'] = enabled
    cfg = SecurityConfig.model_validate(data)
    for source in ('127.0.0.1', '127.0.0.2', '192.168.1.88', '::ffff:127.0.0.1'):
        assert is_local_admin_source(cfg, source) is enabled
    for source in ('192.168.1.21', '192.168.2.54', '8.8.8.8'):
        assert not is_local_admin_source(cfg, source)
    assert not is_allowed_lan(cfg, '127.0.0.1')
    assert is_allowed_lan(cfg, '192.168.1.21')
