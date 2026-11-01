#!/usr/bin/env python3
"""Explicit, offline LAN access provisioning; no writes during import."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
import secrets
import stat
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import yaml
from pydantic import ValidationError
from backend.security.config import (CredentialsFile, load_credentials, load_gateway_secret, load_password_book,
                                     load_password_book_credentials, load_security_config,
                                     resolve_overall_config_path, validate_private_file, validate_runtime_config)
from backend.security.deployment import (check_component_network, effective_deployment,
                                         render_nginx_config, validate_effective_deployment)
from backend.security.tls import (_atomic_private, _openssl, init_ca, issue_server,
                                  renew_server, rotate_ca, validate_runtime_tls)
from backend.security.policy import canonical_https_authority
from backend.security.accounts import normalize_account_id, ACCOUNT_ID_RULE


def _private_directory(path: Path, *, create: bool = True) -> None:
    if any(parent.is_symlink() for parent in (path, *path.parents)):
        raise ValueError(f"Private directory {path.absolute()} must not traverse a symlink")
    if create:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.exists() and (not path.is_dir() or path.stat().st_uid != os.getuid() or stat.S_IMODE(path.stat().st_mode) != 0o700):
        raise ValueError(f"Private directory {path.absolute()} must be owned by this user and mode 0700; inspect permissions, not changed automatically")


def _credential_bytes(rows) -> bytes:
    try:
        validated = CredentialsFile.model_validate({"credentials":rows})
    except (ValueError, ValidationError):
        raise ValueError("Invalid merged private credentials; contents suppressed") from None
    return yaml.safe_dump(validated.model_dump(mode="json", exclude_none=True), sort_keys=False).encode()


def initialize_password_book(config):
    path = config.access.password_book_file
    _private_directory(path.parent)
    if path.exists() or path.is_symlink():
        validate_private_file(path)
        load_password_book(config)
        return
    _atomic_private(path, b"users: []\n")


def import_password_book(config, path: Path | None = None) -> None:
    _require_canonical(config)
    path = (path or config.access.password_book_file).expanduser().absolute()
    # Hash before the write transaction; no partial store replacement on invalid input.
    replacements = {ip: {"ip": ip, "password_hash": encoded}
                    for ip, encoded in load_password_book_credentials(config, path).items()}
    store = config.access.credentials_file
    with credential_lock(store):
        rows = []
        if store.exists() or store.is_symlink():
            validate_private_file(store)
            try:
                rows = CredentialsFile.model_validate(yaml.safe_load(store.read_text())).credentials
            except (ValueError, yaml.YAMLError, UnicodeError):
                raise ValueError(f"Invalid private credentials file {config.access.credentials_file.absolute()}; IDs must be unique; {ACCOUNT_ID_RULE}; contents suppressed") from None
        merged = [row.model_dump(exclude_none=True) for row in rows if row.ip not in replacements]
        merged.extend(replacements.values())
        _atomic_private(store, _credential_bytes(merged))


@contextmanager
def credential_lock(path: Path):
    _private_directory(path.parent)
    lock = path.with_suffix(path.suffix + ".lock")
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def initialize_private_files(config):
    materials = [(config.gateway.shared_secret_file, (secrets.token_urlsafe(32) + "\n").encode())]
    if config.access.credential_source == 'canonical':
        materials.insert(0, (config.access.credentials_file, b"credentials: []\n"))
    for path, data in materials:
        with credential_lock(path):
            if path.exists() or path.is_symlink():
                validate_private_file(path)
                continue
            _atomic_private(path, data)


def update_token(config, ip: str, *, revoke: bool) -> str | None:
    _require_canonical(config)
    ip = normalize_account_id(ip)
    path = config.access.credentials_file
    with credential_lock(path):
        validate_private_file(path)
        try:
            document = CredentialsFile.model_validate(yaml.safe_load(path.read_text()))
        except (ValidationError, yaml.YAMLError, UnicodeError):
            raise ValueError(f"Invalid private credentials file {config.access.credentials_file.absolute()}; IDs must be unique; {ACCOUNT_ID_RULE}; contents suppressed") from None
        rows = [row.model_dump(exclude_none=True) for row in document.credentials if row.ip != ip]
        token = None if revoke else secrets.token_urlsafe(32)
        if token is not None:
            rows.append({"ip": ip, "token_sha256": hashlib.sha256(token.encode("ascii")).hexdigest()})
        _atomic_private(path, _credential_bytes(rows))
        return token


def _require_canonical(config):
    if config.access.credential_source != 'canonical':
        raise ValueError(f"password_book is the active source: edit {config.access.password_book_file} directly, then restart backend; import/issue/revoke commands apply only to canonical compatibility mode")


def _present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _public_file(path: Path) -> None:
    _private_directory(path.parent, create=False)
    if path.is_symlink() or not path.is_file() or path.stat().st_uid != os.getuid():
        raise ValueError(f"Certificate {path} must be a regular, nonsymlink file owned by the current user; inspect existing material")


def _validate_ca(config) -> None:
    ca = config.tls.ca_certificate_path
    key = ca.with_suffix('.key')
    _public_file(ca)
    validate_private_file(key)
    try:
        _openssl('x509', '-in', ca, '-checkend', '0', '-noout')
        _openssl('verify', '-no-CAfile', '-no-CApath', '-no-CAstore', '-check_ss_sig', '-trusted', ca, ca)
        if b'CA:TRUE' not in _openssl('x509', '-in', ca, '-noout', '-ext', 'basicConstraints'):
            raise ValueError('certificate is not a CA')
        if _openssl('x509', '-in', ca, '-pubkey', '-noout') != _openssl('pkey', '-in', key, '-pubout'):
            raise ValueError('CA key mismatch')
    except ValueError:
        raise ValueError(f"Invalid CA material at {ca} / {key}; inspect existing files; setup will not rotate or overwrite them") from None


def setup(config) -> None:
    """Prepare missing material only after checking all existing files."""
    ca, leaf, key = (getattr(config.tls, field) for field in
                     ('ca_certificate_path', 'certificate_path', 'private_key_path'))
    ca_key = ca.with_suffix('.key')
    private_paths = [config.access.password_book_file, config.gateway.shared_secret_file, ca_key, key]
    if config.access.credential_source == 'canonical':
        private_paths.append(config.access.credentials_file)
    for path in private_paths + [ca, leaf]:
        _private_directory(path.parent, create=False)
    for path in private_paths:
        if _present(path):
            validate_private_file(path)
    for path in (ca, leaf):
        if _present(path):
            _public_file(path)
    for pair in ((ca, ca_key), (leaf, key)):
        if _present(pair[0]) != _present(pair[1]):
            raise ValueError(f"Partial TLS material at {pair[0]} / {pair[1]}; inspect and restore the missing companion; setup will not overwrite files")
    if _present(leaf) and not _present(ca):
        raise ValueError(f"Existing server certificate {leaf} requires its original CA {ca}; restore that CA; setup will not replace trust")
    if _present(config.access.password_book_file):
        load_password_book(config)
    if config.access.credential_source == 'canonical' and _present(config.access.credentials_file):
        load_credentials(config)
    if _present(config.gateway.shared_secret_file):
        load_gateway_secret(config)
    if _present(ca):
        _validate_ca(config)
    if _present(leaf):
        try:
            validate_runtime_tls(config)
        except ValueError:
            raise ValueError(f"Invalid server certificate/key at {leaf} / {key}; check identity, validity and CA; use explicit renew-server only after review") from None
    # TLS helpers can chmod their output parent; validate first so setup never
    # silently repairs permissions of an existing administrator-owned directory.
    for path in private_paths + [ca, leaf]:
        _private_directory(path.parent)
    initialize_password_book(config)
    initialize_private_files(config)
    if not _present(ca):
        init_ca(config)
    if not _present(leaf):
        issue_server(config)
    validate_runtime_config(config)
    url = 'https://' + canonical_https_authority(f'{config.network.ingress_ipv4}:{config.network.ingress_port}')
    print(f"Setup ready. Existing users, gateway secret and TLS materials preserved.\n"
          f"Active credential source: {config.access.credential_source}\n"
          f"User password book: {config.access.password_book_file}\n"
          f"Client trust certificate (public CA): {ca}\n"
          f"Browser URL: {url}")
    if config.access.credential_source == 'password_book':
        print("Next: edit the user password book, install the public CA certificate on client devices, start services.\n"
              "After any user-book change, restart backend; no import command is needed. Deleting a row revokes that password identity after restart (check bypass_ips separately).")
    else:
        print(f"Compatibility mode uses {config.access.credentials_file}; the displayed book is inactive.\n"
              "For the simple editable-book flow, select credential_source: password_book in the security YAML and restart backend.")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--overall", type=Path)
    parser.add_argument("--project-root", type=Path, default=ROOT)
    commands = parser.add_subparsers(dest="command", required=True)
    preflight = commands.add_parser("preflight")
    preflight.add_argument("--component", choices=("sglang", "vllm", "asr", "ocr", "frontend", "backend"))
    preflight.add_argument("--ocr-topology", choices=("transformers", "sglang"), default="transformers")
    for name in ("setup", "resolve-overall", "init-private-files", "init-password-book", "init-ca", "issue-server", "renew-server", "rotate-ca"):
        commands.add_parser(name)
    commands.add_parser("import-password-book").add_argument("--file", type=Path)
    render = commands.add_parser("render-nginx")
    render.add_argument("--output", type=Path, required=True)
    for name in ("issue-token", "revoke-token"):
        commands.add_parser(name).add_argument("--id", "--ip", dest="account_id", required=True, help="Custom account ID, matched exactly (--ip is a deprecated option alias)")
    args = parser.parse_args(argv)
    try:
        args.overall = resolve_overall_config_path(args.overall, args.project_root)
        if args.command == "resolve-overall":
            print(args.overall)
            return 0
        if args.command == "preflight" and args.component and args.component != "backend":
            check_component_network(args.component, overall_path=args.overall, project_root=args.project_root,
                                    environ=os.environ, ocr_topology=args.ocr_topology)
            return 0
        config = load_security_config(args.overall, args.project_root)
        if args.command == "preflight" and args.component == "backend":
            validate_effective_deployment(config, overall_path=args.overall,
                                          project_root=args.project_root, environ=os.environ)
            if not config.access.local_admin_bypass:
                validate_runtime_config(config)
        elif args.command == "setup":
            effective_deployment(config, overall_path=args.overall, project_root=args.project_root, environ=os.environ)
            setup(config)
        elif args.command == "init-private-files":
            initialize_private_files(config)
        elif args.command == "init-password-book":
            initialize_password_book(config)
            print(f"User password book: {config.access.password_book_file}")
        elif args.command == "import-password-book":
            import_password_book(config, args.file)
            print("Passwords imported by ID; controlled backend restart required. Deleting book rows does not revoke credentials.", file=sys.stderr)
        elif args.command in ("issue-token", "revoke-token"):
            token = update_token(config, args.account_id, revoke=args.command == "revoke-token")
            if token is not None:
                print(token)
            print("Credential change requires controlled backend restart; active jobs may be interrupted.", file=sys.stderr)
        elif args.command in ("init-ca", "issue-server", "renew-server", "rotate-ca"):
            {"init-ca": init_ca, "issue-server": issue_server, "renew-server": renew_server, "rotate-ca": rotate_ca}[args.command](config)
            if args.command == "rotate-ca":
                print("CA rotated: reissue server leaf and redistribute CA trust before restarting gateway.", file=sys.stderr)
        else:
            validate_runtime_config(config)
            deployment = effective_deployment(config, overall_path=args.overall,
                                                project_root=args.project_root, environ=os.environ)
            if args.command == "render-nginx":
                content = render_nginx_config(config, gateway_key=load_gateway_secret(config),
                    backend_port=deployment.backend_port, frontend_port=deployment.frontend_port,
                    runtime_directory=args.output.absolute().parent)
                _atomic_private(args.output.absolute(), content.encode())
        return 0
    except (ValueError, OSError) as error:
        print("Security administration failed: " + str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
