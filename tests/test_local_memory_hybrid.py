import asyncio
from collections.abc import Iterator
from dataclasses import asdict, replace
from datetime import datetime, timezone
import json

import pytest

from backend.retrieval.config import LocalMemoryConfig, RetrievalConfig, load_local_memory_config
from backend.retrieval.corpus import digest
from backend.retrieval.decoding import decoding_fingerprint
from backend.retrieval.lexical import LEXICAL_INDEX_VERSION
from backend.retrieval.local_memory import LocalMemoryService
from backend.retrieval.zvec_store import ZvecStore


ACTIVE = 'a' * 64
STAGED = 'b' * 64


class SyntheticEncoder:
    fingerprint = 'hybrid-test-encoder'

    class Tokenizer:
        def encode(self, text, *, add_special_tokens):
            return list(text)

    tokenizer = Tokenizer()
    query_vector = [1.0] + [0.0] * 383
    orthogonal_vector = [0.0, 1.0] + [0.0] * 382

    def encode_query(self, _text):
        return self.query_vector

    def encode_documents(self, texts):
        return [self.query_vector if '紫色齿轮' in text else self.orthogonal_vector for text in texts]


def row(chunk_id, text, *, revision=ACTIVE, vector=(1.0, 0.0)):
    return dict(id=chunk_id, file_id='c' * 64, revision_id=revision, source_path='synthetic.txt',
                text=text, heading='', start_line=1, end_line=1, ordinal=0, embedding=vector)


@pytest.fixture
def store(tmp_path) -> Iterator[ZvecStore]:
    store = ZvecStore(tmp_path / 'index', dimension=2)
    try:
        yield store
    finally:
        store.close()


def test_native_lexical_retrieval_preserves_exact_compound_evidence_and_revision_filter(store):
    raw = 'Pump ZX chassis 0042 is ready. 新配方松林已交接。'
    store.insert([
        row('target', raw, vector=(0.0, 1.0)),
        row('wrong-id', 'Pump ZX chassis 0043 is ready.'),
        row('staged', 'ZX-42 ZX-42 松林 松林', revision=STAGED),
        row('punctuation-only', '---!?'),
    ])

    assert store.search_lexical('ＺＸ-42', {ACTIVE}, 1)[0]['id'] == 'target'
    hits = store.search_lexical('松林', {ACTIVE}, 1)
    assert [(hit['id'], hit['text']) for hit in hits] == [('target', raw)]
    assert hits[0]['score'] > 0
    assert store.search_lexical('() * ^ +', {ACTIVE}, 1) == []
    assert store.search_lexical('ＺＸ-42', set(), 1) == []
    with pytest.raises(ValueError, match='revision ID'):
        store.search_lexical('ＺＸ-42', {"a') or 1=1"}, 1)
    assert store.fetch_rows(['target'])[0]['text'] == raw
    assert store.search([0.0, 1.0], {ACTIVE}, 1)[0]['id'] == 'target'


@pytest.mark.parametrize('query', ['10月6日 发生了什么', '十月六日 发生了什么'])
def test_short_ordered_features_recall_mixed_format_chat_over_question_wording(store, query):
    store.insert([
        row('october', '2025-10-06 09:12:31 林同学\n码头北门集合，记得带上手套。\n'
                       '2025-10-06 16:25:07 周同学\n蓝色帆船今天修好了，周末试航。'),
        row('sep-6', '2025-09-06 09:15:10 林同学\n昨天小区停电，你知道整件事是怎么发生的吗？\n'
                     '2025-09-06 10:02:34 周同学\n物业说线路故障，已经恢复供电。'),
        row('sep-18', '2025年9月18日 18:07 小吴\n能说一下昨晚发生了什么吗？\n公交车在路口等了很久。'),
        row('sep-20', '2025年9月20日 21:15 小程\n今天发生了什么？怎么群里这么热闹？\n停车场积水了。'),
        row('sep-21', '2025年9月21日 18:07 小赵\n周末发生了什么有意思的事情？\n大家去看了露天电影。'),
        row('sep-22', '2025年9月22日 15:23 小李\n昨晚发生了什么？怎么群里突然聊这个？\n广场下了大雨。'),
    ])

    hits = store.search_lexical(query, {ACTIVE}, 3)
    assert 'october' in {hit['id'] for hit in hits}


def test_exact_zero_padding_remains_discriminative(store):
    store.insert([row('padded', '编号 ZX-0042'), row('plain', '编号 ZX-42')])
    assert store.search_lexical('ZX-0042', {ACTIVE}, 1)[0]['id'] == 'padded'
    assert store.search_lexical('ZX-42', {ACTIVE}, 1)[0]['id'] == 'plain'


def test_unicode_numeric_codepoint_aliases_retrieve_noncalendar_identifiers(store):
    store.insert([
        row('six', 'Warehouse ZX chassis 0006 passed calibration.'),
        row('nine', 'Warehouse ZX chassis 0009 passed calibration.'),
    ])
    assert [hit['id'] for hit in store.search_lexical('六', {ACTIVE}, 2)] == ['six']
    assert store.search_lexical('ＺＸ-六', {ACTIVE}, 1)[0]['id'] == 'six'


def test_native_lexical_index_survives_flush_reopen_and_delete(tmp_path):
    path = tmp_path / 'index'
    writer = ZvecStore(path, dimension=2)
    try:
        writer.insert([row('match', 'Hydraulic junction AB 0042'), row('other', 'A copper bend')])
        writer.flush()
    finally:
        writer.close()

    reopened = ZvecStore(path, dimension=2)
    try:
        assert [hit['id'] for hit in reopened.search_lexical('AB 42', {ACTIVE}, 2)] == ['match']
        reopened.delete(['match'])
        reopened.flush()
        assert reopened.search_lexical('AB 42', {ACTIVE}, 2) == []
    finally:
        reopened.close()


@pytest.mark.parametrize(('setting', 'value'), [
    ('lexical_weight', -1), ('lexical_weight', True), ('lexical_weight', float('nan')),
    ('lexical_weight', float('inf')), ('fusion_rank_constant', 0), ('fusion_rank_constant', 1.5),
    ('min_lexical_coverage', -0.1), ('min_lexical_coverage', 1.1), ('min_lexical_coverage', float('nan')),
])
def test_retrieval_config_rejects_invalid_fusion_parameters(tmp_path, setting, value):
    config = LocalMemoryConfig()
    config = replace(config, retrieval=replace(config.retrieval, **{setting: value}))
    with pytest.raises(ValueError, match=setting):
        config.validate(tmp_path)


@pytest.mark.parametrize(('setting', 'expected'), [
    ('{}', 'hybrid'),
    ('{ranking_mode: vector}', 'vector'),
    ('{ranking_mode: 纯向量排名}', 'vector'),
    ('{ranking_mode: missing-mode}', 'hybrid'),
    ('{ranking_mode: ""}', 'hybrid'),
    ('{ranking_mode: null}', 'hybrid'),
    ('{ranking_mode: false}', 'hybrid'),
    ('{ranking_mode: 17}', 'hybrid'),
    ('{ranking_mode: [vector]}', 'hybrid'),
    ('{ranking_mode: {mode: vector}}', 'hybrid'),
    ('{ranking_mode: hybrid}', 'hybrid'),
    ('{ranking_mode: 混合排名}', 'hybrid'),
])
def test_yaml_ranking_mode_uses_hybrid_when_missing_or_invalid(tmp_path, setting, expected):
    path = tmp_path / 'memory.yaml'
    path.write_text(f'local_memory:\n  retrieval: {setting}\n')
    assert load_local_memory_config(path, tmp_path).retrieval.ranking_mode == expected


def test_direct_ranking_mode_configuration_is_normalized():
    assert RetrievalConfig().ranking_mode == 'hybrid'
    assert RetrievalConfig(ranking_mode=['vector']).ranking_mode == 'hybrid'
    assert RetrievalConfig(ranking_mode='纯向量排名').ranking_mode == 'vector'


def test_ranking_mode_switches_recall_and_reuses_existing_index(tmp_path, monkeypatch):
    source = tmp_path / 'synthetic-notes'
    source.mkdir()
    exact_text = 'Pump unit ZX chassis 0042 has a bronze impeller.'
    semantic_text = '紫色齿轮推动机关。'
    (source / 'device.txt').write_text(exact_text)
    (source / 'mechanism.md').write_text(semantic_text)
    base = LocalMemoryConfig(source_dir='synthetic-notes', state_dir='synthetic-index')
    base = replace(base, indexing=replace(base.indexing, refresh_interval_seconds=0))
    manifest_path = tmp_path / base.state_dir / 'manifest.json'

    async def retrieve(retrieval):
        config = replace(base, retrieval=retrieval)
        service = LocalMemoryService(config, project_root=tmp_path, encoder=SyntheticEncoder())
        await service.start()
        try:
            await asyncio.wait_for(service._startup_task, 10)
            lexical_calls = []
            search_lexical = service._corpus.store.search_lexical

            def tracked_search(text, revisions, topk):
                lexical_calls.append(text)
                return search_lexical(text, revisions, topk)

            with monkeypatch.context() as patch:
                patch.setattr(service._corpus.store, 'search_lexical', tracked_search)
                result = await service.prepare_user_turn('ZX-42', enabled=True, context_validator=lambda _: True)
            return result.memory_texts, lexical_calls
        finally:
            await service.shutdown()

    async def scenario():
        vector = replace(base.retrieval, lexical_weight=1.75, ranking_mode='纯向量排名')
        assert await retrieve(vector) == ((semantic_text,), [])
        existing = manifest_path.read_bytes(), manifest_path.stat().st_ino

        hybrid = base.retrieval
        texts, calls = await retrieve(hybrid)
        assert set(texts) == {semantic_text, exact_text}
        assert calls == ['ZX-42']
        assert (manifest_path.read_bytes(), manifest_path.stat().st_ino) == existing

        assert await retrieve(replace(hybrid, lexical_weight=0)) == ((semantic_text,), [])
        assert (manifest_path.read_bytes(), manifest_path.stat().st_ino) == existing

    asyncio.run(scenario())


def hybrid_config():
    base = LocalMemoryConfig(source_dir='synthetic-notes', state_dir='synthetic-index')
    return replace(base, indexing=replace(base.indexing, refresh_interval_seconds=0), retrieval=replace(
        base.retrieval, candidate_k=1, top_k=1, adjacent_distance=0, lexical_weight=1.25, ranking_mode='hybrid'))


def test_lexical_only_requires_sufficient_query_evidence(tmp_path):
    source = tmp_path / 'synthetic-notes'
    source.mkdir()
    text = 'the river flooded during spring rain'
    (source / 'weather.txt').write_text(text)

    async def scenario():
        service = LocalMemoryService(hybrid_config(), project_root=tmp_path, encoder=SyntheticEncoder())
        await service.start()
        try:
            await asyncio.wait_for(service._startup_task, 10)

            async def query(value):
                return await service.prepare_user_turn(value, enabled=True, context_validator=lambda _: True)

            assert (await query('Find the repair procedure for a malfunctioning hydraulic actuator')).status == 'no_match'
            assert (await query('river')).memory_texts == (text,)
        finally:
            await service.shutdown()

    asyncio.run(scenario())


def test_each_channel_can_recall_a_source_through_public_preparation(tmp_path, monkeypatch, caplog):
    source = tmp_path / 'synthetic-notes'
    source.mkdir()
    exact = source / 'device.txt'
    exact.write_text('Pump unit ZX chassis 0042 has a bronze impeller.')
    semantic_text = '紫色齿轮推动机关。'
    (source / 'mechanism.md').write_text(semantic_text)

    async def scenario():
        service = LocalMemoryService(hybrid_config(), project_root=tmp_path, encoder=SyntheticEncoder())
        await service.start()
        try:
            await asyncio.wait_for(service._startup_task, 10)

            async def query(text):
                return await service.prepare_user_turn(text, enabled=True, context_validator=lambda _: True)

            assert (await query('ZX-42')).memory_texts == (exact.read_text(),)
            assert (await query('How did the moving part engage?')).memory_texts == (semantic_text,)
            exact.write_text('The source revision changed.')
            assert (await query('ZX-42')).memory_texts == (semantic_text,)

            def failed_lexical(*args):
                raise RuntimeError('private native diagnostic')

            monkeypatch.setattr(service._corpus.store, 'search_lexical', failed_lexical)
            assert (await query('ZX-42')).memory_texts == (semantic_text,)
            assert 'RuntimeError' in caplog.text
            assert 'private native diagnostic' not in caplog.text
        finally:
            await service.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize('generation', ['dense', 'hybrid', 'chunking-v2'])
def test_existing_collection_migrates_atomically(tmp_path, generation):
    import zvec

    config = hybrid_config()
    encoder = SyntheticEncoder()
    source = tmp_path / config.source_dir
    source.mkdir()
    note = source / 'device.txt'
    text = 'Pump unit ZX chassis 0042 has a bronze impeller.'
    note.write_text(text)
    previous_identity = {
        'encoder': encoder.fingerprint, 'chunking': asdict(config.chunking),
        'decoding': decoding_fingerprint(config.decoding), 'schema': 1,
        'metric': 'IP', 'dimension': config.embedding.dimension,
    }
    legacy_hybrid = generation != 'dense'
    if legacy_hybrid:
        previous_identity['lexical_index'] = LEXICAL_INDEX_VERSION
    if generation == 'chunking-v2':
        previous_identity['chunking_version'] = 2
    previous_fingerprint = digest(json.dumps(previous_identity, sort_keys=True))
    state = tmp_path / config.state_dir
    collections = state / 'collections'
    collections.mkdir(parents=True)
    file_id = digest(note.name)
    revision_id = digest(file_id + digest(text) + previous_fingerprint)
    chunk_id = digest(file_id + revision_id + '0' + digest(text))
    old_collection = collections / previous_fingerprint
    fields = dict(file_id=file_id, revision_id=revision_id, source_path=note.name, text=text, heading='',
                  start_line=1, end_line=1, ordinal=0)
    if legacy_hybrid:
        previous = ZvecStore(old_collection, dimension=config.embedding.dimension)
        try:
            previous.insert([dict(fields, id=chunk_id, embedding=encoder.orthogonal_vector)])
            previous.flush()
        finally:
            previous.close()
    else:
        schema = zvec.CollectionSchema(name='agent_local_memory', fields=[
            zvec.FieldSchema('file_id', zvec.DataType.STRING, index_param=zvec.InvertIndexParam()),
            zvec.FieldSchema('revision_id', zvec.DataType.STRING, index_param=zvec.InvertIndexParam()),
            *[zvec.FieldSchema(name, zvec.DataType.STRING) for name in ('source_path', 'text', 'heading')],
            *[zvec.FieldSchema(name, zvec.DataType.INT64) for name in ('start_line', 'end_line', 'ordinal')],
        ], vectors=zvec.VectorSchema('embedding', zvec.DataType.VECTOR_FP32, config.embedding.dimension,
                                    index_param=zvec.FlatIndexParam(metric_type=zvec.MetricType.IP)))
        previous = zvec.create_and_open(str(old_collection), schema)
        try:
            status = previous.insert(zvec.Doc(id=chunk_id, fields=fields, vectors={'embedding': encoder.orthogonal_vector}))
            assert status.ok()
        finally:
            previous.close()
    manifest_path = state / 'manifest.json'
    metadata = note.stat()
    old_manifest = dict(schema_version=1, fingerprint=previous_fingerprint, files={file_id: dict(
        source_path=note.name, sha256=digest(text), size=metadata.st_size, mtime_ns=metadata.st_mtime_ns,
        revision_id=revision_id, indexed_at=datetime.now(timezone.utc).isoformat(), status='ready', chunk_ids=[chunk_id],
    )})
    manifest_path.write_text(json.dumps(old_manifest))
    previous_bytes = manifest_path.read_bytes()
    encoded = []
    encode_documents = encoder.encode_documents

    def record_rebuild(texts):
        assert manifest_path.read_bytes() == previous_bytes
        encoded.extend(texts)
        return encode_documents(texts)

    encoder.encode_documents = record_rebuild

    async def scenario():
        read_only = replace(config, sync_on_startup=False)
        service = LocalMemoryService(read_only, project_root=tmp_path, encoder=encoder)
        await service.start()
        try:
            await asyncio.wait_for(service._startup_task, 10)
            assert service.status_snapshot()['status'] == 'ready'
            assert manifest_path.read_bytes() == previous_bytes
            result = await service.prepare_user_turn('ZX-42', enabled=True, context_validator=lambda _: True)
            assert result.memory_texts == ((text,) if legacy_hybrid else ())
            assert not encoded
        finally:
            await service.shutdown()

        service = LocalMemoryService(config, project_root=tmp_path, encoder=encoder)
        await service.start()
        try:
            await asyncio.wait_for(service._startup_task, 10)
            current = json.loads(manifest_path.read_bytes())
            assert service.status_snapshot()['status'] == 'ready'
            assert current['fingerprint'] != previous_fingerprint
            assert current['files'][file_id]['chunk_ids'] != [chunk_id]
            previous = ZvecStore(old_collection, dimension=config.embedding.dimension)
            try:
                assert previous.fetch_rows([chunk_id]) == [dict(fields, id=chunk_id)]
            finally:
                previous.close()
            assert (collections / current['fingerprint']).is_dir()
            result = await service.prepare_user_turn('ZX-42', enabled=True, context_validator=lambda _: True)
            assert result.memory_texts == (text,)
            assert encoded == [text]
        finally:
            await service.shutdown()

        current_bytes = manifest_path.read_bytes()
        for reopened_config in (config, read_only):
            service = LocalMemoryService(reopened_config, project_root=tmp_path, encoder=encoder)
            await service.start()
            try:
                await asyncio.wait_for(service._startup_task, 10)
                assert service.status_snapshot()['status'] == 'ready'
                assert manifest_path.read_bytes() == current_bytes
                result = await service.prepare_user_turn('ZX-42', enabled=True, context_validator=lambda _: True)
                assert result.memory_texts == (text,)
                assert encoded == [text]
            finally:
                await service.shutdown()

    asyncio.run(scenario())
