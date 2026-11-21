"""Runtime refresh exercises real manifest and native zvec state with synthetic text."""
import asyncio
from dataclasses import replace
import json
import os
import threading

from backend.retrieval.config import LocalMemoryConfig
from backend.retrieval.local_memory import LocalMemoryService
from test_local_memory_core import OfflineEncoder


async def wait_for(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(.01)


def config_with_refresh(interval=1, **kwargs):
    config = LocalMemoryConfig(source_dir='synthetic-notes', state_dir='synthetic-index', **kwargs)
    return replace(config, indexing=replace(config.indexing, refresh_interval_seconds=interval))


def test_runtime_refresh_publishes_add_modify_delete_and_preserves_idle_manifest(tmp_path, caplog):
    async def scenario():
        source = tmp_path / 'synthetic-notes'
        source.mkdir()
        edited = source / 'update.md'
        removed = source / 'remove.md'
        edited.write_text('synthetic original')
        removed.write_text('synthetic removed')
        manifest_path = tmp_path / 'synthetic-index/manifest.json'
        config = config_with_refresh()
        encoder = OfflineEncoder()
        service = LocalMemoryService(config, project_root=tmp_path, encoder=encoder)
        await service.start()
        try:
            await service._startup_task
            assert service.status_snapshot()['status'] == 'ready'
            before = {item['source_path']: item for item in json.loads(manifest_path.read_bytes())['files'].values()}
            previous_stat = edited.stat()
            edited.write_text('synthetic modified')
            os.utime(edited, ns=(previous_stat.st_atime_ns, previous_stat.st_mtime_ns))
            (source / 'added.txt').write_text('synthetic added')
            removed.unlink()
            caplog.clear()
            await wait_for(lambda: any('删除 1' in record.getMessage() for record in caplog.records))
            after = {item['source_path']: item for item in json.loads(manifest_path.read_bytes())['files'].values()}
            assert set(after) == {'update.md', 'added.txt'}
            assert after['update.md']['revision_id'] != before['update.md']['revision_id']
            assert encoder.calls == 4
            assert all(not service._corpus.store.fetch_ids(item['chunk_ids']) for item in before.values())
            assert any('本地记忆同步完成' in record.getMessage() and '更新 1' in record.getMessage() for record in caplog.records)

            inode = manifest_path.stat().st_ino
            previous_sync = service.status_snapshot()['last_sync']
            caplog.clear()
            await wait_for(lambda: service.status_snapshot()['last_sync'] != previous_sync)
            assert manifest_path.stat().st_ino == inode
            assert encoder.calls == 4
            assert not caplog.records
        finally:
            await service.shutdown()

        reopened = LocalMemoryService(config, project_root=tmp_path, encoder=encoder)
        await reopened.start()
        try:
            await reopened._startup_task
            assert reopened.status_snapshot()['status'] == 'ready'
            assert manifest_path.stat().st_ino == inode
            assert encoder.calls == 4
        finally:
            await reopened.shutdown()

    caplog.set_level('INFO', logger='backend.retrieval.local_memory')
    asyncio.run(scenario())


def test_source_restored_to_committed_bytes_is_retrievable_without_refresh(tmp_path):
    async def scenario():
        source = tmp_path / 'synthetic-notes'
        source.mkdir()
        note = source / 'note.md'
        original = 'synthetic original'
        note.write_text(original)
        # Use sync-on-startup only so the original revision must become eligible again.
        service = LocalMemoryService(config_with_refresh(0), project_root=tmp_path, encoder=OfflineEncoder())
        await service.start()
        try:
            await service._startup_task
            async def query():
                return await service.prepare_user_turn('synthetic query', enabled=True, context_validator=lambda _: True)

            note.write_text('new content')
            assert (await query()).status == 'no_match'
            note.write_text(original)
            assert (await query()).memory_texts == (original,)
        finally:
            await service.shutdown()

    asyncio.run(scenario())


def test_first_generation_retries_after_source_directory_is_restored(tmp_path):
    async def scenario():
        config = config_with_refresh()
        service = LocalMemoryService(config, project_root=tmp_path, encoder=OfflineEncoder())
        await service.start()
        try:
            await service._startup_task
            assert not service.status_snapshot()['available']
            manifest_path = tmp_path / 'synthetic-index/manifest.json'
            assert json.loads(manifest_path.read_bytes())['fingerprint'] is None
            source = tmp_path / 'synthetic-notes'
            source.mkdir()
            (source / 'note.md').write_text('synthetic recovered')
            await wait_for(lambda: service.status_snapshot()['available'])
            assert service.status_snapshot()['status'] == 'ready'
            assert len(json.loads(manifest_path.read_bytes())['files']) == 1
        finally:
            await service.shutdown()

    asyncio.run(scenario())


def test_encoder_retry_rebuilds_unchanged_sources_for_new_fingerprint(tmp_path, monkeypatch):
    async def scenario():
        source = tmp_path / 'synthetic-notes'
        source.mkdir()
        (source / 'note.md').write_text('previously indexed synthetic memory')
        first = LocalMemoryService(config_with_refresh(0), project_root=tmp_path, encoder=OfflineEncoder())
        await first.start()
        try:
            await first._startup_task
            assert first.status_snapshot()['status'] == 'ready'
        finally:
            await first.shutdown()
        manifest = tmp_path / 'synthetic-index/manifest.json'
        previous = json.loads(manifest.read_bytes())
        replacement = OfflineEncoder()
        replacement.fingerprint = 'replacement-test-encoder'
        attempts = 0

        def load_encoder(*_args):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise FileNotFoundError('synthetic temporary encoder failure')
            return replacement

        monkeypatch.setattr('backend.retrieval.local_memory.LocalEmbeddingEncoder', load_encoder)
        restarted = LocalMemoryService(config_with_refresh(), project_root=tmp_path)
        await restarted.start()
        try:
            await restarted._startup_task
            assert restarted.status_snapshot()['error_code'] == 'startup_failed'
            assert json.loads(manifest.read_bytes()) == previous
            await wait_for(lambda: restarted.status_snapshot()['status'] == 'ready')
            rebuilt = json.loads(manifest.read_bytes())
            assert rebuilt['fingerprint'] != previous['fingerprint']
            assert rebuilt['files'].keys() == previous['files'].keys()
            assert replacement.calls == 1
        finally:
            await restarted.shutdown()

    asyncio.run(scenario())


def test_replacement_clears_quarantine_for_obsolete_revision(tmp_path):
    async def scenario():
        source = tmp_path / 'synthetic-notes'
        source.mkdir()
        note = source / 'note.md'
        note.write_text('initial synthetic memory')
        config = config_with_refresh(0)
        service = LocalMemoryService(config, project_root=tmp_path, encoder=OfflineEncoder())
        await service.start()
        try:
            await service._startup_task
            previous = next(iter(service._corpus.committed_manifest['files'].values()))
            service._corpus.store.delete(previous['chunk_ids'])
        finally:
            await service.shutdown()

        note.write_text('replacement synthetic memory')
        reopened = LocalMemoryService(config, project_root=tmp_path, encoder=OfflineEncoder())
        await reopened.start()
        try:
            await reopened._startup_task
            assert reopened.status_snapshot()['status'] == 'ready'
            assert not reopened._corpus.quarantined
            record = next(iter(reopened._corpus.committed_manifest['files'].values()))
            assert record['revision_id'] != previous['revision_id']
        finally:
            await reopened.shutdown()

    asyncio.run(scenario())


def test_runtime_refresh_replays_cleanup_after_durable_publication(tmp_path, monkeypatch, caplog):
    async def scenario():
        source = tmp_path / 'synthetic-notes'
        source.mkdir()
        note = source / 'note.md'
        note.write_text('initial synthetic memory')
        index = tmp_path / 'synthetic-index'
        manifest = index / 'manifest.json'
        encoder = OfflineEncoder()
        service = LocalMemoryService(config_with_refresh(), project_root=tmp_path, encoder=encoder)
        await service.start()
        try:
            await service._startup_task
            old_ids = set(next(iter(json.loads(manifest.read_bytes())['files'].values()))['chunk_ids'])
            delete = service._corpus.store.delete
            failed = False

            def fail_first_obsolete_cleanup(ids):
                nonlocal failed
                if not failed and old_ids.intersection(ids):
                    failed = True
                    raise OSError('synthetic cleanup failure')
                return delete(ids)

            monkeypatch.setattr(service._corpus.store, 'delete', fail_first_obsolete_cleanup)
            note.write_text('replacement synthetic memory')
            await wait_for(lambda: service.status_snapshot()['status'] == 'degraded')
            assert service.status_snapshot()['available']
            assert list((index / 'journal').glob('*.json'))
            record = next(iter(json.loads(manifest.read_bytes())['files'].values()))
            assert set(record['chunk_ids']).isdisjoint(old_ids)
            assert any('同步未完成' in log.getMessage() and '更新 1' in log.getMessage() for log in caplog.records)
            published_inode = manifest.stat().st_ino

            await wait_for(lambda: service.status_snapshot()['status'] == 'ready')
            assert not list((index / 'journal').glob('*.json'))
            assert service._corpus.store.all_ids() == set(record['chunk_ids'])
            assert manifest.stat().st_ino == published_inode
            assert encoder.calls == 2
        finally:
            await service.shutdown()

    caplog.set_level('INFO', logger='backend.retrieval.local_memory')
    asyncio.run(scenario())


def test_runtime_refresh_yields_between_files_for_queued_query(tmp_path, monkeypatch):
    async def scenario():
        source = tmp_path / 'synthetic-notes'
        source.mkdir()
        for name in ('a.md', 'b.md'):
            (source / name).write_text('synthetic original')
        (source / 'stable.md').write_text('stable synthetic reference')
        service = LocalMemoryService(config_with_refresh(), project_root=tmp_path, encoder=OfflineEncoder())
        await service.start()
        first_file = threading.Event()
        allow_finish = threading.Event()
        order = []
        try:
            await service._startup_task
            old_sync = service.status_snapshot()['last_sync']
            index_file_steps = service._corpus.index_file_steps
            search = service._corpus.search

            def controlled_index(relative, snapshot, batch_size):
                if relative == 'a.md':
                    first_file.set()
                    assert allow_finish.wait(3)
                order.append(relative)
                yield from index_file_steps(relative, snapshot, batch_size)

            def observe_search(*args):
                order.append('query')
                return search(*args)

            monkeypatch.setattr(service._corpus, 'index_file_steps', controlled_index)
            monkeypatch.setattr(service._corpus, 'search', observe_search)
            for name in ('a.md', 'b.md'):
                (source / name).write_text('synthetic updated')
            await wait_for(first_file.is_set)
            query = asyncio.create_task(service.prepare_user_turn('synthetic query', enabled=True,
                                                                  context_validator=lambda _: True))
            await asyncio.sleep(0)  # Let the query submit to the serial executor while the first file is blocked.
            allow_finish.set()
            assert (await query).status == 'matched'
            await wait_for(lambda: service.status_snapshot()['last_sync'] != old_sync)
            assert order == ['a.md', 'query', 'b.md']
        finally:
            allow_finish.set()
            await service.shutdown()

    asyncio.run(scenario())


def test_runtime_refresh_yields_between_batches_of_one_file(tmp_path, monkeypatch):
    async def scenario():
        source = tmp_path / 'synthetic-notes'
        source.mkdir()
        changed = source / 'changed.md'
        changed.write_text('synthetic original')
        (source / 'stable.md').write_text('stable synthetic reference')
        config = config_with_refresh()
        config = replace(config, chunking=replace(config.chunking, max_chars=60, overlap_chars=0),
                         embedding=replace(config.embedding, batch_size=2))
        encoder = OfflineEncoder()
        service = LocalMemoryService(config, project_root=tmp_path, encoder=encoder)
        await service.start()
        first_batch = threading.Event()
        allow_finish = threading.Event()
        order = []
        try:
            await service._startup_task
            old_sync = service.status_snapshot()['last_sync']
            encode = encoder.encode_documents
            search = service._corpus.search

            def observe_encoding(texts):
                if not first_batch.is_set():
                    first_batch.set()
                    assert allow_finish.wait(3)
                order.append('batch')
                return encode(texts)

            def observe_search(*args):
                order.append('query')
                return search(*args)

            monkeypatch.setattr(encoder, 'encode_documents', observe_encoding)
            monkeypatch.setattr(service._corpus, 'search', observe_search)
            changed.write_text('synthetic updated line\n' * 20)
            await wait_for(first_batch.is_set)
            query = asyncio.create_task(service.prepare_user_turn('synthetic query', enabled=True,
                                                                  context_validator=lambda _: True))
            await asyncio.sleep(0)
            allow_finish.set()
            assert (await query).memory_texts == ('stable synthetic reference',)
            await wait_for(lambda: service.status_snapshot()['last_sync'] != old_sync)
            assert order[:3] == ['batch', 'query', 'batch']
        finally:
            allow_finish.set()
            await service.shutdown()

    asyncio.run(scenario())
