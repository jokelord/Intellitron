"""Edge TLS administration. Importing this module never provisions files."""
from __future__ import annotations

import ipaddress
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import tempfile
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .config import SecurityConfig


def _openssl(*args: str) -> bytes:
    executable = shutil.which("openssl")
    if executable is None:
        raise ValueError("TLS administration requires openssl")
    try:
        result = subprocess.run([executable, *map(str, args)], stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=30, check=False)
    except subprocess.TimeoutExpired:
        raise ValueError('OpenSSL TLS operation timed out') from None
    if result.returncode:
        raise ValueError("OpenSSL TLS validation or signing failed: " + result.stderr.decode(errors="replace")[-700:])
    return result.stdout


def _ca_key(config: SecurityConfig) -> Path:
    return Path(config.tls.ca_certificate_path).with_suffix(".key")


def _private_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)


def _atomic_private(path: Path, data: bytes, mode: int = 0o600) -> None:
    _private_parent(path)
    fd, temporary = tempfile.mkstemp(prefix=".tls-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def init_ca(config: SecurityConfig) -> None:
    """Create a CA only when no CA material exists; never renew by rotation."""
    certificate, key = Path(config.tls.ca_certificate_path), _ca_key(config)
    if certificate.exists() or key.exists():
        raise ValueError("CA already exists; use explicit rotate-ca for CA replacement")
    _create_ca(config)


def _create_ca(config: SecurityConfig) -> None:
    with tempfile.TemporaryDirectory(prefix="llm-ca-") as directory:
        key, certificate = Path(directory) / "ca.key", Path(directory) / "ca.crt"
        _openssl("req", "-x509", "-newkey", "rsa:3072", "-nodes", "-sha256", "-days", "3650",
                 "-subj", "/CN=LLM Deployment Local CA", "-addext", "basicConstraints=critical,CA:TRUE",
                 "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-keyout", key, "-out", certificate)
        _atomic_private(_ca_key(config), key.read_bytes())
        _atomic_private(Path(config.tls.ca_certificate_path), certificate.read_bytes(), 0o644)


def rotate_ca(config: SecurityConfig) -> None:
    """Explicit destructive trust rotation. Existing leaves must be reissued."""
    _create_ca(config)


def _san_entries(values: list[str]) -> set[tuple[str, str]]:
    entries = set()
    for value in values:
        try:
            entries.add(("IP", str(ipaddress.ip_address(value))))
        except ValueError:
            # Values originate in the strict shared config loader; guard config-file syntax too.
            if not value or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-" for c in value):
                raise ValueError("Invalid TLS SAN")
            entries.add(("DNS", value.lower()))
    return entries


def _sign_server(config: SecurityConfig) -> None:
    ca, ca_key = Path(config.tls.ca_certificate_path), _ca_key(config)
    if not ca.is_file() or not ca_key.is_file():
        raise ValueError("Initialize CA before issuing a server certificate")
    entries = _san_entries(config.tls.subject_alt_names)
    with tempfile.TemporaryDirectory(prefix="llm-leaf-") as directory:
        root = Path(directory)
        key, csr, leaf, extension = (root / name for name in ("server.key", "server.csr", "server.crt", "extensions.cnf"))
        extension.write_text("basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\nsubjectAltName=" + ",".join(f"{kind}:{value}" for kind, value in sorted(entries)) + "\n")
        _openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=LLM Deployment Gateway", "-keyout", key, "-out", csr)
        _openssl("x509", "-req", "-in", csr, "-CA", ca, "-CAkey", ca_key,
                 "-set_serial", "0x" + os.urandom(16).hex(), "-days", "365", "-sha256", "-extfile", extension, "-out", leaf)
        _atomic_private(Path(config.tls.private_key_path), key.read_bytes())
        _atomic_private(Path(config.tls.certificate_path), leaf.read_bytes(), 0o644)


def issue_server(config: SecurityConfig) -> None:
    if Path(config.tls.certificate_path).exists() or Path(config.tls.private_key_path).exists():
        raise ValueError("Server material already exists; use renew-server")
    _sign_server(config)


def renew_server(config: SecurityConfig) -> None:
    _sign_server(config)


def validate_runtime_tls(config: SecurityConfig) -> None:
    """Validate current edge leaf against configured trust and exact identity."""
    if not config.tls.enabled:
        raise ValueError("LAN access requires TLS")
    ca, leaf, key = (Path(getattr(config.tls, field)) for field in
                     ("ca_certificate_path", "certificate_path", "private_key_path"))
    for path in (ca, leaf, key):
        if not path.is_file():
            raise ValueError("TLS file missing; provision CA / server certificate before LAN startup")
    if key.is_symlink() or key.stat().st_uid != os.getuid() or key.stat().st_mode & 0o077:
        raise ValueError("TLS private key ownership / permissions must be private (0600)")
    try:
        decoded = ssl._ssl._test_decode_cert(str(leaf))
    except (OSError, ValueError, ssl.SSLError) as error:
        raise ValueError("Cannot decode TLS server certificate") from error
    actual = set()
    for kind, value in decoded.get("subjectAltName", ()):
        if kind == "DNS":
            actual.add(("DNS", value.lower()))
        elif kind == "IP Address":
            actual.add(("IP", str(ipaddress.ip_address(value))))
    expected = _san_entries(config.tls.subject_alt_names)
    if actual != expected or ("IP", str(config.network.ingress_ipv4)) not in actual:
        raise ValueError(
            "Server certificate SAN must exactly match configured edge identities; "
            "for intentional server identity changes, explicitly run "
            "scripts/security_admin.py renew-server, then restart the gateway; do not rotate the CA"
        )
    try:
        _openssl("verify", "-no-CAfile", "-no-CApath", "-no-CAstore", "-trusted", ca,
                 "-purpose", "sslserver", "-verify_ip", str(config.network.ingress_ipv4), leaf)
    except ValueError as error:
        raise ValueError("Server certificate CA trust / validity check failed") from error
    try:
        public = _openssl("x509", "-in", leaf, "-pubkey", "-noout")
        private_public = _openssl("pkey", "-in", key, "-pubout")
    except ValueError as error:
        raise ValueError("TLS private key cannot be validated") from error
    if public != private_public:
        raise ValueError("TLS private key does not match server certificate")
