"""Offline transformer text embeddings and content-verified model artifacts."""
import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath
import stat

from .config import EmbeddingConfig, resolve_local_memory_path
from .safe_fs import atomic_json, open_directory, read_json

logger = logging.getLogger(__name__)

ARTIFACT_MANIFEST = 'artifact-manifest.json'
_ARTIFACT_READ_SIZE = 1024 * 1024
_IGNORED_ARTIFACTS = {'.git', '.cache', ARTIFACT_MANIFEST}
_TOKENIZER_ASSETS = {'vocab.txt', 'vocab.json', 'merges.txt', 'spiece.model', 'sentencepiece.bpe.model'}
_POOLING_FLAGS = {'pooling_mode_mean_tokens': 'mean', 'pooling_mode_lasttoken': 'last_token',
                  'pooling_mode_cls_token': 'cls'}
_SUPPORTED_MODULES = {'Transformer', 'Pooling', 'Normalize'}
_LEGACY_CONFIG_FIELDS = ('model_id', 'revision', 'local_model_path', 'local_files_only', 'device', 'dimension')


def _hash_regular(parent, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise ValueError('model artifact must be a regular file')
        digest = hashlib.sha256()
        while chunk := os.read(fd, _ARTIFACT_READ_SIZE):
            digest.update(chunk)
        after = os.fstat(fd)
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError('model artifact changed while hashing')
        return digest.hexdigest()
    finally:
        os.close(fd)


def _walk_artifacts(directory, prefix, files):
    for name in sorted(os.listdir(directory)):
        if name in _IGNORED_ARTIFACTS:
            continue
        relative = prefix + name
        entry = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if stat.S_ISLNK(entry.st_mode):
            raise ValueError('artifact symlinks are not allowed; prepare regular local files')
        if stat.S_ISDIR(entry.st_mode):
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            try:
                _walk_artifacts(child, relative + '/', files)
            finally:
                os.close(child)
        else:
            files[relative] = _hash_regular(directory, name)


def _artifact_files(path: Path):
    files = {}
    directory = open_directory(path)
    try:
        _walk_artifacts(directory, '', files)
    finally:
        os.close(directory)
    has_tokenizer = any('tokenizer' in name or PurePosixPath(name).name in _TOKENIZER_ASSETS for name in files)
    if 'config.json' not in files or not has_tokenizer or not any(name.endswith(('.safetensors', '.bin')) for name in files):
        raise ValueError('incomplete encoder artifact')
    return files


def write_artifact_manifest(path: Path, *, model_id: str, revision: str):
    manifest = {'model_id': model_id, 'revision': revision, 'files': _artifact_files(path)}
    atomic_json(path / ARTIFACT_MANIFEST, manifest)
    return manifest


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _verified_artifact(path, model_id, revision):
    if (model_id is None) != (revision is None):
        raise ValueError('model_id and revision must be supplied together')
    try:
        manifest = read_json(path / ARTIFACT_MANIFEST)
    except FileNotFoundError:
        if model_id is not None:
            raise
        files = _artifact_files(path)
        return _digest({'files': files}), files
    if not isinstance(manifest, dict) or any(not isinstance(manifest.get(pin), str) or not manifest[pin]
                                             for pin in ('model_id', 'revision')):
        raise ValueError('invalid encoder artifact manifest')
    if model_id is not None and (manifest.get('model_id') != model_id or manifest.get('revision') != revision):
        raise ValueError('encoder artifact revision mismatch')
    files = _artifact_files(path)
    if manifest.get('files') != files:
        raise ValueError('encoder artifact checksum mismatch')
    return _digest(manifest), files


def artifact_digest(path: Path, *, model_id: str | None = None, revision: str | None = None) -> str:
    return _verified_artifact(path, model_id, revision)[0]


def _pooling_metadata(path, files):
    config_file = '1_Pooling/config.json'
    if 'modules.json' in files:
        modules = read_json(path / 'modules.json')
        if not isinstance(modules, list) or any(not isinstance(module, dict) or not isinstance(module.get('type'), str)
                                                for module in modules):
            raise ValueError('invalid encoder module metadata')
        module_types = [module['type'].rsplit('.', 1)[-1] for module in modules]
        if set(module_types) - _SUPPORTED_MODULES:
            raise ValueError('unsupported encoder module metadata; set pooling explicitly for raw AutoModel output')
        pool_modules = [module for module, kind in zip(modules, module_types) if kind == 'Pooling']
        if len(pool_modules) > 1:
            raise ValueError('multiple pooling modules require an explicit pooling configuration')
        if pool_modules:
            directory = pool_modules[0].get('path')
            if not isinstance(directory, str):
                raise ValueError('invalid encoder pooling path metadata')
            config_file = str(PurePosixPath(directory) / 'config.json')
            if config_file not in files:
                raise ValueError('missing encoder pooling metadata')
    if config_file not in files:
        return 'mean', True
    metadata = read_json(path / config_file)
    if not isinstance(metadata, dict):
        raise ValueError('invalid encoder pooling metadata')
    enabled = [name for name, value in metadata.items() if name.startswith('pooling_mode_') and value is True]
    if len(enabled) != 1 or enabled[0] not in _POOLING_FLAGS:
        raise ValueError('unsupported encoder pooling metadata; set pooling explicitly')
    include_prompt = metadata.get('include_prompt', True)
    if type(include_prompt) is not bool:
        raise ValueError('invalid encoder pooling prompt metadata')
    return _POOLING_FLAGS[enabled[0]], include_prompt


def _prefixes(path, files, config):
    query, document = config.query_prefix, config.document_prefix
    if query is not None and document is not None:
        return query, document
    metadata_path = 'config_sentence_transformers.json'
    if metadata_path not in files:
        return query or '', document or ''
    metadata = read_json(path / metadata_path)
    if not isinstance(metadata, dict):
        raise ValueError('invalid encoder prompt metadata')
    prompts = metadata.get('prompts', {})
    if not isinstance(prompts, dict) or any(not isinstance(prompt, str) for prompt in prompts.values()):
        raise ValueError('invalid encoder prompt metadata')
    default_name = metadata.get('default_prompt_name')
    if default_name is not None and (not isinstance(default_name, str) or default_name not in prompts):
        raise ValueError('invalid encoder default prompt metadata')
    default = prompts[default_name] if default_name is not None else ''
    if query is None:
        query = next((prompts[name] for name in ('query', 'web_search_query', 'retrieval_query') if name in prompts), default)
    if document is None:
        document = next((prompts[name] for name in ('document', 'passage', 'corpus') if name in prompts), default)
    return query, document


class EmbeddingDeviceError(RuntimeError):
    """The requested embedding device or precision is unavailable."""


def _resolve_device(torch, config):
    if config.device == 'cpu':
        return 'cpu', 'float32'
    if not torch.cuda.is_available():
        raise EmbeddingDeviceError('CUDA 不可用')
    _, _, ordinal = config.device.partition(':')
    index = int(ordinal) if ordinal else torch.cuda.current_device()
    if index >= torch.cuda.device_count():
        raise EmbeddingDeviceError('配置的 CUDA 设备不可用')
    device = f'cuda:{index}'
    dtype = config.dtype
    if dtype in ('auto', 'bfloat16'):
        with torch.cuda.device(device):
            supported = torch.cuda.is_bf16_supported(including_emulation=False)
        if dtype == 'bfloat16' and not supported:
            raise EmbeddingDeviceError('配置的 CUDA 设备不支持原生 BF16')
        dtype = 'bfloat16' if supported else 'float32'
    return device, dtype


class LocalEmbeddingEncoder:
    def __init__(self, config: EmbeddingConfig, project_root: Path):
        config.validate_runtime_settings()
        import torch

        self.config = config
        self._torch = torch
        self.device, self.dtype = _resolve_device(torch, config)
        path = resolve_local_memory_path(project_root, config.local_model_path)
        digest, files = _verified_artifact(path, config.model_id, config.revision)
        self.query_prefix, self.document_prefix = _prefixes(path, files, config)
        self.pooling = config.pooling
        if self.pooling == 'auto':
            self.pooling, include_prompt = _pooling_metadata(path, files)
            if not include_prompt and (self.query_prefix or self.document_prefix):
                raise ValueError('encoder pooling that masks prompts requires an explicit pooling configuration')
        if self.pooling not in ('mean', 'last_token', 'cls'):
            raise ValueError('unsupported encoder pooling configuration')

        # Validate local files and metadata before loading native weights.
        from transformers import AutoModel, AutoTokenizer
        from ..utils.terminal_progress import transformers_progress_hook

        with transformers_progress_hook(scope='本地记忆', context='编码器', logger=logger):
            self.tokenizer = AutoTokenizer.from_pretrained(str(path), local_files_only=True, trust_remote_code=False)
            self.model = AutoModel.from_pretrained(str(path), local_files_only=True, trust_remote_code=False,
                                                   dtype=self.dtype).to(self.device)
        if self.device == 'cpu':
            self.model = self.model.float()
        self.model.eval()
        model_config = getattr(self.model, 'config', None)
        width = getattr(model_config, 'hidden_size', None)
        self.dimension = width if type(width) is int and width > 0 else config.dimension
        if (type(self.dimension) is not int or self.dimension <= 0
                or config.dimension and config.dimension != self.dimension):
            raise ValueError('encoder dimension does not match the configured or automatic dimension')
        limits = (config.max_input_tokens, getattr(self.tokenizer, 'model_max_length', None),
                  getattr(model_config, 'max_position_embeddings', None))
        self.max_input_tokens = min(value for value in limits if type(value) is int and value > 0)
        self._padding = getattr(self.tokenizer, 'pad_token_id', None) is not None
        self._effective_batch_size = config.batch_size if self._padding else 1
        self.fingerprint = self._fingerprint(digest)

    def _fingerprint(self, digest):
        config = self.config
        if (self.device == 'cpu' and config.model_id is not None and self.dimension == 384 and self.max_input_tokens == 512
                and (self.pooling, self.query_prefix, self.document_prefix) == ('mean', 'query: ', 'passage: ')):
            legacy = {name: getattr(config, name) for name in _LEGACY_CONFIG_FIELDS}
            legacy.update(dimension=self.dimension, batch_size=8)
            return _digest({'config': legacy, 'artifact_digest': digest, 'pooling': 'masked_mean',
                            'normalization': 'l2', 'query_prefix': self.query_prefix,
                            'passage_prefix': self.document_prefix})
        identity = {'schema': 1, 'artifact_digest': digest, 'dimension': self.dimension, 'pooling': self.pooling,
                    'normalization': 'l2', 'dtype': self.dtype, 'query_prefix': self.query_prefix,
                    'document_prefix': self.document_prefix, 'max_input_tokens': self.max_input_tokens}
        if self.device != 'cpu':
            identity['device'] = self.device
        return _digest(identity)

    def _pool(self, hidden, mask):
        torch = self._torch
        if hidden.ndim != 3 or mask.ndim != 2 or hidden.shape[:2] != mask.shape or not mask.any(dim=1).all():
            raise ValueError('invalid encoder token embeddings or attention mask')
        if self.pooling == 'mean':
            weights = mask.unsqueeze(-1)
            return hidden.float().masked_fill(~weights, 0).sum(dim=1) / weights.sum(dim=1)
        if self.pooling == 'cls':
            indices = mask.to(torch.long).argmax(dim=1)
        else:
            positions = torch.arange(mask.shape[1], device=mask.device).expand_as(mask)
            indices = positions.masked_fill(~mask, -1).amax(dim=1)
        return hidden[torch.arange(mask.shape[0], device=mask.device), indices]

    def _encode_batch(self, batch):
        torch = self._torch
        if any(len(self.tokenizer.encode(text, add_special_tokens=True)) > self.max_input_tokens for text in batch):
            raise ValueError('embedding token limit exceeded')
        inputs = self.tokenizer(batch, padding=self._padding, truncation=False, return_tensors='pt')
        if self.device != 'cpu':
            inputs = inputs.to(self.device)
        with torch.inference_mode():
            hidden = self.model(**inputs).last_hidden_state
            pooled = self._pool(hidden, inputs['attention_mask'].bool()).float()
            norms = pooled.norm(p=2, dim=1, keepdim=True)
            if pooled.shape != (len(batch), self.dimension) or not torch.isfinite(norms).all() or not (norms > 0).all():
                raise ValueError('invalid encoder vector')
            return (pooled / norms).cpu().tolist()

    def _encode_batches(self, texts, prefix):
        offset = 0
        while offset < len(texts):
            batch = [prefix + text for text in texts[offset:offset + self._effective_batch_size]]
            try:
                vectors = self._encode_batch(batch)
            except self._torch.cuda.OutOfMemoryError:
                if self.device == 'cpu' or len(batch) == 1:
                    raise
                self._effective_batch_size = len(batch) // 2
            else:
                offset += len(batch)
                yield vectors
                continue
            # The failed forward's references have been released at this point.
            self._torch.cuda.empty_cache()

    def encode_document_batches(self, texts):
        yield from self._encode_batches(list(texts), self.document_prefix)

    def encode_documents(self, texts):
        return [vector for batch in self.encode_document_batches(texts) for vector in batch]

    def encode_query(self, text):
        return self._encode_batch([self.query_prefix + text])[0]


LocalE5Encoder = LocalEmbeddingEncoder
