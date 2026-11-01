"""Canonical address and public browser authority policy (no request state)."""
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network
import re
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from .config import SecurityConfig

RFC1918 = tuple(ip_network(value) for value in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))


def canonical_client_ipv4(value: str) -> str:
    if not isinstance(value, str) or value != value.strip() or not value:
        raise ValueError('client IP must be one canonical IPv4 address')
    address = ip_address(value)
    if isinstance(address, IPv6Address):
        address = address.ipv4_mapped
    if not isinstance(address, IPv4Address):
        raise ValueError('IPv6 LAN clients are unsupported')
    return str(address)


def private_ipv4(value: str) -> str:
    canonical = canonical_client_ipv4(value)
    if not any(ip_address(canonical) in network for network in RFC1918):
        raise ValueError('address must be an explicit RFC1918 IPv4')
    return canonical


def is_allowed_lan(config: 'SecurityConfig', ip: str) -> bool:
    address = ip_address(canonical_client_ipv4(ip))
    return any(address in ip_network(cidr) for cidr in config.network.allowed_lan_cidrs)


def is_bypass_ip(config: 'SecurityConfig', ip: str) -> bool:
    return canonical_client_ipv4(ip) in config.access.bypass_ips


def is_local_admin_source(config: 'SecurityConfig', ip: str) -> bool:
    """Use only the gateway-verified source, never the backend's TCP peer."""
    canonical = canonical_client_ipv4(ip)
    return config.access.local_admin_bypass and (
        ip_address(canonical).is_loopback or canonical == config.network.ingress_ipv4
    )


def local_http_authorities(port: int | None) -> frozenset[str]:
    """Explicit loopback page/API identities at one trusted configured port."""
    if port is None:
        return frozenset()
    hosts = ('localhost', '127.0.0.1', '[::1]')
    authorities = {f'{host}:{port}' for host in hosts}
    if port == 80:
        authorities.update(hosts)
    return frozenset(authorities)


def valid_host(config: 'SecurityConfig', host: str) -> bool:
    try:
        return canonical_https_authority(host) in config.network.allowed_hosts
    except ValueError:
        return False


def valid_origin(config: 'SecurityConfig', origin: str | None) -> bool:
    try:
        return canonical_https_origin(origin) in config.network.allowed_origins
    except ValueError:
        return False


def canonical_https_authority(value: str) -> str:
    """Keep authority spelling exact, except HTTPS's optional default :443."""
    if not isinstance(value, str) or not re.fullmatch(r'[a-zA-Z0-9.-]+(?::[0-9]+)?', value):
        raise ValueError('invalid public HTTPS authority')
    if ':' in value:
        hostname, port = value.rsplit(':', 1)
        if not 1 <= int(port) <= 65535 or str(int(port)) != port:
            raise ValueError('invalid public HTTPS port')
        if port == '443':
            return hostname
    return value


def canonical_https_origin(value: str) -> str:
    if not isinstance(value, str) or not value.startswith('https://'):
        raise ValueError('origin must be an exact HTTPS origin')
    return 'https://' + canonical_https_authority(value[len('https://'):])
