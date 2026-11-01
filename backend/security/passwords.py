"""One strict, versioned PBKDF2 password format for administration and login."""
import base64
from dataclasses import dataclass, field
import hashlib
import hmac
import re
import secrets

MIN_ITERATIONS = 600_000
MAX_ITERATIONS = 2_000_000
_MIN_SALT_BYTES = 16
_MAX_SALT_BYTES = 64
_DIGEST_BYTES = 32


@dataclass(frozen=True)
class PasswordHash:
    iterations: int
    salt: bytes = field(repr=False)
    digest: bytes = field(repr=False)


def _encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode('ascii').rstrip('=')


def _decode(value: str) -> bytes:
    if not re.fullmatch(r'[A-Za-z0-9_-]+', value):
        raise ValueError('invalid password hash encoding')
    try:
        decoded = base64.b64decode(value + '=' * (-len(value) % 4), altchars=b'-_', validate=True)
    except (ValueError, TypeError):
        raise ValueError('invalid password hash encoding') from None
    if _encode(decoded) != value:
        raise ValueError('noncanonical password hash encoding')
    return decoded


def _validate_iterations(iterations: int) -> None:
    if type(iterations) is not int or not MIN_ITERATIONS <= iterations <= MAX_ITERATIONS:
        raise ValueError('password hash iterations must be an integer from 600000 to 2000000')


def parse_password_hash(encoded: str) -> PasswordHash:
    """Validate format and cost before callers perform any password computation."""
    if not isinstance(encoded, str) or len(encoded) > 180:
        raise ValueError('invalid password hash encoding')
    parts = encoded.split('$')
    if len(parts) != 5 or parts[:2] != ['pbkdf2_sha256', 'v1']:
        raise ValueError('unsupported password hash format')
    if not re.fullmatch(r'[1-9][0-9]{5,6}', parts[2]):
        raise ValueError('invalid password hash cost')
    iterations = int(parts[2])
    _validate_iterations(iterations)
    salt, digest = _decode(parts[3]), _decode(parts[4])
    if not _MIN_SALT_BYTES <= len(salt) <= _MAX_SALT_BYTES or len(digest) != _DIGEST_BYTES:
        raise ValueError('invalid password hash salt or digest length')
    return PasswordHash(iterations, salt, digest)


def hash_password(password: str, *, iterations: int) -> str:
    """Hash the exact supplied string with an independent cryptographic salt."""
    _validate_iterations(iterations)
    if not isinstance(password, str):
        raise ValueError('password must be a string')
    salt = secrets.token_bytes(_MIN_SALT_BYTES)
    digest = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, iterations, dklen=_DIGEST_BYTES)
    return f'pbkdf2_sha256$v1${iterations}${_encode(salt)}${_encode(digest)}'


def verify_password(password: str, encoded: str) -> bool:
    """Compare a password without trimming; malformed records never execute KDF."""
    parsed = parse_password_hash(encoded)
    if not isinstance(password, str):
        raise ValueError('password must be a string')
    actual = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), parsed.salt,
                                parsed.iterations, dklen=_DIGEST_BYTES)
    return hmac.compare_digest(actual, parsed.digest)
