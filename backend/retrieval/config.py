"""Validated, immutable runtime configuration for local Agent memory."""
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import get_type_hints
import math
import re
import yaml
from .decoding import normalize_encoding
from .state import require_source_path
from .zvec_store import MAX_QUERY_TOPK


def resolve_local_memory_path(project_root: str | Path, value: str | Path) -> Path:
    """Expand a local-memory path, anchoring relative values under the project."""
    path = Path(value).expanduser()
    root = Path(project_root).expanduser().absolute()
    return path if path.is_absolute() else root / path


@dataclass(frozen=True)
class EmbeddingConfig:
    model_id: str | None = 'intfloat/multilingual-e5-small'
    revision: str | None = '614241f622f53c4eeff9890bdc4f31cfecc418b3'
    local_model_path: str = 'models/embeddings/multilingual-e5-small'
    local_files_only: bool = True
    device: str = 'cpu'
    dimension: int = 384
    batch_size: int = 8
    pooling: str = 'mean'
    query_prefix: str | None = 'query: '
    document_prefix: str | None = 'passage: '
    max_input_tokens: int = 512
    dtype: str = 'auto'

    def validate_runtime_settings(self):
        if not self.local_files_only:
            raise ValueError('local memory requires local_files_only=true')
        if not isinstance(self.device, str) or not re.fullmatch(r'cpu|cuda(?::[0-9]+)?', self.device):
            raise ValueError('embedding.device must be cpu, cuda or cuda:<index>')
        if self.dtype not in ('auto', 'float32', 'bfloat16', 'float16'):
            raise ValueError('embedding.dtype must be auto, float32, bfloat16 or float16')
        if self.device == 'cpu' and self.dtype not in ('auto', 'float32'):
            raise ValueError('CPU embedding requires auto or float32 dtype')


@dataclass(frozen=True)
class ChunkingConfig:
    max_chars: int = 1000
    overlap_chars: int = 120
    max_tokens: int = 320


@dataclass(frozen=True)
class DecodingConfig:
    encoding: str = 'auto'
    overrides: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class RetrievalConfig:
    min_similarity: float = .80
    candidate_k: int = 16
    top_k: int = 4
    adjacent_distance: int = 2
    max_injected_chars: int = 6000
    timeout_ms: int = 1500
    max_pending_queries: int = 8
    lexical_weight: float = 1.0
    fusion_rank_constant: int = 1
    min_lexical_coverage: float = .25
    ranking_mode: str = 'hybrid'
    include_source_paths: bool = False
    clear_historical_memories: bool = False

    def __post_init__(self):
        mode = self.ranking_mode
        canonical = 'vector' if isinstance(mode, str) and mode in ('vector', '纯向量排名') else 'hybrid'
        object.__setattr__(self, 'ranking_mode', canonical)


@dataclass(frozen=True)
class IndexingConfig:
    max_file_bytes: int = 2097152
    max_files: int = 256
    refresh_interval_seconds: int = 15


@dataclass(frozen=True)
class StartupConfig:
    gate_timeout_seconds: int = 30
    searxng_attempt_timeout_seconds: int = 120


@dataclass(frozen=True)
class LocalMemoryConfig:
    enabled: bool = True
    sync_on_startup: bool = True
    source_dir: str = 'memory/agent-local'
    state_dir: str = 'data/agent-local-memory'
    embedding: EmbeddingConfig = field(default_factory=EmbeddingConfig)
    chunking: ChunkingConfig = field(default_factory=ChunkingConfig)
    retrieval: RetrievalConfig = field(default_factory=RetrievalConfig)
    indexing: IndexingConfig = field(default_factory=IndexingConfig)
    startup: StartupConfig = field(default_factory=StartupConfig)
    decoding: DecodingConfig = field(default_factory=DecodingConfig)

    def validate(self, project_root: Path):
        for obj in (self, self.embedding, self.chunking, self.retrieval, self.indexing, self.startup, self.decoding):
            for item in fields(obj):
                value = getattr(obj, item.name)
                expected = get_type_hints(type(obj))[item.name]
                if expected is bool and type(value) is not bool:
                    raise ValueError(f'{item.name} must be a boolean')
                if expected is int and (type(value) is not int or value <= 0):
                    if item.name not in ('dimension', 'overlap_chars', 'adjacent_distance', 'refresh_interval_seconds') or type(value) is not int or value < 0:
                        raise ValueError(f'{item.name} must be a positive integer')
                if expected is str and (not isinstance(value, str) or not value.strip()):
                    raise ValueError(f'{item.name} must be a nonempty string')
        if not isinstance(self.decoding.overrides, dict):
            raise ValueError('decoding overrides must be a mapping')
        overrides = {}
        for relative, encoding in self.decoding.overrides.items():
            require_source_path(relative)
            if any(marker in relative for marker in ('*', '?', '[')):
                raise ValueError('decoding overrides require exact paths without glob patterns')
            overrides[relative] = normalize_encoding(encoding, allow_auto=False)
        # Store a validated copy of the input mapping without preventing the
        # project's AppConfig deepcopy. Alias-only edits retain policy identity.
        object.__setattr__(self.decoding, 'encoding', normalize_encoding(self.decoding.encoding))
        object.__setattr__(self.decoding, 'overrides', overrides)
        score = self.retrieval.min_similarity
        if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score) or not -1 <= score <= 1:
            raise ValueError('min_similarity must be finite and between -1 and 1')
        weight = self.retrieval.lexical_weight
        try:
            valid_weight = type(weight) in (int, float) and weight >= 0 and math.isfinite(weight)
        except OverflowError:
            valid_weight = False
        if not valid_weight:
            raise ValueError('lexical_weight must be finite and nonnegative')
        coverage = self.retrieval.min_lexical_coverage
        if type(coverage) not in (int, float) or not 0 <= coverage <= 1:
            raise ValueError('min_lexical_coverage must be finite and between 0 and 1')
        embedding = self.embedding
        embedding.validate_runtime_settings()
        if (embedding.model_id is None) != (embedding.revision is None):
            raise ValueError('model_id and revision must be supplied together')
        for name in ('model_id', 'revision'):
            value = getattr(embedding, name)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError(f'{name} must be a nonempty string or null')
        if embedding.pooling not in ('auto', 'mean', 'last_token', 'cls'):
            raise ValueError('pooling must be auto, mean, last_token or cls')
        for name in ('query_prefix', 'document_prefix'):
            value = getattr(embedding, name)
            if value is not None and not isinstance(value, str):
                raise ValueError(f'{name} must be a string or null')
        if self.retrieval.candidate_k < self.retrieval.top_k:
            raise ValueError('candidate_k must be >= top_k')
        if self.retrieval.candidate_k > MAX_QUERY_TOPK:
            raise ValueError(f'candidate_k must be <= {MAX_QUERY_TOPK}')
        if self.chunking.overlap_chars >= self.chunking.max_chars or self.chunking.max_tokens < 16:
            raise ValueError('invalid chunking overlap or token limit')
        root = Path(project_root).expanduser().absolute()
        source = resolve_local_memory_path(root, self.source_dir).resolve()
        state = resolve_local_memory_path(root, self.state_dir).resolve()
        if state == source or state.is_relative_to(source) or source.is_relative_to(state):
            raise ValueError('source_dir and state_dir must not overlap')
        return self


def _construct(cls, values):
    if not isinstance(values, dict):
        raise ValueError(f'{cls.__name__} must be a mapping')
    definitions = {f.name: f for f in fields(cls)}
    if set(values) - definitions.keys():
        raise ValueError(f'unknown local-memory settings: {sorted(set(values) - definitions.keys())}')
    if (cls is EmbeddingConfig and {'local_model_path', 'model_id', 'revision'} & values.keys()
            and (values.get('model_id') is None or values.get('revision') is None)):
        # A path-based YAML profile describes its local artifacts. A complete
        # legacy pin keeps the defaults used by previously deployed E5 profiles.
        values = dict(model_id=None, revision=None, dimension=0, pooling='auto',
                      query_prefix=None, document_prefix=None) | values
    hints = get_type_hints(cls)
    return cls(**{key: _construct(hints[key], value) if is_dataclass(hints[key]) else value for key, value in values.items()})


def load_local_memory_config(path: str | Path, project_root: str | Path) -> LocalMemoryConfig:
    with Path(path).expanduser().open(encoding='utf-8') as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict) or set(data) - {'local_memory'}:
        raise ValueError('expected a local_memory YAML section')
    return _construct(LocalMemoryConfig, data.get('local_memory', {})).validate(Path(project_root))
