"""Typed, startup-fixed LAN access policy; metadata loading never provisions files."""
from ipaddress import ip_address, ip_network
from pathlib import Path
from collections.abc import Mapping
from typing import Literal
import os
import re
import stat
from urllib.parse import urlsplit
import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from .policy import (RFC1918, canonical_client_ipv4, private_ipv4,
                     canonical_https_authority, canonical_https_origin)
from .passwords import hash_password, parse_password_hash, MIN_ITERATIONS, MAX_ITERATIONS
from .password_book import PasswordBook, parse_password_book
from .accounts import AccountID, ACCOUNT_ID_RULE


class StrictModel(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)


class NetworkConfig(StrictModel):
    ingress_ipv4: str
    ingress_port: int = Field(default=8443, ge=1, le=65535, strict=True)
    allowed_lan_cidrs: tuple[str, ...]
    allowed_hosts: tuple[str, ...] = ()
    allowed_origins: tuple[str, ...] = ()

    @field_validator('ingress_ipv4')
    @classmethod
    def private_ingress(cls, value):
        if ip_address(value).version != 4:
            raise ValueError("ingress requires literal IPv4")
        return private_ipv4(value)

    @field_validator('allowed_lan_cidrs')
    @classmethod
    def private_networks(cls, values):
        if not values or len(values) > 256 or len(set(values)) != len(values):
            raise ValueError('allowed_lan_cidrs must be a nonempty unique bounded list')
        result = []
        for value in values:
            network = ip_network(value, strict=True)
            if network.version != 4 or not any(network.subnet_of(parent) for parent in RFC1918):
                raise ValueError('LAN CIDRs must be explicit RFC1918 IPv4 subnets')
            result.append(str(network))
        return tuple(result)

    @model_validator(mode='after')
    def authorities(self):
        if not any(ip_address(self.ingress_ipv4) in ip_network(cidr) for cidr in self.allowed_lan_cidrs):
            raise ValueError('ingress must belong to allowed LAN')
        # Field presence, rather than truthiness, distinguishes omission from
        # an explicit empty policy. Derive only from validated ingress values.
        host_values = self.allowed_hosts if 'allowed_hosts' in self.model_fields_set else (
            f'{self.ingress_ipv4}:{self.ingress_port}',
        )
        hosts = tuple(canonical_https_authority(host) for host in host_values)
        origin_values = self.allowed_origins if 'allowed_origins' in self.model_fields_set else tuple(
            'https://' + host for host in hosts
        )
        origins = tuple(canonical_https_origin(origin) for origin in origin_values)
        for values in (hosts, origins):
            if not values or len(values) > 32 or len(set(values)) != len(values):
                raise ValueError('hosts/origins must be nonempty unique bounded lists')
        for host in hosts:
            parsed = urlsplit('https://' + host)
            try:
                if parsed.netloc != host or parsed.path or parsed.query or parsed.fragment or parsed.username or parsed.password:
                    raise ValueError('invalid public host')
                if (parsed.port or 443) != self.ingress_port or not parsed.hostname:
                    raise ValueError('public host must match configured HTTPS port')
            except ValueError as exc:
                raise ValueError('invalid public host/port') from exc
        if set(origins) != {'https://' + host for host in hosts}:
            raise ValueError('origins must match HTTPS public hosts exactly, including port')
        if canonical_https_authority(f'{self.ingress_ipv4}:{self.ingress_port}') not in hosts:
            raise ValueError('allowed_hosts must contain ingress authority')
        object.__setattr__(self, 'allowed_hosts', hosts)
        object.__setattr__(self, 'allowed_origins', origins)
        return self


class AccessConfig(StrictModel):
    bypass_ips: tuple[str, ...]
    local_admin_bypass: bool = Field(default=True, strict=True)
    credentials_file: Path
    password_book_file: Path = Path("data/security/password-book.local.yaml")
    credential_source: Literal['canonical', 'password_book'] = 'canonical'

    @field_validator('bypass_ips')
    @classmethod
    def exact_bypass(cls, values):
        result = tuple(canonical_client_ipv4(value) for value in values)
        if len(result) > 4096 or len(set(result)) != len(result):
            raise ValueError('duplicate or excessive bypass IPs')
        return result


class GatewayConfig(StrictModel):
    shared_secret_file: Path
    trusted_peer_ipv4: str = '127.0.0.1'
    max_body_bytes: int = Field(default=142606336, ge=142606336, le=1073741824, strict=True)
    read_timeout_seconds: int = Field(default=5400, ge=30, le=86400, strict=True)
    connect_timeout_seconds: int = Field(default=10, ge=1, le=60, strict=True)
    send_timeout_seconds: int = Field(default=5400, ge=30, le=86400, strict=True)

    @field_validator('trusted_peer_ipv4')
    @classmethod
    def loopback_peer(cls, value):
        if ip_address(value).version != 4:
            raise ValueError("gateway peer requires literal IPv4")
        canonical = canonical_client_ipv4(value)
        if not ip_address(canonical).is_loopback:
            raise ValueError('trusted gateway peer must be IPv4 loopback')
        return canonical


class SessionsConfig(StrictModel):
    absolute_ttl_seconds: int = Field(default=43200, ge=1, le=604800, strict=True)
    connection_recheck_seconds: float = Field(default=15, gt=0, le=15, strict=True)
    max_total: int = Field(default=512, ge=1, le=65536, strict=True)
    max_per_ip: int = Field(default=8, ge=1, le=1024, strict=True)

    @model_validator(mode='after')
    def capacity(self):
        if self.max_per_ip > self.max_total:
            raise ValueError('per-IP sessions exceed total capacity')
        return self


class LoginConfig(StrictModel):
    max_body_bytes: int = Field(default=65536, ge=128, le=65536, strict=True)
    failed_attempts: int = Field(default=5, ge=1, le=20, strict=True)
    window_seconds: int = Field(default=60, ge=1, le=3600, strict=True)
    cooldown_seconds: int = Field(default=300, ge=1, le=86400, strict=True)
    max_tracked_ips: int = Field(default=4096, ge=1, le=65536, strict=True)
    password_hash_iterations: int = Field(default=MIN_ITERATIONS, ge=MIN_ITERATIONS, le=MAX_ITERATIONS, strict=True)
    max_password_verifications: int = Field(default=2, ge=1, le=8, strict=True)


class TLSConfig(StrictModel):
    enabled: bool = Field(strict=True)
    subject_alt_names: tuple[str, ...]
    ca_certificate_path: Path
    certificate_path: Path
    private_key_path: Path

    @field_validator('enabled')
    @classmethod
    def require_tls(cls, value):
        if not value:
            raise ValueError('LAN gateway requires TLS enabled')
        return value

    @field_validator('subject_alt_names')
    @classmethod
    def valid_sans(cls, values):
        if not values or len(values) > 32 or len(set(values)) != len(values):
            raise ValueError('SANs must be a nonempty unique bounded list')
        for value in values:
            if not re.fullmatch(r'[a-zA-Z0-9.-]+', value):
                raise ValueError('invalid IPv4/DNS SAN')
        return values


class SecurityConfig(StrictModel):
    network: NetworkConfig
    access: AccessConfig
    gateway: GatewayConfig
    sessions: SessionsConfig
    login: LoginConfig
    tls: TLSConfig

    @field_validator('tls', mode='before')
    @classmethod
    def contextual_tls_sans(cls, value, info):
        network = info.data.get('network')
        if network is None or not isinstance(value, Mapping) or 'subject_alt_names' in value:
            return value
        # TLSConfig on its own still requires SANs. Only the complete security
        # policy has validated public authorities from which to derive them.
        return {**value, 'subject_alt_names': tuple(dict.fromkeys(
            urlsplit('https://' + host).hostname for host in network.allowed_hosts
        ))}

    @model_validator(mode='after')
    def cross_policy(self):
        for ip in self.access.bypass_ips:
            if not any(ip_address(ip) in ip_network(cidr) for cidr in self.network.allowed_lan_cidrs):
                raise ValueError('bypass IP must belong to allowed LAN')
        for host in self.network.allowed_hosts:
            if urlsplit('https://' + host).hostname not in self.tls.subject_alt_names:
                raise ValueError('public authority must be present in TLS SANs')
        paths = (
            self.access.credentials_file,
            self.access.password_book_file,
            self.gateway.shared_secret_file,
            self.tls.ca_certificate_path,
            self.tls.ca_certificate_path.with_suffix('.key'),
            self.tls.certificate_path,
            self.tls.private_key_path,
        )
        # Compare aliases without replacing stored paths: runtime checks still
        # need their original spelling to reject symlinked private files.
        normalized = tuple(path.expanduser().resolve() for path in paths)
        if len(set(normalized)) != len(normalized):
            raise ValueError('security operational files must use distinct paths')
        return self


class Credential(StrictModel):
    # Deprecated field spelling retained for canonical-store serialization only.
    ip: AccountID
    token_sha256: str | None = Field(default=None, repr=False)
    password_hash: str | None = Field(default=None, repr=False)

    @model_validator(mode='before')
    @classmethod
    def exactly_one_secret(cls, value):
        if not isinstance(value, dict) or set(value) not in (
            {'ip', 'token_sha256'}, {'ip', 'password_hash'}
        ):
            raise ValueError('credential requires exactly one secret representation')
        secret = value.get('token_sha256', value.get('password_hash'))
        if not isinstance(secret, str):
            raise ValueError('credential requires an encoded string')
        return value

    @classmethod
    def from_value(cls, ip: str, value: str):
        key = 'token_sha256' if isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value) else 'password_hash'
        return cls.model_validate({'ip': ip, key: value})

    @property
    def value(self) -> str:
        return self.token_sha256 if self.token_sha256 is not None else self.password_hash

    @field_validator('password_hash')
    @classmethod
    def password_encoding(cls, value):
        if value is not None:
            parse_password_hash(value)
        return value

    @field_validator('token_sha256')
    @classmethod
    def digest(cls, value):
        if value is not None and not re.fullmatch(r'[0-9a-f]{64}', value):
            raise ValueError('token_sha256 must be lowercase SHA-256 hex')
        return value


class CredentialsFile(StrictModel):
    credentials: tuple[Credential, ...]

    @model_validator(mode='after')
    def unique(self):
        if len(self.credentials) > 65536 or len({row.ip for row in self.credentials}) != len(self.credentials):
            raise ValueError('duplicate account IDs or excessive credentials')
        return self


def _yaml(path: Path) -> dict:
    with path.open(encoding='utf-8') as stream:
        value = yaml.safe_load(stream)
    if not isinstance(value, dict):
        raise ValueError('security YAML must contain a mapping')
    return value


def validate_private_file(path: Path) -> None:
    try:
        if not path.exists() and not path.is_symlink():
            raise ValueError(f'missing private runtime file {path.absolute()}; run scripts/security_admin.py setup before startup')
        if any(parent.is_symlink() for parent in path.parents):
            raise ValueError(f'private file {path.absolute()} ancestors must not be symlinks')
        if path.is_symlink() or not path.is_file() or stat.S_IMODE(path.stat().st_mode) != 0o600:
            raise ValueError(f'private file {path.absolute()} must be regular, nonsymlink, mode 0600; inspect the path and permissions')
        if path.stat().st_uid != os.getuid() or path.parent.stat().st_uid != os.getuid():
            raise ValueError(f'private runtime file {path.absolute()} and its directory must be owned by the current user')
        if path.parent.is_symlink() or stat.S_IMODE(path.parent.stat().st_mode) != 0o700:
            raise ValueError(f'private file directory {path.parent.absolute()} must be mode 0700; inspect permissions')
    except OSError as exc:
        raise ValueError(f'cannot access private runtime file {path.absolute()}; inspect the path and permissions') from None


def load_credentials(config: SecurityConfig) -> dict[str, str]:
    if config.access.credential_source == 'password_book':
        return load_password_book_credentials(config)
    validate_private_file(config.access.credentials_file)
    try:
        rows = CredentialsFile.model_validate(_yaml(config.access.credentials_file))
    except (ValueError, yaml.YAMLError, OSError):
        # Validation/parse exceptions can echo private YAML input in tracebacks.
        raise ValueError(f'invalid private credentials file {config.access.credentials_file.absolute()}; IDs must be unique; {ACCOUNT_ID_RULE}; contents suppressed') from None
    return {row.ip: row.value for row in rows.credentials}


def load_password_book(config: SecurityConfig, path: Path | None = None) -> PasswordBook:
    """Validate a private book without deriving hashes during preflight/setup."""
    path = path or config.access.password_book_file
    validate_private_file(path)
    try:
        return parse_password_book(_yaml(path))
    except (ValueError, yaml.YAMLError, OSError, UnicodeError):
        raise ValueError(f'invalid private password book {path.absolute()}; edit users with unique custom IDs and string passwords; {ACCOUNT_ID_RULE}; contents suppressed') from None


def load_password_book_credentials(config: SecurityConfig, path: Path | None = None) -> dict[str, str]:
    """Derive one runtime snapshot; no plaintext or derived store is persisted."""
    book = load_password_book(config, path)
    return {row.id: hash_password(row.password, iterations=config.login.password_hash_iterations)
            for row in book.users}


def load_gateway_secret(config: SecurityConfig) -> str:
    validate_private_file(config.gateway.shared_secret_file)
    value = config.gateway.shared_secret_file.read_text(encoding='ascii').strip()
    if not re.fullmatch(r'[A-Za-z0-9_-]{43,256}', value):
        raise ValueError('gateway secret must contain at least 32 random bytes in URL-safe encoding')
    return value


def validate_runtime_config(config: SecurityConfig) -> None:
    if config.access.credential_source == 'password_book':
        load_password_book(config)
    else:
        load_credentials(config)
    load_gateway_secret(config)
    validate_private_file(config.tls.private_key_path)
    from .tls import validate_runtime_tls
    validate_runtime_tls(config)


def load_security_config(overall_path: Path, project_root: Path, *, validate_runtime_files: bool = False) -> SecurityConfig:
    root = Path(project_root).expanduser().resolve()
    overall = _yaml(Path(overall_path))
    reference = overall.get('security')
    if not isinstance(reference, str) or not reference:
        raise ValueError('overall security policy reference is required')
    path = Path(reference).expanduser()
    document = _yaml(path if path.is_absolute() else root / path)
    if set(document) != {'security'}:
        raise ValueError('security file must contain only security policy')
    config = SecurityConfig.model_validate(document['security'])
    def absolute(path):
        return Path(os.path.abspath(path.expanduser() if path.expanduser().is_absolute() else root/path.expanduser()))
    config = config.model_copy(update={
        'access': config.access.model_copy(update={key: absolute(getattr(config.access, key)) for key in ('credentials_file', 'password_book_file')}),
        'gateway': config.gateway.model_copy(update={'shared_secret_file': absolute(config.gateway.shared_secret_file)}),
        'tls': config.tls.model_copy(update={key: absolute(getattr(config.tls,key)) for key in ('ca_certificate_path','certificate_path','private_key_path')}),
    })
    # Recheck cross-file aliases after relative paths become project-rooted.
    config = SecurityConfig.model_validate(config.model_dump())
    if validate_runtime_files:
        validate_runtime_config(config)
    return config


def resolve_overall_config_path(explicit: Path | None, project_root: Path,
                                environ: Mapping[str, str] | None = None) -> Path:
    """One selected overall YAML for application, admin CLI and thin launchers."""
    root = Path(project_root).expanduser().resolve()
    def resolved(value):
        path = Path(value).expanduser()
        return (path if path.is_absolute() else root / path).resolve()
    if explicit is not None:
        return resolved(explicit)
    env = os.environ if environ is None else environ
    canonical, alias = env.get('CONFIG_OVERALL_PATH'), env.get('LLM_OVERALL_CONFIG')
    if canonical and alias and resolved(canonical) != resolved(alias):
        raise ValueError('conflicting CONFIG_OVERALL_PATH and LLM_OVERALL_CONFIG')
    return resolved(canonical or alias or 'config/config-overall.yaml')
