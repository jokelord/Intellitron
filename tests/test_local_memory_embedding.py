from dataclasses import replace
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from backend.retrieval.config import EmbeddingConfig, LocalMemoryConfig, load_local_memory_config
from backend.retrieval.embedding import artifact_digest, write_artifact_manifest


def model_directory(path: Path):
    path.mkdir()
    (path / 'config.json').write_text('{}')
    (path / 'tokenizer.json').write_text('{}')
    (path / 'model.safetensors').write_bytes(b'synthetic weights')
    return path


def test_path_only_yaml_selects_a_generic_profile_without_legacy_pins(tmp_path):
    path = tmp_path / 'memory.yaml'
    path.write_text('local_memory:\n  embedding:\n    local_model_path: ./custom-model\n')
    config = load_local_memory_config(path, tmp_path).embedding
    assert config.local_model_path == './custom-model'
    assert config.model_id is None and config.revision is None
    assert (config.dimension, config.pooling, config.query_prefix, config.document_prefix) == (0, 'auto', None, None)
    assert config.max_input_tokens == 512

    path.write_text('local_memory:\n  embedding:\n    model_id: intfloat/multilingual-e5-small\n'
                    '    revision: legacy-model-revision\n    local_model_path: ./legacy\n')
    config = load_local_memory_config(path, tmp_path).embedding
    assert (config.dimension, config.pooling, config.query_prefix, config.document_prefix) == (384, 'mean', 'query: ', 'passage: ')

    path.write_text('local_memory:\n  embedding: {batch_size: 2}\n')
    assert load_local_memory_config(path, tmp_path).embedding == replace(EmbeddingConfig(), batch_size=2)


@pytest.mark.parametrize(('field', 'value'), [
    ('dimension', -1), ('dimension', True), ('max_input_tokens', 0),
    ('pooling', 'unsupported'), ('query_prefix', 1), ('document_prefix', []), ('model_id', None),
])
def test_embedding_config_rejects_invalid_overrides(tmp_path, field, value):
    config = LocalMemoryConfig(embedding=replace(EmbeddingConfig(), **{field: value}))
    with pytest.raises(ValueError, match=field):
        config.validate(tmp_path)


def test_local_artifact_hashes_weights_and_ignores_clone_metadata(tmp_path):
    path = model_directory(tmp_path / 'encoder')
    (path / '.git').mkdir()
    (path / '.git' / 'objects').symlink_to(tmp_path / 'outside-metadata')
    baseline = artifact_digest(path)
    (path / '.git' / 'HEAD').write_text('changed clone metadata')
    assert artifact_digest(path) == baseline
    assert not (path / 'artifact-manifest.json').exists()
    (path / 'model.safetensors').write_bytes(b'changed weights')
    assert artifact_digest(path) != baseline
    (path / 'unsafe').symlink_to(tmp_path / 'outside-artifact')
    with pytest.raises(ValueError, match='symlink'):
        artifact_digest(path)


def test_existing_marker_is_verified_when_path_has_no_explicit_pins(tmp_path):
    path = model_directory(tmp_path / 'encoder')
    write_artifact_manifest(path, model_id='verified-model', revision='verified-revision')
    assert artifact_digest(path) == artifact_digest(path, model_id='verified-model', revision='verified-revision')
    (path / 'model.safetensors').write_bytes(b'changed weights')
    with pytest.raises(ValueError, match='checksum'):
        artifact_digest(path)


def test_weight_hashing_reads_bounded_blocks(tmp_path, monkeypatch):
    import os

    path = model_directory(tmp_path / 'encoder')
    with (path / 'model.safetensors').open('wb') as weights:
        weights.truncate(5 * 1024 * 1024)
    read = os.read
    requested_sizes = []

    def observe(fd, size):
        requested_sizes.append(size)
        return read(fd, size)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'read', observe)
        digest = artifact_digest(path)
    assert len(digest) == 64
    assert len(requested_sizes) > 3 and max(requested_sizes) <= 1024 * 1024


@pytest.fixture
def transformer_loader(tmp_path, monkeypatch):
    torch = pytest.importorskip('torch')
    calls = []

    class Tokenizer:
        model_max_length = 8
        pad_token_id = 0

        def encode(self, text, *, add_special_tokens):
            return list(range(len(text)))

        def __call__(self, batch, **kwargs):
            calls.append(('texts', batch, kwargs))
            masks = [[1, 1, 0], [0, 1, 1]][:len(batch)]
            return {'attention_mask': torch.tensor(masks)}

    class Model:
        config = SimpleNamespace(hidden_size=2, max_position_embeddings=6)

        def to(self, device):
            assert device == 'cpu'
            return self

        def float(self):
            return self

        def eval(self):
            return self

        def __call__(self, attention_mask):
            states = [[[2., 0.], [0., 4.], [40., 40.]], [[40., 40.], [0., 4.], [2., 0.]]]
            return SimpleNamespace(last_hidden_state=torch.tensor(states[:len(attention_mask)], dtype=torch.float16))

    def load(kind, obj):
        def from_pretrained(path, **kwargs):
            calls.append((kind, path, kwargs))
            return obj
        return SimpleNamespace(from_pretrained=from_pretrained)

    monkeypatch.setitem(sys.modules, 'transformers', SimpleNamespace(
        AutoTokenizer=load('tokenizer', Tokenizer()), AutoModel=load('model', Model()),
    ))
    path = model_directory(tmp_path / 'encoder')
    return path, calls


def generic_config(**settings):
    config = EmbeddingConfig(model_id=None, revision=None, local_model_path='encoder', dimension=0,
                             pooling='auto', query_prefix=None, document_prefix=None)
    return replace(config, **settings)


def test_auto_pooling_and_query_prompt_use_local_model_metadata(tmp_path, transformer_loader):
    from backend.retrieval.embedding import LocalEmbeddingEncoder

    path, calls = transformer_loader
    (path / 'custom-pooling').mkdir()
    (path / 'modules.json').write_text(json.dumps([
        dict(path='', type='sentence_transformers.models.Transformer'),
        dict(path='custom-pooling', type='sentence_transformers.models.Pooling'),
        dict(path='irrelevant-normalizer-path', type='sentence_transformers.models.Normalize'),
    ]))
    (path / 'custom-pooling' / 'config.json').write_text('{"pooling_mode_lasttoken": true, "include_prompt": true}')
    (path / 'config_sentence_transformers.json').write_text('{"prompts": {"web_search_query": "Q:"}}')
    encoder = LocalEmbeddingEncoder(generic_config(), tmp_path)

    assert encoder.dimension == 2 and encoder.max_input_tokens == 6
    assert (encoder.query_prefix, encoder.document_prefix) == ('Q:', '')
    assert all(call[1] == str(path) and call[2]['local_files_only'] is True
               and call[2]['trust_remote_code'] is False for call in calls[:2])
    assert encoder.encode_documents(['a', 'bb']) == [[0., 1.], [1., 0.]]
    assert encoder.encode_query('one') == [0., 1.]
    assert calls[-1] == ('texts', ['Q:one'], {'padding': True, 'truncation': False, 'return_tensors': 'pt'})
    with pytest.raises(ValueError, match='token limit'):
        encoder.encode_query('12345')
    raw_query = LocalEmbeddingEncoder(generic_config(query_prefix=''), tmp_path)
    raw_query.encode_query('12345')
    assert calls[-1][1] == ['12345']


def test_embedding_identity_and_dimension_use_effective_settings(tmp_path, transformer_loader):
    from backend.retrieval.embedding import LocalEmbeddingEncoder

    _path, _calls = transformer_loader
    config = generic_config()
    base = LocalEmbeddingEncoder(config, tmp_path)
    assert base.encode_query('input') == pytest.approx([0.4472136, 0.8944272])
    tuned = LocalEmbeddingEncoder(replace(config, batch_size=2, pooling='mean', dimension=2), tmp_path)
    assert base.fingerprint == tuned.fingerprint
    changed = LocalEmbeddingEncoder(replace(config, pooling='cls', query_prefix='X:'), tmp_path)
    assert changed.fingerprint != base.fingerprint
    assert changed.encode_query('one') == [1., 0.]
    with pytest.raises(ValueError, match='dimension'):
        LocalEmbeddingEncoder(replace(config, dimension=20), tmp_path)


def test_auto_rejects_unsupported_sentence_transformers_pipeline(tmp_path, transformer_loader):
    from backend.retrieval.embedding import LocalEmbeddingEncoder

    path, _calls = transformer_loader
    (path / 'modules.json').write_text(json.dumps([
        dict(path='', type='sentence_transformers.models.Transformer'),
        dict(path='dense', type='sentence_transformers.models.Dense'),
    ]))
    with pytest.raises(ValueError, match='unsupported encoder module'):
        LocalEmbeddingEncoder(generic_config(), tmp_path)
    encoder = LocalEmbeddingEncoder(generic_config(pooling='mean'), tmp_path)
    assert encoder.dimension == 2
