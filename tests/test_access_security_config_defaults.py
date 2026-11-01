"""Missing identity lists derive in the typed policy; explicit values stay strict."""
from copy import deepcopy
from itertools import combinations
from types import MappingProxyType

import pytest
from pydantic import ValidationError

from backend.security.config import NetworkConfig, SecurityConfig, TLSConfig, load_security_config
from test_access_security_config import security_data, write_config


IDENTITIES = ('allowed_hosts', 'allowed_origins', 'subject_alt_names')
OMITTED = [keys for count in range(1, 4) for keys in combinations(IDENTITIES, count)]


def without_identities(*keys):
    data = security_data()
    for key in keys:
        data['tls' if key == 'subject_alt_names' else 'network'].pop(key)
    return data


@pytest.mark.parametrize('omitted', OMITTED)
def test_missing_identity_combinations_derive_complete_tuples_without_mutating_input(omitted):
    data = without_identities(*omitted)
    original = deepcopy(data)
    cfg = SecurityConfig.model_validate(data)
    assert cfg.network.allowed_hosts == ('192.168.1.88:8443',)
    assert cfg.network.allowed_origins == ('https://192.168.1.88:8443',)
    assert cfg.tls.subject_alt_names == ('192.168.1.88',)
    assert data == original
    assert SecurityConfig.model_validate(cfg.model_dump()) == cfg
    assert SecurityConfig.model_validate(cfg.model_dump(mode='json')).model_dump() == cfg.model_dump()
    assert SecurityConfig(**data) == cfg


@pytest.mark.parametrize('port,host', [(443, '192.168.1.88'), (8443, '192.168.1.88:8443'), (9443, '192.168.1.88:9443')])
def test_standalone_network_derives_identity_for_https_port_and_direct_construction(port, host):
    network = without_identities('allowed_hosts', 'allowed_origins')['network']
    network['ingress_port'] = port
    cfg = NetworkConfig(**network)
    assert cfg.allowed_hosts == (host,)
    assert cfg.allowed_origins == ('https://' + host,)
    assert NetworkConfig.model_validate(cfg.model_dump()) == cfg


def test_omitted_port_keeps_existing_default():
    network = without_identities('allowed_hosts', 'allowed_origins')['network']
    network.pop('ingress_port')
    assert NetworkConfig.model_validate(network).allowed_hosts == ('192.168.1.88:8443',)


def test_explicit_hosts_drive_origins_and_ordered_unique_sans():
    data = without_identities('allowed_origins', 'subject_alt_names')
    data['network']['ingress_port'] = 443
    data['network']['allowed_hosts'] = ['Chat.Example', '192.168.1.88:443', 'chat.example:443', 'alias.example']
    original = deepcopy(data)
    cfg = SecurityConfig(**data)
    assert cfg.network.allowed_hosts == ('Chat.Example', '192.168.1.88', 'chat.example', 'alias.example')
    assert cfg.network.allowed_origins == ('https://Chat.Example', 'https://192.168.1.88', 'https://chat.example', 'https://alias.example')
    assert cfg.tls.subject_alt_names == ('chat.example', '192.168.1.88', 'alias.example')
    assert data == original
    assert SecurityConfig.model_validate(cfg.model_dump()) == cfg


def test_explicit_sans_keep_additional_certificate_identities_and_original_order():
    data = without_identities('allowed_hosts', 'allowed_origins')
    data['tls']['subject_alt_names'] = ['extra.example', '192.168.1.88']
    cfg = SecurityConfig(**data)
    assert cfg.tls.subject_alt_names == ('extra.example', '192.168.1.88')


def test_existing_explicit_network_overrides_are_preserved():
    data = security_data()
    data['network']['allowed_hosts'] = ['alias.example:8443', '192.168.1.88:8443']
    data['network']['allowed_origins'] = ['https://192.168.1.88:8443', 'https://alias.example:8443']
    data['tls']['subject_alt_names'] = ['alias.example', '192.168.1.88', 'extra.example']
    cfg = SecurityConfig.model_validate(data)
    assert cfg.network.allowed_hosts == tuple(data['network']['allowed_hosts'])
    assert cfg.network.allowed_origins == tuple(data['network']['allowed_origins'])
    assert cfg.tls.subject_alt_names == tuple(data['tls']['subject_alt_names'])


@pytest.mark.parametrize('key', IDENTITIES)
@pytest.mark.parametrize('value', [None, [], (), '', '192.168.1.88', {}, False, [123]])
def test_explicit_empty_null_or_wrong_type_does_not_enable_defaults(key, value):
    data = without_identities(*IDENTITIES)
    data['tls' if key == 'subject_alt_names' else 'network'][key] = value
    with pytest.raises(ValidationError):
        SecurityConfig.model_validate(data)


@pytest.mark.parametrize('network,tls', [
    ({'allowed_hosts': ['alias.example:8443']}, {}),
    ({'allowed_hosts': ['192.168.1.88:443']}, {}),
    ({'allowed_hosts': ['*.example:8443', '192.168.1.88:8443']}, {}),
    ({'allowed_hosts': ['192.168.1.88:8443', '192.168.1.88:8443']}, {}),
    ({'allowed_origins': ['https://192.168.1.87:8443']}, {}),
    ({'allowed_origins': ['http://192.168.1.88:8443']}, {}),
    ({'allowed_origins': ['https://192.168.1.88:8443', 'https://extra.example:8443']}, {}),
    ({'allowed_origins': ['https://192.168.1.88:8443', 'https://192.168.1.88:8443']}, {}),
    ({}, {'subject_alt_names': ['alias.example']}),
    ({}, {'subject_alt_names': ['192.168.1.88', '192.168.1.88']}),
    ({}, {'subject_alt_names': ['192.168.1.88:8443']}),
])
def test_explicit_mismatched_or_untrusted_values_still_fail(network, tls):
    data = without_identities(*IDENTITIES)
    data['network'].update(network); data['tls'].update(tls)
    with pytest.raises(ValidationError):
        SecurityConfig(**data)


@pytest.mark.parametrize('key,value', [
    ('ingress_ipv4', '8.8.8.8'), ('ingress_ipv4', '192.168.2.88'),
    ('ingress_ipv4', '::ffff:192.168.1.88'), ('ingress_ipv4', None),
    ('ingress_port', True), ('ingress_port', '8443'), ('ingress_port', 0), ('ingress_port', 65536),
    ('allowed_lan_cidrs', []), ('allowed_lan_cidrs', ['0.0.0.0/0']),
    ('allowed_lan_cidrs', ['192.168.1.1/24']),
])
def test_derivation_does_not_relax_ingress_or_cidr_validation(key, value):
    data = without_identities(*IDENTITIES)
    data['network'][key] = value
    with pytest.raises(ValidationError):
        SecurityConfig.model_validate(data)


def test_derived_identity_lists_keep_existing_32_item_bound():
    data = without_identities('allowed_origins', 'subject_alt_names')
    data['network']['allowed_hosts'] = ['192.168.1.88:8443'] + [f'alias-{number}.example:8443' for number in range(31)]
    cfg = SecurityConfig.model_validate(data)
    assert len(cfg.network.allowed_hosts) == len(cfg.network.allowed_origins) == len(cfg.tls.subject_alt_names) == 32
    data['network']['allowed_hosts'].append('too-many.example:8443')
    with pytest.raises(ValidationError):
        SecurityConfig.model_validate(data)


def test_standalone_tls_still_requires_explicit_sans_without_network_context():
    tls = without_identities('subject_alt_names')['tls']
    with pytest.raises(ValidationError, match='subject_alt_names'):
        TLSConfig(**tls)


def test_security_derives_sans_from_already_validated_network_instance_and_readonly_mapping():
    network = NetworkConfig(**without_identities('allowed_hosts', 'allowed_origins')['network'])
    original_network = network.model_dump()
    original_fields = set(network.model_fields_set)
    data = without_identities('subject_alt_names')
    data['network'] = network
    tls = MappingProxyType(data['tls'])
    data['tls'] = tls
    cfg = SecurityConfig.model_validate(MappingProxyType(data))
    assert cfg.network.allowed_hosts == ('192.168.1.88:8443',)
    assert cfg.tls.subject_alt_names == ('192.168.1.88',)
    assert 'subject_alt_names' not in tls
    assert network.model_dump() == original_network
    assert network.model_fields_set == original_fields


def test_yaml_loader_derives_metadata_without_provisioning_private_files(tmp_path):
    data = without_identities(*IDENTITIES)
    cfg = load_security_config(write_config(tmp_path, data), tmp_path)
    assert cfg.network.allowed_hosts == ('192.168.1.88:8443',)
    assert cfg.network.allowed_origins == ('https://192.168.1.88:8443',)
    assert cfg.tls.subject_alt_names == ('192.168.1.88',)
    assert not (tmp_path / 'data').exists()
