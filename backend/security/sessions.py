"""Bounded, process-local authorization sessions, separate from LLM sessions."""
from dataclasses import dataclass
from ipaddress import ip_address
import asyncio
import hashlib
import hmac
import secrets
import threading
import time
from collections.abc import Callable
from types import MappingProxyType
from typing import Literal
from .config import SecurityConfig, Credential, CredentialsFile, load_credentials, load_gateway_secret, validate_runtime_config
from .passwords import PasswordHash, parse_password_hash, verify_password
from .accounts import normalize_account_id
from .policy import canonical_client_ipv4, is_allowed_lan, is_bypass_ip, is_local_admin_source

COOKIE_NAME = '__Host-llm_access'


class AccessDenied(Exception):
    def __init__(self, status_code: int, code: str):
        self.status_code = status_code
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class Admission:
    client_ip: str
    authenticated: bool = False
    method: str | None = None
    expires_at: float | None = None
    session_id: str | None = None
    account_id: str | None = None
    allowlist_reason: Literal['local', 'ingress', 'bypass'] | None = None

    def as_status(self):
        return {'authenticated': self.authenticated, 'client_ip': self.client_ip,
                'method': self.method, 'expires_at': self.expires_at, 'account_id': self.account_id,
                'allowlist_reason': self.allowlist_reason}


@dataclass(frozen=True)
class _Session:
    login_ip: str
    account_id: str
    expires_at: float


@dataclass
class _Failures:
    first: float
    count: int = 0
    blocked_until: float = 0


class AccessSecurityRuntime:
    """One immutable policy snapshot and its bounded mutable authorization state."""

    def __init__(self, config: SecurityConfig, *, credentials: dict[str, str],
                 gateway_secret: str | None, clock: Callable[[], float] = time.time,
                 local_frontend_port: int | None = None, local_backend_port: int | None = None):
        if not isinstance(config, SecurityConfig):
            raise TypeError('access security requires a typed configuration snapshot')
        try:
            rows = CredentialsFile(credentials=tuple(
                Credential.from_value(ip, value) for ip, value in credentials.items()
            )).credentials
        except ValueError:
            raise ValueError('invalid private credentials snapshot') from None
        if gateway_secret is None:
            if credentials or not config.access.local_admin_bypass:
                raise ValueError('local-only security requires empty credentials and enabled local access')
        elif not isinstance(gateway_secret, str) or len(gateway_secret) < 43 or not gateway_secret.isascii():
            raise ValueError('gateway secret must contain at least 32 random bytes')
        self._validate_local_ports(local_frontend_port, local_backend_port)
        self.config = config
        self.local_frontend_port = local_frontend_port
        self.local_backend_port = local_backend_port
        self._credentials = MappingProxyType({row.ip: row.value for row in rows})
        self._password_hashes = MappingProxyType({
            row.ip: parse_password_hash(row.password_hash) for row in rows if row.password_hash is not None
        })
        self._verification_iterations = max(
            config.login.password_hash_iterations,
            max((parsed.iterations for parsed in self._password_hashes.values()), default=0),
        )
        # Independent random dummy material, prepared once without storing a
        # known password. Unknown and legacy-token attempts do the full KDF.
        self._dummy_hash = PasswordHash(self._verification_iterations, secrets.token_bytes(16), secrets.token_bytes(32))
        self._password_slots = threading.BoundedSemaphore(config.login.max_password_verifications)
        self._gateway_secret = gateway_secret
        self._clock = clock
        self._sessions: dict[str, _Session] = {}
        self._failures: dict[str, _Failures] = {}
        self._lock = threading.Lock()

    @classmethod
    def from_config(cls, config: SecurityConfig, *, local_frontend_port: int | None = None,
                    local_backend_port: int | None = None, allow_local_only: bool = False):
        if not isinstance(config, SecurityConfig):
            raise TypeError('access security requires a typed configuration snapshot')
        # Revalidate even typed model_copy snapshots before allowing a files-only
        # fallback; malformed policy must never become local-only by accident.
        config = SecurityConfig.model_validate(config.model_dump())
        cls._validate_local_ports(local_frontend_port, local_backend_port)
        if type(allow_local_only) is not bool:
            raise ValueError('allow_local_only must be a boolean')
        try:
            validate_runtime_config(config)
            credentials = load_credentials(config)
            gateway_secret = load_gateway_secret(config)
        except (ValueError, OSError):
            if not allow_local_only or not config.access.local_admin_bypass:
                raise
            credentials, gateway_secret = {}, None
        return cls(config, credentials=credentials, gateway_secret=gateway_secret,
                   local_frontend_port=local_frontend_port, local_backend_port=local_backend_port)

    @staticmethod
    def _validate_local_ports(*ports):
        if any(port is not None and (type(port) is not int or not 1 <= port <= 65535) for port in ports):
            raise ValueError('local frontend/backend ports must be integers in 1..65535')

    @property
    def gateway_ready(self) -> bool:
        return self._gateway_secret is not None

    def gateway_matches(self, value: str) -> bool:
        return self.gateway_ready and isinstance(value, str) and value.isascii() and hmac.compare_digest(self._gateway_secret, value)

    def _prune(self, now: float) -> None:
        for sid, session in list(self._sessions.items()):
            if session.expires_at <= now:
                del self._sessions[sid]
        for ip, attempt in list(self._failures.items()):
            deadline = attempt.blocked_until or attempt.first + self.config.login.window_seconds
            if deadline <= now:
                del self._failures[ip]

    def admit(self, ip: str, session_id: str | None) -> Admission:
        ip = canonical_client_ipv4(ip)
        # A files-unready snapshot never grants LAN authorization, including
        # configured bypass rows or the ingress-IP convenience rule.
        if not self.gateway_ready and not ip_address(ip).is_loopback:
            return Admission(ip)
        # Middleware first validates either the complete gateway contract or
        # the direct loopback peer + exact local Host/Origin contract.
        if is_local_admin_source(self.config, ip):
            reason = 'local' if ip_address(ip).is_loopback else 'ingress'
            return Admission(ip, True, 'allowlist', allowlist_reason=reason)
        if not is_allowed_lan(self.config, ip):
            return Admission(ip)
        if is_bypass_ip(self.config, ip):
            return Admission(ip, True, 'allowlist', allowlist_reason='bypass')
        with self._lock:
            now = self._clock()
            self._prune(now)
            session = self._sessions.get(session_id) if session_id else None
            if session is not None:
                return Admission(ip, True, 'token', session.expires_at, session_id, session.account_id)
        return Admission(ip)

    def _check_rate_locked(self, ip: str, now: float) -> None:
        self._prune(now)
        attempt = self._failures.get(ip)
        if attempt and attempt.blocked_until > now:
            raise AccessDenied(429, 'rate_limited')

    def _check_rate(self, ip: str) -> None:
        with self._lock:
            self._check_rate_locked(ip, self._clock())

    def _verify_token(self, account_id: str, secret: str) -> bool:
        # Unknown account IDs still digest/compare and share the same failure response.
        digest = hashlib.sha256(secret.encode('utf-8')).hexdigest()
        return hmac.compare_digest(digest, self._credentials.get(account_id, '0' * 64))

    def _verify_credentials_owned(self, account_id: str, secret: str) -> bool:
        try:
            parsed = self._password_hashes.get(account_id)
            if parsed is not None:
                correct = verify_password(secret, self._credentials[account_id])
                remaining = self._verification_iterations - parsed.iterations
            else:
                correct = self._verify_token(account_id, secret)
                remaining = self._verification_iterations
            if remaining:
                actual = hashlib.pbkdf2_hmac('sha256', secret.encode('utf-8'), self._dummy_hash.salt,
                                            remaining, dklen=32)
                hmac.compare_digest(actual, self._dummy_hash.digest)
            return correct
        finally:
            # The actual worker owns capacity, even when its HTTP caller leaves.
            self._password_slots.release()

    @staticmethod
    def _consume_worker_result(future) -> None:
        # A cancelled caller must not leave an unobserved worker exception.
        if not future.cancelled():
            future.exception()

    async def login_async(
        self,
        ip: str,
        submitted_id: str,
        secret: str,
        *,
        replace_session_id: str | None = None,
    ) -> str:
        """ASGI login: bounded KDF work off-loop, with no waiter queue or state lock."""
        ip = canonical_client_ipv4(ip)
        try:
            submitted_id = normalize_account_id(submitted_id)
        except ValueError:
            return self._complete_login(ip, '', False)
        self._check_rate(ip)
        if not self._password_slots.acquire(blocking=False):
            raise AccessDenied(503, 'capacity_exceeded')
        try:
            future = asyncio.get_running_loop().run_in_executor(
                None, self._verify_credentials_owned, submitted_id, secret
            )
        except BaseException:
            self._password_slots.release()
            raise
        future.add_done_callback(self._consume_worker_result)
        # Shield the worker only. Caller cancellation creates no session and
        # does not free its still-running KDF slot or delay request teardown.
        correct = await asyncio.shield(future)
        return self._complete_login(
            ip, submitted_id, correct, replace_session_id=replace_session_id
        )

    def login(
        self,
        ip: str,
        submitted_id: str,
        secret: str,
        *,
        replace_session_id: str | None = None,
    ) -> str:
        """Synchronous compatibility for non-ASGI callers; HTTP uses login_async."""
        ip = canonical_client_ipv4(ip)
        self._check_rate(ip)
        try:
            submitted_id = normalize_account_id(submitted_id)
        except ValueError:
            return self._complete_login(ip, '', False)
        if not self._password_slots.acquire(blocking=False):
            raise AccessDenied(503, 'capacity_exceeded')
        correct = self._verify_credentials_owned(submitted_id, secret)
        return self._complete_login(
            ip, submitted_id, correct, replace_session_id=replace_session_id
        )

    def _complete_login(
        self,
        ip: str,
        submitted_id: str,
        correct: bool,
        *,
        replace_session_id: str | None = None,
    ) -> str:
        with self._lock:
            now = self._clock()
            # Concurrent attempts may have entered cooldown during verification.
            self._check_rate_locked(ip, now)
            attempt = self._failures.get(ip)
            if not (correct and submitted_id in self._credentials and is_allowed_lan(self.config, ip)):
                if attempt is None:
                    if len(self._failures) >= self.config.login.max_tracked_ips:
                        raise AccessDenied(503, 'capacity_exceeded')
                    attempt = _Failures(now)
                    self._failures[ip] = attempt
                attempt.count += 1
                if attempt.count >= self.config.login.failed_attempts:
                    attempt.blocked_until = now + self.config.login.cooldown_seconds
                raise AccessDenied(401, 'authentication_required')
            replacing = bool(replace_session_id and replace_session_id in self._sessions)
            effective_total = len(self._sessions) - (1 if replacing else 0)
            effective_for_ip = sum(
                session.login_ip == ip
                for existing_sid, session in self._sessions.items()
                if not replacing or existing_sid != replace_session_id
            )
            if (
                effective_total >= self.config.sessions.max_total
                or effective_for_ip >= self.config.sessions.max_per_ip
            ):
                raise AccessDenied(503, 'capacity_exceeded')
            if replacing:
                self._sessions.pop(replace_session_id, None)
            sid = secrets.token_urlsafe(32)
            self._sessions[sid] = _Session(ip, submitted_id, now + self.config.sessions.absolute_ttl_seconds)
            self._failures.pop(ip, None)
            return sid

    def logout(self, session_id: str | None) -> None:
        with self._lock:
            if session_id:
                self._sessions.pop(session_id, None)
