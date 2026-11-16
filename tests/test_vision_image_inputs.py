import base64
import io
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import ExifTags, Image

from backend.agent.agent_runner import AgentRunner
from backend.api import chat


def make_jpeg(*, color="red", orientation=None):
    image = Image.new("RGB", (80, 40), color=color)
    output = io.BytesIO()
    if orientation is not None:
        exif = image.getexif()
        exif[ExifTags.Base.Orientation] = orientation
        image.save(output, format="JPEG", exif=exif)
    else:
        image.save(output, format="JPEG")
    return output.getvalue()


def data_url(payload):
    return "data:image/jpeg;base64," + base64.b64encode(payload).decode("ascii")


@pytest.fixture
def model():
    return SimpleNamespace(
        max_image_dimension=40,
        max_image_size=1024 * 1024,
        supported_formats="jpg,png,gif,webp",
    )


@pytest.fixture
def client(monkeypatch, model):
    monkeypatch.setattr(chat, "get_config", lambda: SimpleNamespace(model=model))
    monkeypatch.setattr(chat, "config", SimpleNamespace(model=model))
    app = FastAPI()
    app.include_router(chat.router)
    with TestClient(app) as client:
        yield client


@pytest.mark.parametrize(("dimension", "expected_size"), [(40, (20, 40)), (100, (40, 80))])
def test_upload_bakes_exif_orientation_into_pixels(client, model, dimension, expected_size):
    model.max_image_dimension = dimension
    response = client.post("/v1/process-image-binary", files={
        "file": ("portrait.jpg", make_jpeg(orientation=6), "image/jpeg"),
    })

    assert response.status_code == 200
    result = response.json()
    assert (result["width"], result["height"]) == expected_size
    with Image.open(io.BytesIO(base64.b64decode(result["image"].split(",", 1)[1]))) as image:
        assert image.size == expected_size
        assert image.getexif().get(ExifTags.Base.Orientation) in {None, 1}


def test_upload_preserves_valid_jpeg_bytes_when_no_processing_is_needed(client, model):
    model.max_image_dimension = 100
    original = make_jpeg()
    response = client.post("/v1/process-image-binary", files={
        "file": ("photo.jpg", original, "image/jpeg"),
    })

    assert response.status_code == 200
    assert response.json()["image"] == data_url(original)


def test_upload_rejects_truncated_jpeg_even_when_it_fits(client, model):
    model.max_image_dimension = 100
    response = client.post("/v1/process-image-binary", files={
        "file": ("truncated.jpg", make_jpeg()[:-2], "image/jpeg"),
    })

    assert response.status_code == 400
    assert "image" not in response.json()


@pytest.mark.parametrize("image_format", ["PNG", "WEBP", "GIF"])
def test_upload_rejects_other_supported_images_missing_their_terminal_record(client, model, image_format):
    model.max_image_dimension = 100
    buffer = io.BytesIO()
    Image.new("RGB", (32, 16), "red").save(buffer, format=image_format)
    incomplete = buffer.getvalue()[:-1]
    extension = image_format.lower()

    response = client.post("/v1/process-image-binary", files={
        "file": (f"incomplete.{extension}", incomplete, f"image/{extension}"),
    })

    assert response.status_code == 400
    assert "image" not in response.json()


def test_upload_preserves_an_enabled_output_format_and_clamps_thin_image_dimensions(client, model):
    model.supported_formats = "png"
    buffer = io.BytesIO()
    Image.new("RGBA", (1, 80), (255, 0, 0, 0)).save(buffer, format="PNG")

    response = client.post("/v1/process-image-binary", files={
        "file": ("thin.png", buffer.getvalue(), "image/png"),
    })

    assert response.status_code == 200
    result = response.json()
    assert (result["width"], result["height"], result["format"]) == (1, 40, "png")
    with Image.open(io.BytesIO(base64.b64decode(result["image"].split(",", 1)[1]))) as image:
        assert image.getpixel((0, 0)) == (255, 255, 255)


def test_upload_enforces_configured_format_and_byte_limits(client, model):
    original = make_jpeg()
    upload = {"file": ("photo.jpg", original, "image/jpeg")}
    model.max_image_size = len(original) - 1
    assert client.post("/v1/process-image-binary", files=upload).status_code == 413

    model.max_image_size = len(original)
    model.supported_formats = "png"
    assert client.post("/v1/process-image-binary", files=upload).status_code == 400


def test_agent_skips_invalid_siblings_and_keeps_valid_jpeg_bytes(model):
    model.max_image_dimension = 100
    runner = SimpleNamespace(config=SimpleNamespace(model=model))
    first, last = make_jpeg(color="red"), make_jpeg(color="blue")
    urls = [data_url(first), data_url(b"broken"), data_url(last), data_url(first[:-2])]

    decoded = AgentRunner._decode_request_images(runner, urls)

    assert [image._pre_encoded_b64 for image in decoded] == [
        urls[0].split(",", 1)[1], urls[2].split(",", 1)[1],
    ]


def test_agent_normalizes_exif_before_resize(model):
    model.supported_formats = "jpeg"
    runner = SimpleNamespace(config=SimpleNamespace(model=model))
    decoded = AgentRunner._decode_request_images(runner, [data_url(make_jpeg(orientation=6))])

    assert len(decoded) == 1
    assert decoded[0].size == (20, 40)
    with Image.open(io.BytesIO(base64.b64decode(decoded[0]._pre_encoded_b64))) as image:
        assert image.size == (20, 40)
        assert image.getexif().get(ExifTags.Base.Orientation) in {None, 1}
