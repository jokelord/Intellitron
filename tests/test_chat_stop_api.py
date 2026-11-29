import asyncio
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from backend.api.chat import ChatStopRequest, stop_chat


def test_chat_stop_reports_targeted_provider_abort_failure():
    with (
        patch("backend.config.get_config") as mock_get_config,
        patch("backend.llm_service.abort_request_by_id", return_value=False),
    ):
        mock_get_config.return_value = MagicMock(
            sglang=MagicMock(host="127.0.0.1", port=30000)
        )
        with pytest.raises(HTTPException) as caught:
            asyncio.run(stop_chat(ChatStopRequest(request_id="req-chat-failed-stop")))

    assert caught.value.status_code == 502


@pytest.mark.asyncio
async def test_chat_stream_async_cancellation_passes_sglang_url_when_sglang_active():
    import threading
    from backend.config import get_config
    from backend.llm_service import LLMService, Message, SGLangProvider

    release_worker = threading.Event()

    class _SlowSGLangProvider(SGLangProvider):
        def is_loaded(self):
            return True

        def generate(self, **kwargs):
            def _chunks():
                yield {"content": "chunk-1"}
                release_worker.wait(timeout=2)
                yield {"content": "chunk-2"}
            return _chunks()

    cfg = get_config()
    service = LLMService(config=cfg)
    provider = _SlowSGLangProvider(cfg)
    provider._api_url = "http://127.0.0.1:30001/v1"
    service._provider = provider
    service._active_backend = "sglang"

    assert service.sglang_api_url == "http://127.0.0.1:30001"

    called = []

    def _capture_abort(request_id, sglang_url=None, **kwargs):
        called.append((request_id, sglang_url))
        release_worker.set()
        return True

    with patch("backend.llm_service.abort_request_by_id", side_effect=_capture_abort):
        stream = service.chat_stream_async(
            [Message(role="user", content="hello")],
            request_id="req-sglang-cancel",
        )
        first = await anext(stream)
        assert first == {"content": "chunk-1"}
        await stream.aclose()

    assert called == [("req-sglang-cancel", "http://127.0.0.1:30001")]


@pytest.mark.asyncio
async def test_chat_stream_async_cancellation_omits_sglang_url_when_vllm_active():
    import threading
    from backend.config import get_config
    from backend.llm_service import LLMService, Message, VLLMProvider

    release_worker = threading.Event()

    class _SlowVLLMProvider(VLLMProvider):
        def is_loaded(self):
            return True

        def generate(self, **kwargs):
            def _chunks():
                yield {"content": "chunk-1"}
                release_worker.wait(timeout=2)
                yield {"content": "chunk-2"}
            return _chunks()

    cfg = get_config()
    service = LLMService(config=cfg)
    provider = _SlowVLLMProvider(cfg)
    service._provider = provider
    service._active_backend = "vllm"

    assert service.sglang_api_url is None

    called = []

    def _capture_abort(request_id, sglang_url=None, **kwargs):
        called.append((request_id, sglang_url))
        release_worker.set()
        return True

    with patch("backend.llm_service.abort_request_by_id", side_effect=_capture_abort):
        stream = service.chat_stream_async(
            [Message(role="user", content="hello")],
            request_id="req-vllm-cancel",
        )
        first = await anext(stream)
        assert first == {"content": "chunk-1"}
        await stream.aclose()

    assert called == [("req-vllm-cancel", None)]
