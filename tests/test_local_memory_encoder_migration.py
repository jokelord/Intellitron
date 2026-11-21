"""Model-specific token limits and zvec migrations against synthetic corpora."""
import asyncio
from dataclasses import replace
import json

import pytest

from backend.retrieval.config import LocalMemoryConfig
from backend.retrieval.local_memory import LocalMemoryService
from backend.retrieval.zvec_store import ZvecStore
from test_local_memory_core import OfflineEncoder


class WideEncoder(OfflineEncoder):
    fingerprint = 'wide-encoder'
    dimension = 1024
    document_prefix = ''
    query_prefix = 'Instruction: find references. Query: '
    max_input_tokens = 512

    def encode_documents(self, texts):
        self.calls += len(texts)
        return [self.encode_query('') for _ in texts]

    def encode_query(self, _text):
        return [1.0] + [0.0] * (self.dimension - 1)


def source_and_config(tmp_path):
    source = tmp_path / 'synthetic-notes'
    source.mkdir()
    config = LocalMemoryConfig(source_dir=source.name, state_dir='synthetic-index')
    return source, replace(config, indexing=replace(config.indexing, refresh_interval_seconds=0))


async def query(service, text):
    return await service.prepare_user_turn(text, enabled=True, context_validator=lambda _: True)


def test_zvec_reopen_discovers_dimension_and_rejects_mismatch(tmp_path):
    path = tmp_path / 'collection'
    ZvecStore(path, dimension=1024).close()
    reopened = ZvecStore(path)
    try:
        assert reopened.dimension == 1024
    finally:
        reopened.close()
    with pytest.raises(ValueError, match='dimension'):
        ZvecStore(path, dimension=384)
    ZvecStore(path, dimension=1024).close()  # A rejected open must release the native lock.


def test_service_uses_selected_prefixes_and_token_limit(tmp_path):
    source, config = source_and_config(tmp_path)
    (source / 'note.md').write_text('synthetic text to split at the embedding model token budget')

    class LimitedEncoder(OfflineEncoder):
        query_prefix = 'query template: '
        document_prefix = 'input: '
        max_input_tokens = 20
        document_inputs = []
        query_inputs = []

        def encode_documents(self, texts):
            self.document_inputs.extend(texts)
            assert all(len(self.tokenizer.encode(self.document_prefix + text, add_special_tokens=True))
                       <= self.max_input_tokens for text in texts)
            return super().encode_documents(texts)

        def encode_query(self, text):
            self.query_inputs.append(text)
            return super().encode_query(text)

    async def scenario():
        encoder = LimitedEncoder()
        service = LocalMemoryService(config, project_root=tmp_path, encoder=encoder)
        await service.start()
        try:
            await service._startup_task
            assert service.status_snapshot()['status'] == 'ready'
            assert len(encoder.document_inputs) > 1
            assert (await query(service, 'ab')).status == 'matched'
            assert (await query(service, 'abc')).status == 'query_too_long'
            assert encoder.query_inputs == ['ab']
        finally:
            await service.shutdown()

    asyncio.run(scenario())


def test_service_migrates_vector_dimensions_and_keeps_old_generation_on_failure(tmp_path):
    source, narrow_config = source_and_config(tmp_path)
    (source / 'note.md').write_text('synthetic reference')
    wide_config = replace(narrow_config, embedding=replace(narrow_config.embedding, dimension=0))
    manifest_path = tmp_path / 'synthetic-index/manifest.json'

    class FailingWideEncoder(WideEncoder):
        def encode_documents(self, texts):
            raise RuntimeError('synthetic encoding failure')

    async def boot(config, encoder, status):
        service = LocalMemoryService(config, project_root=tmp_path, encoder=encoder)
        await service.start()
        await service._startup_task
        snapshot = service.status_snapshot()
        if snapshot['status'] != status:
            await service.shutdown()
            pytest.fail(f'expected {status}, got {snapshot}')
        return service

    async def scenario():
        old = await boot(narrow_config, OfflineEncoder(), 'ready')
        try:
            assert old._corpus.store.dimension == 384
            previous_bytes = manifest_path.read_bytes()
            previous = json.loads(previous_bytes)
        finally:
            await old.shutdown()

        broken = await boot(wide_config, FailingWideEncoder(), 'degraded')
        try:
            assert not broken.status_snapshot()['available']
            assert broken._corpus.store.dimension == 1024
            assert manifest_path.read_bytes() == previous_bytes
        finally:
            await broken.shutdown()
        old_path = manifest_path.parent / 'collections' / previous['fingerprint']
        ZvecStore(old_path, dimension=384, create=False).close()

        wide = await boot(wide_config, WideEncoder(), 'ready')
        try:
            wider = json.loads(manifest_path.read_bytes())
            assert wider['fingerprint'] != previous['fingerprint']
            assert wide._corpus.store.dimension == 1024
            assert (await query(wide, 'reference')).memory_texts == ('synthetic reference',)
        finally:
            await wide.shutdown()

        same_encoder = WideEncoder()
        reopened = await boot(wide_config, same_encoder, 'ready')
        try:
            assert same_encoder.calls == 0
            assert reopened._corpus.store.dimension == 1024
            assert json.loads(manifest_path.read_bytes()) == wider
        finally:
            await reopened.shutdown()

        narrow = await boot(narrow_config, OfflineEncoder(), 'ready')
        try:
            assert narrow._corpus.store.dimension == 384
            assert json.loads(manifest_path.read_bytes())['fingerprint'] == previous['fingerprint']
            assert (await query(narrow, 'reference')).memory_texts == ('synthetic reference',)
        finally:
            await narrow.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize('change_encoder', [False, True])
def test_startup_with_missing_committed_collection_builds_only_selected_dimension(tmp_path, change_encoder):
    source, narrow_config = source_and_config(tmp_path)
    (source / 'note.md').write_text('synthetic reference')
    manifest_path = tmp_path / 'synthetic-index/manifest.json'

    async def scenario():
        old = LocalMemoryService(narrow_config, project_root=tmp_path, encoder=OfflineEncoder())
        await old.start()
        try:
            await old._startup_task
            assert old.status_snapshot()['status'] == 'ready'
            old._corpus._journal('a' * 64, {'kind': 'replace', 'old_ids': [], 'new_ids': ['b' * 64]})
        finally:
            await old.shutdown()
        old_fingerprint = json.loads(manifest_path.read_bytes())['fingerprint']
        old_path = manifest_path.parent / 'collections' / old_fingerprint
        old_path.rename(tmp_path / 'removed-collection')

        selected_config = (replace(narrow_config, embedding=replace(narrow_config.embedding, dimension=0))
                           if change_encoder else narrow_config)
        encoder = WideEncoder() if change_encoder else OfflineEncoder()
        service = LocalMemoryService(selected_config, project_root=tmp_path, encoder=encoder)
        await service.start()
        try:
            await service._startup_task
            assert service.status_snapshot()['status'] == 'ready'
            assert service._corpus.store.dimension == (1024 if change_encoder else 384)
            assert (await query(service, 'reference')).memory_texts == ('synthetic reference',)
            assert old_path.exists() == (not change_encoder)
            assert not list((manifest_path.parent / 'journal').glob('*.json'))
        finally:
            await service.shutdown()

    asyncio.run(scenario())


def test_service_refuses_reuse_when_committed_schema_dimension_is_wrong(tmp_path):
    source, config = source_and_config(tmp_path)
    (source / 'note.md').write_text('synthetic reference')
    manifest_path = tmp_path / 'synthetic-index/manifest.json'

    async def scenario():
        initial = LocalMemoryService(config, project_root=tmp_path, encoder=OfflineEncoder())
        await initial.start()
        try:
            await initial._startup_task
            assert initial.status_snapshot()['status'] == 'ready'
            manifest = manifest_path.read_bytes()
        finally:
            await initial.shutdown()

        collection = manifest_path.parent / 'collections' / json.loads(manifest)['fingerprint']
        collection.rename(tmp_path / 'previous-collection')
        ZvecStore(collection, dimension=1024).close()
        reopened = LocalMemoryService(config, project_root=tmp_path, encoder=OfflineEncoder())
        await reopened.start()
        try:
            await reopened._startup_task
            assert reopened.status_snapshot()['error_code'] == 'startup_failed'
            assert not reopened.status_snapshot()['available']
            assert manifest_path.read_bytes() == manifest
        finally:
            await reopened.shutdown()

    asyncio.run(scenario())
