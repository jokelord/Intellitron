"""Tests for unified Rich terminal progress bars and transformers tqdm hooks."""
import io
import logging
import os
import pty
import re
import sys
from types import SimpleNamespace

import pytest

from backend.compact.tokenizer import TokenCounter
from backend.retrieval.config import EmbeddingConfig
from backend.retrieval.embedding import LocalEmbeddingEncoder
from backend.utils import terminal_progress
from backend.utils.terminal_progress import (
    _SHARED_PROGRESS,
    UnifiedTqdm,
    make_unified_tqdm_class,
    transformers_progress_hook,
)


def _strip_ansi(text: str) -> str:
    return re.sub(r'\x1b\[[0-9;?]*[A-Za-z]', '', text)


def test_transformers_progress_hook_renders_unified_pty_bar_and_preserves_logs(monkeypatch):
    import transformers.utils.logging as tlog

    monkeypatch.setattr(tlog, '_tqdm_active', True)
    terminal, slave = pty.openpty()
    try:
        with os.fdopen(os.dup(slave), 'w', encoding='utf-8') as stream:
            monkeypatch.setattr(sys, 'stdout', stream)
            monkeypatch.setattr(sys, 'stderr', stream)
            monkeypatch.setenv('TERM', 'xterm')
            owner_logger = logging.Logger('test.terminal_progress.owner')
            backend_logger = logging.getLogger('test.terminal_progress.backend')
            owner_handler = logging.StreamHandler(stream)
            backend_handler = logging.StreamHandler(stream)
            owner_logger.addHandler(owner_handler)
            backend_logger.addHandler(backend_handler)
            try:
                with transformers_progress_hook(scope='本地记忆', context='编码器', logger=owner_logger):
                    for step in tlog.tqdm(range(12), desc='Loading weights'):
                        if step == 5:
                            backend_logger.warning('CONCURRENT BACKEND LOG')
            finally:
                owner_logger.removeHandler(owner_handler)
                backend_logger.removeHandler(backend_handler)
            assert owner_handler.stream is stream
            assert backend_handler.stream is stream
            rendered = os.read(terminal, 32768).decode()
    finally:
        os.close(slave)
        os.close(terminal)

    plain = _strip_ansi(rendered)
    assert '本地记忆' in plain
    assert '编码器' in plain
    assert '加载权重' in plain
    assert '12/12' in plain
    assert '权重/s' in plain
    assert 'ETA' in plain
    assert '%|' not in plain
    assert re.search(r'(?:^|[\r\n])CONCURRENT BACKEND LOG\r?\n', plain)
    assert _SHARED_PROGRESS._live is None
    assert not _SHARED_PROGRESS._active_tasks


def test_transformers_progress_hook_non_tty_falls_back_to_info_logs(monkeypatch, caplog):
    import transformers.utils.logging as tlog

    monkeypatch.setattr(tlog, '_tqdm_active', True)
    non_tty = io.StringIO()
    monkeypatch.setattr(sys, 'stdout', non_tty)
    monkeypatch.setattr(sys, 'stderr', non_tty)
    owner_logger = logging.getLogger('test.terminal_progress.nontty')
    with caplog.at_level(logging.INFO, logger='test.terminal_progress.nontty'):
        with transformers_progress_hook(scope='本地记忆', context='编码器', logger=owner_logger):
            for _ in tlog.tqdm(range(5), desc='Loading weights'):
                pass

    messages = [record.getMessage() for record in caplog.records]
    assert any('本地记忆 · 编码器 · 加载权重 0/5' in message for message in messages)
    assert any('本地记忆 · 编码器 · 加载权重 5/5' in message for message in messages)
    assert non_tty.getvalue() == ''


def test_transformers_progress_hook_respects_disabled_and_empty_tqdm(monkeypatch, caplog):
    import transformers.utils.logging as tlog

    monkeypatch.setattr(tlog, '_tqdm_active', False)
    non_tty = io.StringIO()
    monkeypatch.setattr(sys, 'stdout', non_tty)
    monkeypatch.setattr(sys, 'stderr', non_tty)
    owner_logger = logging.getLogger('test.terminal_progress.disabled')
    with caplog.at_level(logging.INFO, logger='test.terminal_progress.disabled'):
        with transformers_progress_hook(scope='本地记忆', context='编码器', logger=owner_logger):
            assert list(tlog.tqdm(range(3), desc='Loading weights')) == [0, 1, 2]
            monkeypatch.setattr(tlog, '_tqdm_active', True)
            assert list(tlog.tqdm(range(2), desc='Loading weights', disable=True)) == [0, 1]

    assert not caplog.records


def test_transformers_progress_hook_restores_handlers_and_hook_on_exception(monkeypatch):
    import transformers.utils.logging as tlog

    monkeypatch.setattr(tlog, '_tqdm_active', True)
    sentinel_hook = lambda factory, args, kwargs: factory(*args, **kwargs)
    previous = tlog.set_tqdm_hook(sentinel_hook)
    terminal, slave = pty.openpty()
    try:
        with os.fdopen(os.dup(slave), 'w', encoding='utf-8') as stream:
            monkeypatch.setattr(sys, 'stdout', stream)
            monkeypatch.setattr(sys, 'stderr', stream)
            monkeypatch.setenv('TERM', 'xterm')
            owner_logger = logging.Logger('test.terminal_progress.exc')
            handler = logging.StreamHandler(stream)
            owner_logger.addHandler(handler)
            try:
                with pytest.raises(RuntimeError, match='boom'):
                    with transformers_progress_hook(scope='本地记忆', context='编码器', logger=owner_logger):
                        for item in tlog.tqdm(range(4), desc='Loading weights'):
                            if item == 1:
                                raise RuntimeError('boom')
            finally:
                owner_logger.removeHandler(handler)
            assert handler.stream is stream
            assert tlog._tqdm_hook is sentinel_hook
            assert _SHARED_PROGRESS._live is None
            assert not _SHARED_PROGRESS._active_tasks
    finally:
        tlog.set_tqdm_hook(previous)
        os.close(slave)
        os.close(terminal)


def test_transformers_progress_hook_is_noop_when_transformers_is_stub(monkeypatch):
    monkeypatch.setitem(sys.modules, 'transformers', SimpleNamespace())
    monkeypatch.delitem(sys.modules, 'transformers.utils', raising=False)
    monkeypatch.delitem(sys.modules, 'transformers.utils.logging', raising=False)
    with transformers_progress_hook(scope='本地记忆', context='编码器'):
        pass


def test_local_embedding_encoder_hooks_model_loading_on_pty(tmp_path, monkeypatch):
    import transformers
    import transformers.utils.logging as tlog

    model_dir = tmp_path / 'encoder'
    model_dir.mkdir()
    (model_dir / 'config.json').write_text('{}')
    (model_dir / 'tokenizer.json').write_text('{}')
    (model_dir / 'model.safetensors').write_bytes(b'weights')

    class FakeTokenizer:
        model_max_length = 16
        pad_token_id = 0

    class FakeModel:
        config = SimpleNamespace(hidden_size=2, max_position_embeddings=16)

        def to(self, _device):
            return self

        def float(self):
            return self

        def eval(self):
            return self

    def fake_model_from_pretrained(_path, **_kwargs):
        for _ in tlog.tqdm(range(4), desc='Loading weights'):
            pass
        return FakeModel()

    monkeypatch.setattr(tlog, '_tqdm_active', True)
    monkeypatch.setattr(transformers.AutoTokenizer, 'from_pretrained', staticmethod(lambda *_a, **_k: FakeTokenizer()))
    monkeypatch.setattr(transformers.AutoModel, 'from_pretrained', staticmethod(fake_model_from_pretrained))
    monkeypatch.setitem(sys.modules, 'torch', SimpleNamespace())

    terminal, slave = pty.openpty()
    try:
        with os.fdopen(os.dup(slave), 'w', encoding='utf-8') as stream:
            monkeypatch.setattr(sys, 'stdout', stream)
            monkeypatch.setattr(sys, 'stderr', stream)
            monkeypatch.setenv('TERM', 'xterm')
            config = EmbeddingConfig(
                model_id=None,
                revision=None,
                local_model_path='encoder',
                device='cpu',
                dimension=0,
                pooling='auto',
                query_prefix=None,
                document_prefix=None,
            )
            encoder = LocalEmbeddingEncoder(config, tmp_path)
            assert encoder.dimension == 2
            rendered = os.read(terminal, 16384).decode()
    finally:
        os.close(slave)
        os.close(terminal)

    plain = _strip_ansi(rendered)
    assert '本地记忆' in plain
    assert '编码器' in plain
    assert '加载权重' in plain
    assert '4/4' in plain


def test_token_counter_hooks_tokenizer_loading(monkeypatch, caplog):
    import transformers
    import transformers.utils.logging as tlog

    monkeypatch.setattr(tlog, '_tqdm_active', True)
    non_tty = io.StringIO()
    monkeypatch.setattr(sys, 'stdout', non_tty)
    monkeypatch.setattr(sys, 'stderr', non_tty)

    def fake_tokenizer_from_pretrained(_path, **_kwargs):
        for _ in tlog.tqdm(range(3), desc='Converting tekken.json to tokenizer.json'):
            pass
        return SimpleNamespace(vocab_size=32)

    monkeypatch.setattr(transformers.AutoTokenizer, 'from_pretrained', staticmethod(fake_tokenizer_from_pretrained))
    with caplog.at_level(logging.INFO, logger='backend.compact.tokenizer'):
        counter = TokenCounter()
        counter._try_load_tokenizer('synthetic/tokenizer')

    assert counter._use_real_tokenizer is True
    assert any('分词器 · 转换词表 3/3' in record.getMessage() for record in caplog.records)


def test_unified_tqdm_handles_markup_brackets_and_byte_units(monkeypatch, caplog):
    terminal, slave = pty.openpty()
    try:
        with os.fdopen(os.dup(slave), 'w', encoding='utf-8') as stream:
            monkeypatch.setenv('TERM', 'xterm')
            tqdm_cls = make_unified_tqdm_class(scope='本地记忆', context='下载模型', stream=stream)
            lock = tqdm_cls.get_lock()
            tqdm_cls.set_lock(lock)
            with tqdm_cls(total=2048, desc='model.safetensors [1/2]', unit='B', unit_scale=True, name='hf.download') as bar:
                bar.update(1024)
                bar.update(1024)
            rendered = os.read(terminal, 16384).decode()
    finally:
        os.close(slave)
        os.close(terminal)

    plain = _strip_ansi(rendered)
    assert '本地记忆' in plain
    assert '下载模型' in plain
    assert 'model.safetensors [1/2]' in plain
    assert '2.0KB/2.0KB' in plain

    test_logger = logging.getLogger('test.terminal_progress.bytes')
    with caplog.at_level(logging.INFO, logger='test.terminal_progress.bytes'):
        with UnifiedTqdm(
            total=2048,
            desc='shard [1/2]',
            unit='B',
            unit_scale=True,
            scope='本地记忆',
            context='下载模型',
            logger=test_logger,
            stream=None,
        ) as bar:
            bar.update(2048)

    assert any('2.0KB/2.0KB' in record.getMessage() for record in caplog.records)
