"""All large-payload routes are bounded before JSON or multipart parsing."""
import pytest
from fastapi import FastAPI, File, Request, UploadFile
from fastapi.testclient import TestClient
from backend.vision.body_limit import VisionRequestBodyLimitMiddleware


@pytest.mark.parametrize("path", ["/v1/process-image", "/v1/process-image-binary", "/v1/compact/run"])
def test_large_payload_endpoint_declared_limit_is_enforced_before_endpoint(path):
    app = FastAPI()
    app.add_middleware(VisionRequestBodyLimitMiddleware, max_body_bytes=10)
    @app.post(path)
    async def endpoint(request: Request):
        return {"size": len(await request.body())}
    with TestClient(app) as client:
        assert client.post(path, content=b"x" * 10).status_code == 200
        response = client.post(path, content=b"x" * 11)
        assert response.status_code == 413


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/process-image", "/v1/process-image-binary", "/v1/compact/run"])
async def test_large_payload_endpoint_actual_chunked_limit_is_enforced(path):
    async def endpoint(scope, receive, send):
        while (await receive()).get("more_body"):
            pass
    middleware = VisionRequestBodyLimitMiddleware(endpoint, max_body_bytes=10)
    chunks = iter([{"type":"http.request", "body": b"x"*6, "more_body":True},
                   {"type":"http.request", "body":b"x"*5, "more_body":False}])
    sent = []
    async def receive(): return next(chunks)
    async def send(message): sent.append(message)
    await middleware({"type":"http", "method":"POST", "path":path, "headers":[]}, receive, send)
    assert sent[0]["status"] == 413


def test_multipart_limit_precedes_parser_and_endpoint(monkeypatch):
    import starlette.formparsers
    app = FastAPI()
    app.add_middleware(VisionRequestBodyLimitMiddleware, max_body_bytes=10)
    @app.post("/v1/process-image-binary")
    async def endpoint(file: UploadFile = File(...)):
        pytest.fail("oversized upload must not reach endpoint")
    def no_parse(*args, **kwargs):
        pytest.fail("declared oversized request must not initialize multipart parser")
    monkeypatch.setattr(starlette.formparsers.MultiPartParser, "__init__", no_parse)
    response = TestClient(app).post("/v1/process-image-binary", files={"file":("image.png", b"x"*11)})
    assert response.status_code == 413


def test_chunked_multipart_limit_is_413_before_file_upload_finishes():
    app = FastAPI()
    app.add_middleware(VisionRequestBodyLimitMiddleware, max_body_bytes=128)
    @app.post("/v1/process-image-binary")
    async def endpoint(file: UploadFile = File(...)):
        pytest.fail("oversized chunked upload must not reach endpoint")
    def body():
        yield b'--bound\r\nContent-Disposition: form-data; name="file"; filename="image.png"\r\nContent-Type: image/png\r\n\r\n'
        yield b"x" * 129
        yield b"\r\n--bound--\r\n"
    response = TestClient(app).post("/v1/process-image-binary", content=body(), headers={"Content-Type":"multipart/form-data; boundary=bound"})
    assert response.status_code == 413
