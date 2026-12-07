import asyncio
import logging
import os
from pathlib import Path
import pty
import re
from types import SimpleNamespace

from backend.retrieval import index_progress
from backend.retrieval.config import ChunkingConfig, LocalMemoryConfig, load_local_memory_config
from backend.retrieval.corpus import IndexFileProgress
from backend.retrieval.embedding import LocalEmbeddingEncoder
from backend.retrieval.local_memory import LocalMemoryService
from test_local_memory_core import OfflineEncoder


def test_deployed_local_memory_prefers_cuda():
    root = Path(__file__).resolve().parents[1]
    config = load_local_memory_config(root / 'config/config-local-memory.yaml', root)
    assert (config.embedding.device, config.embedding.dtype, config.embedding.batch_size) == ('cuda', 'auto', 128)
    assert config.retrieval.include_source_paths is True
    assert config.retrieval.clear_historical_memories is False


def test_cuda_oom_retries_in_order_with_smaller_batches():
    class CudaOOM(RuntimeError):
        pass

    attempts, cleared = [], []

    def encode(batch):
        attempts.append(batch)
        if len(batch) > 2:
            raise CudaOOM()
        return [[text] for text in batch]

    encoder = LocalEmbeddingEncoder.__new__(LocalEmbeddingEncoder)
    encoder.device = 'cuda:0'
    encoder.document_prefix = ''
    encoder._effective_batch_size = 4
    encoder._encode_batch = encode
    encoder._torch = SimpleNamespace(cuda=SimpleNamespace(
        OutOfMemoryError=CudaOOM, empty_cache=lambda: cleared.append(True),
    ))
    assert list(encoder.encode_document_batches(list('abcde'))) == [[['a'], ['b']], [['c'], ['d']], [['e']]]
    assert attempts == [list('abcd'), list('ab'), list('cd'), ['e']]
    assert cleared == [True]
    assert encoder.encode_documents(list('fgh')) == [['f'], ['g'], ['h']]
    assert attempts[-2:] == [list('fg'), ['h']]


def test_startup_reports_actual_chunk_progress_and_completion(tmp_path, caplog):
    async def scenario():
        config = LocalMemoryConfig(chunking=ChunkingConfig(max_chars=16, overlap_chars=0))
        source = tmp_path / config.source_dir
        source.mkdir(parents=True)
        (source / 'private-source.md').write_text('synthetic text\n' * 30)
        encoder = OfflineEncoder()
        service = LocalMemoryService(config, project_root=tmp_path, encoder=encoder)
        await service.start()
        try:
            await asyncio.wait_for(service._startup_task, timeout=10)
            assert service.status_snapshot()['status'] == 'ready'
            expected = service.status_snapshot()['indexed_chunks']
            assert expected > config.embedding.batch_size
            assert encoder.calls == expected
        finally:
            await service.shutdown()
        return expected

    with caplog.at_level(logging.INFO, logger='backend.retrieval.local_memory'):
        count = asyncio.run(scenario())
    messages = [record.getMessage() for record in caplog.records]
    assert any(f'向量编码 0/{count}' in message for message in messages)
    assert any(f'写入索引 {count}/{count}' in message for message in messages)
    assert '本地记忆加载完成' in messages[-1]
    assert all('private-source' not in message for message in messages)


def test_tty_progress_keeps_concurrent_backend_logs_on_their_own_line(monkeypatch):
    class ReadOnlyStreamHandler(logging.StreamHandler):
        def __init__(self, stream):
            logging.Handler.__init__(self)
            self._stream = stream

        @property
        def stream(self):
            return self._stream

    terminal, slave = pty.openpty()
    try:
        with os.fdopen(os.dup(slave), 'w', encoding='utf-8') as stream:
            monkeypatch.setattr(index_progress, 'sys', SimpleNamespace(stdout=stream, stderr=stream))
            monkeypatch.setenv('TERM', 'xterm')
            logger = logging.Logger('test.local_memory.startup')
            backend_logger = logging.getLogger('test.local_memory.terminal')
            handler = logging.StreamHandler(stream)
            backend_handler = logging.StreamHandler(stream)
            fixed_logger = logging.getLogger('test.local_memory.fixed_terminal')
            fixed_handler = ReadOnlyStreamHandler(stream)
            fixed_logger.addHandler(fixed_handler)
            logger.addHandler(handler)
            backend_logger.addHandler(backend_handler)
            progress = index_progress.IndexProgress(logger, 1)
            try:
                progress.update(1, IndexFileProgress('splitting'))
                progress.update(1, IndexFileProgress('encoding', total=8))
                logger.warning('STARTUP WARNING')
                backend_logger.warning('INDEPENDENT BACKEND WARNING')
                progress.update(1, IndexFileProgress('writing', 8, 8))
            finally:
                progress.close()
                logger.removeHandler(handler)
                backend_logger.removeHandler(backend_handler)
                fixed_logger.removeHandler(fixed_handler)
            assert handler.stream is stream and backend_handler.stream is stream
            rendered = os.read(terminal, 16384).decode()
    finally:
        os.close(slave)
        os.close(terminal)
    plain = re.sub(r'\x1b\[[0-9;?]*[A-Za-z]', '', rendered)
    for message in ('STARTUP WARNING', 'INDEPENDENT BACKEND WARNING'):
        assert re.search(rf'(?:^|[\r\n]){message}\r?\n', plain)
    assert '8/8' in plain
