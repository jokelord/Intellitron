"""One effective deployment check and edge configuration renderer for thin scripts."""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
from pathlib import Path
import re
from typing import Mapping, Sequence
from urllib.parse import urlsplit

import yaml

from .config import SecurityConfig
from .policy import canonical_https_authority


@dataclass(frozen=True)
class EffectiveDeployment:
    backend_port: int
    frontend_port: int
    vision_body_bytes: int


def _read(path: Path) -> dict:
    document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(document, dict):
        raise ValueError("Deployment YAML must be a mapping")
    return document


def _loopback(value: object, label: str) -> None:
    # localhost is an upstream URL name only. Bindings must be explicit IPv4.
    try:
        address = ipaddress.ip_address(str(value))
    except ValueError as error:
        raise ValueError(f"{label} must bind IPv4 loopback") from error
    if address.version != 4 or not address.is_loopback:
        raise ValueError(f"{label} must bind IPv4 loopback")


def _local_url(value: str, label: str) -> None:
    parsed = urlsplit(value)
    if parsed.scheme != "http" or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError(f"{label} must be local HTTP upstream")
    if parsed.hostname != "localhost":
        _loopback(parsed.hostname, label)


def _port(value: object) -> int:
    if isinstance(value, bool) or not str(value).isdigit() or not 1 <= int(value) <= 65535:
        raise ValueError("Invalid effective service port")
    return int(value)


def _selected(overall: dict, key: str, root: Path) -> dict:
    reference = overall.get(key)
    if not isinstance(reference, str) or not reference:
        raise ValueError(f"Selected {key} configuration is required")
    path = Path(reference).expanduser()
    return _read(path if path.is_absolute() else root / path)


@dataclass(frozen=True)
class FrontendSettings:
    frontend_port: int
    backend_port: int


def frontend_settings(*, overall_path: Path, project_root: Path,
                      environ: Mapping[str, str]) -> FrontendSettings:
    server = _selected(_read(overall_path), "server", project_root)
    frontend = server.get("frontend", {})
    if environ.get("FRONTEND_HOST_OVERRIDE", frontend.get("host", "127.0.0.1")) != "127.0.0.1":
        raise ValueError("frontend must bind gateway loopback upstream 127.0.0.1")
    for value in (frontend.get("api_base_url", "/api/backend"),
                  environ.get("FRONTEND_API_BASE_URL_OVERRIDE", "/api/backend"),
                  environ.get("NEXT_PUBLIC_API_BASE_URL", "/api/backend")):
        if value != "/api/backend":
            raise ValueError("frontend browser API must remain same-origin /api/backend")
    if environ.get("BACKEND_API_BASE_URL"):
        _local_url(environ["BACKEND_API_BASE_URL"], "frontend upstream")
    return FrontendSettings(_port(environ.get("FRONTEND_DEV_PORT_OVERRIDE", frontend.get("dev_port", 3000))),
                            _port(environ.get("BACKEND_PORT_OVERRIDE", server.get("server", {}).get("port", 8090))))


def check_component_network(component: str, *, overall_path: Path, project_root: Path,
                            environ: Mapping[str, str], argv: Sequence[str] | None = None,
                            ocr_topology: str = "transformers") -> None:
    """Local-only startup: never load Web security or any unrelated component."""
    root, overall = Path(project_root), _read(overall_path)
    if component == "frontend":
        frontend_settings(overall_path=overall_path, project_root=root, environ=environ)
        return
    if component in ("sglang", "vllm"):
        infer = _selected(overall, "infer", root)
        selected = infer.get(component)
        if not isinstance(selected, dict):
            raise ValueError(f"Selected {component} configuration is required")
        _loopback(selected.get("host"), component)
        _port(selected.get("port"))
        # The supported NGC launchers use host networking and the selected vLLM host.
        if component == "vllm" and infer.get("container", {}).get("api_url"):
            _local_url(infer["container"]["api_url"], "vllm container transport")
    elif component == "asr":
        if environ.get("ASR_CONFIG_PATH"):
            path = Path(environ["ASR_CONFIG_PATH"]).expanduser()
            asr = _read(path if path.is_absolute() else root / path)
        else:
            asr = _selected(overall, "asr", root)
        selected = asr.get("sglang", {})
        _loopback(selected.get("host"), "ASR")
        _port(selected.get("port"))
    elif component == "ocr":
        server = _selected(overall, "server", root)
        ocr = server.get("ocr", {})
        _loopback(environ.get("OCR_HOST", ocr.get("host", "127.0.0.1")), "OCR")
        _port(environ.get("OCR_PORT", ocr.get("port", 8118)))
        if ocr_topology == "sglang":
            path = Path(environ.get("OCR_PIPELINE_CONFIG", str(root / "config/paddleocr-vl-thor-sglang.yaml"))).expanduser()
            pipeline = _read(path if path.is_absolute() else root / path)
            selected = pipeline.get("LLMDeploymentSGLangBackend", {})
            _loopback(selected.get("host"), "OCR SGLang")
            _port(selected.get("port"))
            url = pipeline.get("SubModules", {}).get("VLRecognition", {}).get("genai_config", {}).get("server_url")
            if url:
                _local_url(url, "OCR SGLang transport")
        elif ocr_topology != "transformers":
            raise ValueError("Unknown OCR topology")
    else:
        raise ValueError("Unknown local startup component")
    arguments = list(argv or ())
    for index, argument in enumerate(arguments):
        name, separator, value = argument.partition("=")
        if name not in ("--host", "--port"):
            continue
        if not separator:
            if index + 1 >= len(arguments):
                raise ValueError("Missing component network argument")
            value = arguments[index + 1]
        _loopback(value, component) if name == "--host" else _port(value)


def effective_deployment(config: SecurityConfig, *, overall_path: Path,
                         project_root: Path, environ: Mapping[str, str]) -> EffectiveDeployment:
    root, overall = Path(project_root), _read(Path(overall_path))
    overrides = [Path(environ[key]).expanduser() for key in ("CONFIG_OVERALL_PATH", "LLM_OVERALL_CONFIG") if environ.get(key)]
    resolved = {(value if value.is_absolute() else root / value).resolve() for value in overrides}
    if len(resolved) > 1 or (resolved and Path(overall_path).resolve() not in resolved):
        raise ValueError("Conflicting overall configuration overrides")
    def selected(name: str, default: str) -> dict:
        reference = Path(overall.get(name, default)).expanduser()
        return _read(reference if reference.is_absolute() else root / reference)
    server = selected("server", "config/config-server.yaml")
    infer = selected("infer", "config/config-infer.yaml")
    asr_path = environ.get("ASR_CONFIG_PATH")
    asr = _read(Path(asr_path).expanduser()) if asr_path else selected("asr", "config/config-asr.yaml")
    vision = selected("vision", "config/config-vision.yaml")
    backend, frontend, ocr = (server.get(section, {}) for section in ("server", "frontend", "ocr"))
    for host, label in ((environ.get("BACKEND_HOST_OVERRIDE", backend.get("host")), "backend"),
                        (environ.get("FRONTEND_HOST_OVERRIDE", frontend.get("host", "127.0.0.1")), "frontend")):
        if host != "127.0.0.1":
            raise ValueError(f"{label} must bind the configured gateway upstream 127.0.0.1")
    if str(environ.get("BACKEND_WORKERS_OVERRIDE", backend.get("workers", 1))) != "1":
        raise ValueError("Access security requires exactly one backend worker")
    if backend.get("api_key") is not None:
        raise ValueError("server.api_key is obsolete; configure IP token credentials")
    for name in ("sglang", "vllm"):
        if infer.get(name):
            _loopback(infer[name].get("host"), name)
    for document, label in ((asr.get("sglang", {}), "ASR"), (ocr, "OCR")):
        if document:
            _loopback(document.get("host", "127.0.0.1"), label)
    if "OCR_HOST" in environ:
        _loopback(environ["OCR_HOST"], "OCR_HOST")
    if asr.get("transport", {}).get("public_websocket_url"):
        raise ValueError("ASR public_websocket_url is obsolete; use same-origin gateway WSS")
    obsolete_tls = set(asr.get("browser_security", {})) - {"require_secure_context_for_voice"}
    if obsolete_tls:
        raise ValueError("ASR TLS fields migrated to security.tls; remove competing fields")
    for key in ("FRONTEND_API_BASE_URL_OVERRIDE", "NEXT_PUBLIC_API_BASE_URL"):
        if key in environ and environ[key] != "/api/backend":
            raise ValueError(f"{key} must be /api/backend")
    configured_base = frontend.get("api_base_url", "/api/backend")
    if configured_base != "/api/backend":
        raise ValueError("frontend.api_base_url must be /api/backend")
    for key in ("SGLANG_API_URL", "VLLM_API_URL", "CONTAINER_API_URL", "BACKEND_API_BASE_URL", "SEARXNG_BASE_URL_OVERRIDE"):
        if environ.get(key):
            _local_url(environ[key], key)
    if infer.get("container", {}).get("api_url"):
        _local_url(infer["container"]["api_url"], "container.api_url")
    if ocr.get("base_url"):
        _local_url(ocr["base_url"], "ocr.base_url")
    backend_port = _port(environ.get("BACKEND_PORT_OVERRIDE", backend.get("port", 8090)))
    frontend_port = _port(environ.get("FRONTEND_DEV_PORT_OVERRIDE", frontend.get("dev_port", 3000)))
    if len({backend_port, frontend_port, config.network.ingress_port}) != 3:
        raise ValueError("Gateway, backend and frontend ports must be distinct")
    limits = vision.get("vision_automation", vision.get("limits", vision.get("vision", {}).get("limits", {})))
    vision_bytes = int(limits.get("max_request_body_mib", 136)) * 1024 * 1024
    if config.gateway.max_body_bytes < vision_bytes:
        raise ValueError("Gateway body limit smaller than effective Vision request limit")
    return EffectiveDeployment(backend_port, frontend_port, vision_bytes)


def _is_uvicorn_cli(arguments: Sequence[str]) -> bool:
    return bool(arguments) and (
        Path(arguments[0]).name in ("uvicorn", "uvicorn.exe")
        or "uvicorn" in Path(arguments[0]).parts
        or list(arguments[1:3]) == ["-m", "uvicorn"]
    )


def effective_backend_workers(configured_workers: int | None, *,
                              environ: Mapping[str, str],
                              argv: Sequence[str] | None = None) -> int:
    """Resolve the active launcher's count, then enforce process-local state.

    Click CLI options override UVICORN_*; Uvicorn Config consults
    WEB_CONCURRENCY only when workers was not explicitly supplied. The
    repository's Python entrypoint supplies its configured count directly.
    """
    arguments = list(argv or ())
    if _is_uvicorn_cli(arguments):
        value: object = environ.get("UVICORN_WORKERS") or environ.get("WEB_CONCURRENCY") or "1"
        for index, argument in enumerate(arguments):
            name, separator, option_value = argument.partition("=")
            if name != "--workers":
                continue
            if not separator:
                if index + 1 >= len(arguments):
                    raise ValueError("Missing Uvicorn worker argument")
                option_value = arguments[index + 1]
            value = option_value
    else:
        # main() passes configured_workers explicitly to uvicorn.run().
        value = configured_workers if configured_workers is not None else environ.get("WEB_CONCURRENCY", "1")
    try:
        workers = int(value)
    except (TypeError, ValueError) as error:
        raise ValueError("Backend worker count must be an integer") from error
    if isinstance(value, bool) or workers != 1:
        raise ValueError("Access security requires exactly one backend worker")
    return workers


def validate_effective_deployment(config: SecurityConfig, *, overall_path: Path,
                                  project_root: Path, environ: Mapping[str, str],
                                  argv: Sequence[str] | None = None) -> EffectiveDeployment:
    effective = effective_deployment(config, overall_path=overall_path, project_root=project_root, environ=environ)
    arguments = list(argv or ())
    uvicorn_cli = _is_uvicorn_cli(arguments)
    effective_backend_workers(1, environ=environ, argv=arguments)
    if not uvicorn_cli:
        return effective
    if "--no-proxy-headers" not in arguments or "--proxy-headers" in arguments:
        raise ValueError("Uvicorn requires --no-proxy-headers")
    if any(
        argument in ("--uds", "--fd")
        or argument.startswith(("--uds=", "--fd="))
        for argument in arguments
    ):
        raise ValueError("Unsupported Uvicorn listener override; use the checked launcher")
    if any(
        str(environ.get(key) or "").strip()
        for key in ("UVICORN_UDS", "UVICORN_FD", "UVICORN_RELOAD")
    ):
        raise ValueError("Unsupported Uvicorn environment override; use the checked launcher")
    if not any(argument == "--port" or argument.startswith("--port=") for argument in arguments):
        if _port(environ.get("UVICORN_PORT", "8000")) != effective.backend_port:
            raise ValueError("Uvicorn default port differs from checked gateway upstream; pass --port explicitly")
    if not any(argument == "--host" or argument.startswith("--host=") for argument in arguments):
        if environ.get("UVICORN_HOST", "127.0.0.1") != "127.0.0.1":
            raise ValueError("Uvicorn environment host differs from checked gateway upstream")
    for index, argument in enumerate(arguments):
        name, separator, value = argument.partition("=")
        if name not in ("--host", "--port", "--workers"):
            continue
        if not separator:
            if index + 1 >= len(arguments):
                raise ValueError("Missing Uvicorn boundary argument")
            value = arguments[index + 1]
        if name == "--host":
            if value != "127.0.0.1":
                raise ValueError("Uvicorn CLI must bind checked gateway upstream 127.0.0.1")
        elif name == "--port" and _port(value) != effective.backend_port:
            raise ValueError("Uvicorn CLI port differs from selected gateway upstream")
    return effective


def _quote_path(path: Path) -> str:
    value = str(path)
    if any(character in value for character in ('"', "\\", "\n", "\r", "$", ";")):
        raise ValueError("Unsafe Nginx path")
    return '"' + value + '"'


def render_nginx_config(config: SecurityConfig, *, gateway_key: str, backend_port: int,
                        frontend_port: int, runtime_directory: Path | None = None) -> str:
    """Render a PRIVATE config: returned text contains the transport key."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{43,256}", gateway_key):
        raise ValueError("Invalid gateway transport key")
    _port(backend_port)
    _port(frontend_port)
    runtime = Path(runtime_directory or config.gateway.shared_secret_file.parent / "nginx").absolute()
    runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
    runtime.chmod(0o700)
    template = Path(__file__).resolve().parents[2] / "deploy/nginx/llm-access.conf.template"
    template_text = template.read_text(encoding="utf-8")
    proxy = f'''proxy_http_version 1.1;
            proxy_bind {config.gateway.trusted_peer_ipv4};
            proxy_pass http://127.0.0.1:{backend_port}/;
            proxy_set_header Host $http_host;
            proxy_set_header X-LLM-Client-IP $remote_addr;
            proxy_set_header X-LLM-Gateway-Key "{gateway_key}";
            proxy_set_header Forwarded "";
            proxy_set_header X-Forwarded-For "";
            proxy_set_header X-Forwarded-Host "";
            proxy_set_header X-Forwarded-Proto "";
            proxy_set_header X-Forwarded-Port "";
            proxy_set_header X-Real-IP "";
            proxy_set_header Upgrade $http_upgrade;
            proxy_set_header Connection $llm_connection_upgrade;
            proxy_buffering off;
            proxy_request_buffering off;
            proxy_cache off;
            proxy_read_timeout {config.gateway.read_timeout_seconds}s;
            proxy_send_timeout {config.gateway.send_timeout_seconds}s;
            proxy_connect_timeout {config.gateway.connect_timeout_seconds}s;'''
    # URI-less proxy_pass inside regex/exact locations; rewrite only the fixed public prefix.
    special_proxy = proxy.replace(f"proxy_pass http://127.0.0.1:{backend_port}/;",
                                  f"rewrite ^/api/backend/(.*)$ /$1 break;\n            proxy_pass http://127.0.0.1:{backend_port};")
    allowed_sources = list(config.network.allowed_lan_cidrs)
    if config.access.local_admin_bypass:
        allowed_sources.append("127.0.0.0/8")
    values = {
        "PID": _quote_path(runtime / "nginx.pid"), "TEMP": _quote_path(runtime / "body"),
        "PROXY_TEMP": _quote_path(runtime / "proxy"),
        "LISTEN": f"{config.network.ingress_ipv4}:{config.network.ingress_port}",
        "HTTPS_ENTRY": "https://" + canonical_https_authority(
            f"{config.network.ingress_ipv4}:{config.network.ingress_port}"
        ),
        "HOSTS": "\n        ".join(
            f'"{host}" 1;'
            for authority in config.network.allowed_hosts
            for host in ((authority, authority + ":443") if config.network.ingress_port == 443 else (authority,))
        ),
        "LAN": "\n        ".join(f"allow {cidr};" for cidr in allowed_sources),
        "LAN_GEO": "\n        ".join(f"{cidr} 1;" for cidr in allowed_sources),
        "CERT": _quote_path(config.tls.certificate_path), "KEY": _quote_path(config.tls.private_key_path),
        "API_PROXY": proxy, "SPECIAL_PROXY": special_proxy, "FRONTEND_PORT": str(frontend_port),
        "BODY_MAX": str(config.gateway.max_body_bytes), "LOGIN_MAX": str(config.login.max_body_bytes),
    }
    for key, value in values.items():
        template_text = template_text.replace("@@" + key + "@@", value)
    return template_text
