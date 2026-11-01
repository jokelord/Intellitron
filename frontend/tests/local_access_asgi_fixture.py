"""Test-only real ASGI boundary for the production Next proxy (no Web materials)."""
from pathlib import Path
import json
import socket
import sys
import tempfile

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from backend.api.auth import router
from backend.security.config import SecurityConfig
from backend.security.middleware import AccessSecurityMiddleware
from backend.security.sessions import AccessSecurityRuntime


with tempfile.TemporaryDirectory(prefix="llm-local-next-asgi-") as directory:
    private = Path(directory)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    backend_port = sock.getsockname()[1]
    frontend_port = int(sys.argv[1])
    config = SecurityConfig.model_validate({
        "network": {"ingress_ipv4": "192.168.1.88", "ingress_port": 8443,
                    "allowed_lan_cidrs": ["192.168.1.0/24"],
                    "allowed_hosts": ["192.168.1.88:8443"],
                    "allowed_origins": ["https://192.168.1.88:8443"]},
        "access": {"bypass_ips": [], "credentials_file": private / "absent-credentials.yaml"},
        "gateway": {"shared_secret_file": private / "absent-gateway.key"},
        "sessions": {}, "login": {},
        "tls": {"enabled": True, "subject_alt_names": ["192.168.1.88"],
                "ca_certificate_path": private / "absent-ca.crt",
                "certificate_path": private / "absent-server.crt",
                "private_key_path": private / "absent-server.key"},
    })
    app = FastAPI()
    runtime = AccessSecurityRuntime.from_config(
        config, local_frontend_port=frontend_port,
        local_backend_port=backend_port, allow_local_only=True,
    )
    assert not runtime.gateway_ready
    app.state.access_security_runtime = runtime
    app.include_router(router)
    app.add_middleware(AccessSecurityMiddleware)

    @app.get("/config")
    async def configuration():
        return {"server": {"port": backend_port}, "marker": "real-asgi-local-config"}

    @app.post("/v1/chat/completions")
    async def stream(request: Request):
        payload = await request.json()
        async def events():
            yield "data: " + json.dumps({"echo": payload["message"]}) + "\n\n"
            yield "data: [DONE]\n\n"
        return StreamingResponse(events(), media_type="text/event-stream")

    @app.post("/v1/process-image-binary")
    @app.post("/v1/process-image")
    @app.post("/v1/compact/run")
    async def large_body(request: Request):
        return {"bytes": len(await request.body())}

    class FixtureServer(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            print(json.dumps({"port": backend_port}), flush=True)

    server = FixtureServer(uvicorn.Config(app, proxy_headers=False, log_level="error"))
    server.run(sockets=[sock])
