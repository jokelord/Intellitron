"""Incremental text snapshots with durable per-file revision publication."""
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import math
import os
import stat
from pathlib import Path
import threading
from .config import resolve_local_memory_path
from .decoding import decode_source, decoding_fingerprint
from .lexical import LEXICAL_INDEX_VERSION, lexical_terms
from .markdown import CHUNKING_VERSION, split_markdown
from .safe_fs import atomic_json, open_directory, read_json, read_regular
from .zvec_store import ZvecStore
from .state import has_memory_source_suffix, require_hash, require_source_path, validate_manifest, validate_journal, validate_snapshot


_MANIFEST_JSON_MAX_BYTES = 64 * 1024 * 1024
logger = logging.getLogger(__name__)
UNCHANGED_SOURCE = object()


@dataclass(frozen=True)
class IndexFileProgress:
    stage: str
    completed: int = 0
    total: int = 0


def digest(value):
    if isinstance(value, str):
        value = value.encode('utf-8')
    return hashlib.sha256(value).hexdigest()


def _candidate_order(row):
    return -row['score'], row['source_path'], row['ordinal'], row['id']


def _fuse_candidates(dense, lexical, query_terms, config):
    semantic = sorted((row for row in dense if math.isfinite(row['score'])
                       and row['score'] >= config.min_similarity), key=_candidate_order)
    if not lexical:
        return semantic
    rows = {row['id']: row for row in semantic}
    minimum_matches = config.min_lexical_coverage * len(query_terms)
    lexical = sorted((row for row in lexical if math.isfinite(row['score']) and row['score'] > 0
                      and (row['id'] in rows or not minimum_matches
                           or len(query_terms.intersection(lexical_terms(row['text']).split())) >= minimum_matches)),
                     key=_candidate_order)
    semantic_order = {row['id']: rank for rank, row in enumerate(semantic, start=1)}
    fused = {chunk_id: 1 / (config.fusion_rank_constant + rank) for chunk_id, rank in semantic_order.items()}
    for rank, row in enumerate(lexical, start=1):
        chunk_id = row['id']
        rows.setdefault(chunk_id, row)
        fused[chunk_id] = fused.get(chunk_id, 0) + config.lexical_weight * (1 / (config.fusion_rank_constant + rank))
    ordered = sorted(rows, key=lambda chunk_id: (-fused[chunk_id], semantic_order.get(chunk_id, math.inf),
                                                  rows[chunk_id]['source_path'], rows[chunk_id]['ordinal'], chunk_id))
    return [rows[chunk_id] for chunk_id in ordered]


def _source_identity(metadata):
    return (metadata.st_dev, metadata.st_ino, metadata.st_mtime_ns, metadata.st_ctime_ns, metadata.st_size)


class MemoryCorpus:
    def __init__(self, config, project_root, encoder=None):
        self.config = config
        self.root = Path(project_root).expanduser().absolute()
        self.source = resolve_local_memory_path(self.root, config.source_dir)
        self.state = resolve_local_memory_path(self.root, config.state_dir)
        self.encoder = encoder
        self.store = None
        self.lock = threading.RLock()
        self.manifest = {'schema_version': 1, 'fingerprint': None, 'files': {}}
        self.committed_manifest = None
        self.quarantined = set()
        self.scan_error = None
        self._building_generation = False
        self._source_identities = {}

    def _publish(self, manifest):
        if self._building_generation:
            validate_manifest(manifest, source_root=self.source)
        else:
            self._commit_manifest(manifest)
        self.manifest = manifest

    def _commit_manifest(self, manifest):
        if manifest == self.committed_manifest:
            return
        validate_manifest(manifest, source_root=self.source)
        atomic_json(self.state / 'manifest.json', manifest, max_bytes=_MANIFEST_JSON_MAX_BYTES)
        self.committed_manifest = manifest

    def _journal(self, file_id, operation):
        require_hash(file_id)
        validate_journal(operation)
        atomic_json(self.state / 'journal' / (file_id + '.json'), operation)

    def _finish_journal(self, file_id):
        require_hash(file_id)
        from .safe_fs import open_directory
        fd = open_directory(self.state / 'journal', create=True)
        try:
            try:
                metadata = os.stat(file_id + '.json', dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISREG(metadata.st_mode):
                    raise ValueError('journal target must be a regular file')
                os.unlink(file_id + '.json', dir_fd=fd)
                os.fsync(fd)
            except FileNotFoundError:
                pass
        finally:
            os.close(fd)

    def _open_store(self, fingerprint, dimension=None):
        # Existing collections determine their own dimension; new generations need an encoder.
        self.store = ZvecStore(self.state / 'collections' / fingerprint, dimension, create=dimension is not None)

    def _load_journals(self):
        directory = self.state / 'journal'
        if not directory.exists() and not directory.is_symlink():
            return []
        fd = open_directory(directory)
        try:
            names = sorted(os.listdir(fd))
        finally:
            os.close(fd)
        operations = []
        for name in names:
            path = directory / name
            if name.startswith('.tmp-'):
                # Atomic-write remnants are never replayed or unlinked by name.
                metadata = path.stat(follow_symlinks=False)
                if not stat.S_ISREG(metadata.st_mode):
                    raise ValueError('invalid temporary journal entry')
                continue
            if not name.endswith('.json'):
                raise ValueError('invalid journal filename')
            file_id = require_hash(name[:-5])
            operation = validate_journal(read_json(path))
            operations.append((file_id, operation))
        return operations

    def recover(self):
        fd = open_directory(self.state, create=True)
        os.close(fd)
        path = self.state / 'manifest.json'
        manifest = read_json(path, max_bytes=_MANIFEST_JSON_MAX_BYTES) if path.exists() or path.is_symlink() else None
        if manifest is not None:
            validate_manifest(manifest, source_root=self.source)
        # Validate every journal before native open, deletion, publication or replay.
        journals = self._load_journals()
        if manifest is None:
            if (self.state / 'collections').exists() or journals:
                raise ValueError('local-memory manifest missing beside existing state')
            # First construction has durable authority before native files exist.
            self._publish(self.manifest)
        else:
            self.manifest = self.committed_manifest = manifest
            if manifest['fingerprint']:
                self.close()
                try:
                    self._open_store(manifest['fingerprint'])
                except FileNotFoundError:
                    collection_path = self.state / 'collections' / manifest['fingerprint']
                    if collection_path.exists() or collection_path.is_symlink():
                        raise
                    # Rebuild only after the selected model establishes the next dimension.
                    self.quarantined = {item['revision_id'] for item in manifest['files'].values()}
                    # The absent collection has no rows left for these journals to clean up.
                    for file_id, _ in journals:
                        self._finish_journal(file_id)
        if self.store:
            active = self._active_chunk_ids()
            self._replay_journals(journals, active)
            existing = self.store.all_ids()
            self.store.delete(sorted(existing - active))
            self.store.flush()
            self.quarantined = {item['revision_id'] for item in self.manifest['files'].values()
                                if not set(item['chunk_ids']) <= existing}

    def _active_chunk_ids(self):
        return {chunk_id for item in self.manifest['files'].values() for chunk_id in item['chunk_ids']}

    def _replay_journals(self, journals, active):
        for file_id, operation in journals:
            involved = set(operation['old_ids']) | set(operation['new_ids'])
            self.store.delete(sorted(involved - active))
            self.store.flush()
            self._finish_journal(file_id)

    def recover_pending(self):
        journals = self._load_journals()
        if not self.store or not journals:
            return
        if not self._building_generation:
            # An atomic replace may be visible even if its final fsync failed.
            # Reconcile the on-disk authority before removing either revision.
            manifest = read_json(self.state / 'manifest.json', max_bytes=_MANIFEST_JSON_MAX_BYTES)
            validate_manifest(manifest, source_root=self.source)
            if manifest['fingerprint'] != self.manifest['fingerprint']:
                raise ValueError('memory manifest fingerprint changed during recovery')
            self.manifest = self.committed_manifest = manifest
        self._replay_journals(journals, self._active_chunk_ids())
        self.quarantined.intersection_update(item['revision_id'] for item in self.manifest['files'].values())

    def _unchanged(self, path, relative):
        cached = self._source_identities.get(relative)
        indexed = self.manifest['files'].get(digest(relative))
        if not cached or not indexed or cached[1] != indexed['sha256'] or indexed['revision_id'] in self.quarantined:
            return False
        fd = open_directory(path.parent)
        try:
            metadata = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
        finally:
            os.close(fd)
        return stat.S_ISREG(metadata.st_mode) and _source_identity(metadata) == cached[0]

    def scan(self, reuse_unchanged=False):
        files = {}
        complete = True
        try:
            fd = open_directory(self.source)
            os.close(fd)
        except (OSError, ValueError):
            return {}, False
        def failed(_error):
            nonlocal complete
            complete = False
        for directory, dirs, names in os.walk(self.source, followlinks=False, onerror=failed):
            safe_dirs = []
            for name in dirs:
                if (Path(directory) / name).is_symlink():
                    complete = False
                else:
                    safe_dirs.append(name)
            dirs[:] = sorted(safe_dirs)
            for name in sorted(names):
                if not has_memory_source_suffix(name):
                    continue
                path = Path(directory) / name
                relative = path.relative_to(self.source).as_posix()
                try:
                    require_source_path(relative)
                except ValueError:
                    complete = False
                    continue
                if len(files) >= self.config.indexing.max_files:
                    complete = False
                    continue
                files[relative] = None
                try:
                    if reuse_unchanged and self._unchanged(path, relative):
                        files[relative] = UNCHANGED_SOURCE
                        continue
                    data, metadata = read_regular(path, self.config.indexing.max_file_bytes)
                    content_hash = digest(data)
                    self._source_identities[relative] = (_source_identity(metadata), content_hash)
                    files[relative] = {'data': data, 'sha256': content_hash, 'mtime_ns': metadata.st_mtime_ns,
                                      'size': metadata.st_size, 'inode': metadata.st_ino, 'ctime_ns': metadata.st_ctime_ns}
                except (OSError, ValueError):
                    self._source_identities.pop(relative, None)
                    complete = False
        self._source_identities = {relative: cached for relative, cached in self._source_identities.items() if relative in files}
        return files, complete

    def _remove(self, file_id):
        previous = self.manifest['files'][file_id]
        self._journal(file_id, {'old_ids': previous['chunk_ids'], 'new_ids': [], 'kind': 'delete'})
        updated = dict(self.manifest, files=dict(self.manifest['files']))
        del updated['files'][file_id]
        with self.lock:
            self._publish(updated)
        self.quarantined.discard(previous['revision_id'])
        if self.store:
            self.store.delete(previous['chunk_ids'])
            self.store.flush()
        self._finish_journal(file_id)

    def delete_missing(self, snapshots, complete):
        if complete:
            for file_id, previous in list(self.manifest['files'].items()):
                if previous['source_path'] not in snapshots:
                    self._remove(file_id)
        self.scan_error = None if complete else 'scan_incomplete'

    def set_encoder(self, encoder):
        configured_dimension = self.config.embedding.dimension
        dimension = getattr(encoder, 'dimension', configured_dimension)
        if type(dimension) is not int or dimension <= 0 or (configured_dimension and dimension != configured_dimension):
            raise ValueError('embedding dimension does not match encoder configuration')
        self.encoder = encoder
        identity = {'encoder': encoder.fingerprint, 'chunking': asdict(self.config.chunking),
                    'decoding': decoding_fingerprint(self.config.decoding), 'schema': 1,
                    'metric': 'IP', 'dimension': dimension}
        dense_fingerprint = digest(json.dumps(identity, sort_keys=True))
        identity['lexical_index'] = LEXICAL_INDEX_VERSION
        unversioned_fingerprint = digest(json.dumps(identity, sort_keys=True))
        identity['chunking_version'] = 2
        version_two_fingerprint = digest(json.dumps(identity, sort_keys=True))
        identity['chunking_version'] = CHUNKING_VERSION
        fingerprint = digest(json.dumps(identity, sort_keys=True))
        current_fingerprint = self.manifest['fingerprint']
        # A compatible older generation can serve queries with source sync disabled.
        if not self.config.sync_on_startup and current_fingerprint in (
            dense_fingerprint, unversioned_fingerprint, version_two_fingerprint,
        ):
            fingerprint = current_fingerprint
        if fingerprint != current_fingerprint or self.store is None:
            self.close()
            # Build a separate generation while the durable manifest remains authoritative.
            self._open_store(fingerprint, dimension)
            try:
                # A prior failed construction may have uncommitted rows.
                self.store.delete(sorted(self.store.all_ids()))
                self.store.flush()
            except Exception:
                store, self.store = self.store, None
                store.close()
                raise
            self._building_generation = True
            self.manifest = {'schema_version': 1, 'fingerprint': fingerprint, 'files': {}}
            self.quarantined.clear()
        elif self.store.dimension != dimension:
            raise ValueError('native embedding dimension does not match the encoder')

    def _encoder_setting(self, name, fallback):
        configured = getattr(self.config.embedding, name, None)
        return getattr(self.encoder, name, fallback if configured is None else configured)

    def commit_generation(self):
        self._commit_manifest(self.manifest)
        self._building_generation = False

    def index_file(self, relative, snapshot):
        for _ in self.index_file_steps(relative, snapshot, batch_size=None):
            pass

    def index_file_steps(self, relative, snapshot, batch_size):
        """Yield before splitting, between completed batches and before committing a file."""
        require_source_path(relative)
        validate_snapshot(snapshot)
        file_id = digest(relative)
        old = self.manifest['files'].get(file_id)
        if old and old['sha256'] == snapshot['sha256'] and old['revision_id'] not in self.quarantined:
            if old['mtime_ns'] != snapshot['mtime_ns'] or old['size'] != snapshot['size']:
                updated_item = dict(old, mtime_ns=snapshot['mtime_ns'], size=snapshot['size'])
                with self.lock:
                    self._publish(dict(self.manifest, files=dict(self.manifest['files'], **{file_id: updated_item})))
            return
        yield IndexFileProgress('splitting')
        text = decode_source(snapshot['data'], relative, self.config.decoding)
        chunks = split_markdown(text, source_path=relative, tokenizer=self.encoder.tokenizer, config=self.config.chunking,
                                document_prefix=self._encoder_setting('document_prefix', 'passage: '),
                                max_input_tokens=self._encoder_setting('max_input_tokens', 512))
        vectors = []
        passages = [chunk.text for chunk in chunks]
        total = len(passages)
        yield IndexFileProgress('encoding', total=total)
        for encoded in self._document_batches(passages, batch_size):
            if not encoded or len(vectors) + len(encoded) > total:
                raise ValueError('encoder returned an incomplete file')
            vectors.extend(encoded)
            if len(vectors) < total:
                yield IndexFileProgress('encoding', len(vectors), total)
        if len(vectors) != total:
            raise ValueError('encoder returned an incomplete file')
        yield IndexFileProgress('writing', total, total)
        revision = digest(file_id + snapshot['sha256'] + self.manifest['fingerprint'])
        rows = []
        for chunk, vector in zip(chunks, vectors):
            fields = asdict(chunk)
            chunk_id = digest(file_id + revision + str(chunk.ordinal) + digest(chunk.text))
            rows.append(dict(fields, id=chunk_id, file_id=file_id, revision_id=revision, embedding=vector))
        # Revalidate immediately before committing a possibly long encoding batch.
        current, metadata = read_regular(self.source / relative, self.config.indexing.max_file_bytes)
        if digest(current) != snapshot['sha256'] or metadata.st_mtime_ns != snapshot['mtime_ns']:
            raise ValueError('source changed before index publication')
        old_ids = old['chunk_ids'] if old else []
        new_ids = [row['id'] for row in rows]
        item = {'source_path': relative, 'sha256': snapshot['sha256'], 'mtime_ns': snapshot['mtime_ns'],
                'size': snapshot['size'], 'revision_id': revision, 'chunk_ids': new_ids,
                'indexed_at': datetime.now(timezone.utc).isoformat(), 'status': 'ready'}
        updated = dict(self.manifest, files=dict(self.manifest['files'], **{file_id: item}))
        validate_manifest(updated, source_root=self.source)
        self._journal(file_id, {'old_ids': old_ids, 'new_ids': new_ids, 'kind': 'replace'})
        # Recovery may retry the same deterministic revision after a partial insert.
        self.store.delete(new_ids if revision in self.quarantined else sorted(set(new_ids) - set(old_ids)))
        self.store.insert(rows)
        self.store.flush()
        with self.lock:
            self._publish(updated)
        self.quarantined.discard(revision)
        if old:
            self.quarantined.discard(old['revision_id'])
        self.store.delete(sorted(set(old_ids) - set(new_ids)))
        self.store.flush()
        self._finish_journal(file_id)

    def _document_batches(self, passages, batch_size):
        encode_batches = getattr(self.encoder, 'encode_document_batches', None)
        if encode_batches is not None:
            yield from encode_batches(passages)
            return
        size = batch_size or max(len(passages), 1)
        for start in range(0, len(passages), size):
            batch = passages[start:start + size]
            encoded = self.encoder.encode_documents(batch)
            if len(encoded) != len(batch):
                raise ValueError('encoder returned an incomplete file')
            yield encoded

    def search(self, text, deadline, aborted):
        import time
        if time.monotonic() >= deadline or aborted():
            return [], 'aborted' if aborted() else 'timeout'
        prefixed = self._encoder_setting('query_prefix', 'query: ') + text
        if len(self.encoder.tokenizer.encode(prefixed, add_special_tokens=True)) > self._encoder_setting('max_input_tokens', 512):
            return [], 'query_too_long'
        if time.monotonic() >= deadline or aborted():
            return [], 'aborted' if aborted() else 'timeout'
        vector = self.encoder.encode_query(text)
        valid = {item['revision_id']: item for item in self.manifest['files'].values()
                 if item['revision_id'] not in self.quarantined and item['chunk_ids']}
        checked = {}
        results = []
        config = self.config.retrieval
        lexical_enabled = config.ranking_mode == 'hybrid' and config.lexical_weight > 0
        query_terms = set(lexical_terms(text).split()) if lexical_enabled and config.min_lexical_coverage else set()
        # A retained generation may contain more files than the current scan limit.
        # Every retry below removes at least one revision from this query.
        while valid:
            if time.monotonic() >= deadline or aborted():
                return [], 'aborted' if aborted() else 'timeout'
            with self.lock:
                revisions = set(valid)
                dense = self.store.search(vector, revisions, config.candidate_k)
                if time.monotonic() >= deadline or aborted():
                    return [], 'aborted' if aborted() else 'timeout'
                lexical = []
                if lexical_enabled:
                    try:
                        lexical = self.store.search_lexical(text, revisions, config.candidate_k)
                    except Exception as exc:
                        lexical_enabled = False
                        logger.warning('Local memory lexical search skipped (%s)', type(exc).__name__)
            candidates = _fuse_candidates(dense, lexical, query_terms, config)
            invalid = set()
            for row in candidates:
                revision = row['revision_id']
                if revision not in checked:
                    try:
                        expected = valid[revision]
                        data, metadata = read_regular(self.source / expected['source_path'], self.config.indexing.max_file_bytes)
                        checked[revision] = (digest(data) == expected['sha256'], metadata)
                    except (OSError, ValueError, KeyError):
                        checked[revision] = (False, None)
                if not checked[revision][0]:
                    invalid.add(revision)
            if invalid:
                for revision in invalid:
                    valid.pop(revision, None)
                continue
            # Freeze source identity with the result, then perform a final stat
            # on the request thread before constructing the accepted user tail.
            results = [dict(row, _source_stat=checked[row['revision_id']][1]) for row in candidates]
            break
        return results, 'matched' if results else 'no_match'

    def expand_neighbors(self, seeds, distance, deadline, aborted):
        """Fetch the complete per-file union from the active manifest revision."""
        import time
        groups = {}
        limit = 0
        for seed in seeds:
            item = self.manifest['files'].get(seed['file_id'])
            ordinal = seed['ordinal']
            if (item is None or item['revision_id'] != seed['revision_id']
                    or item['revision_id'] in self.quarantined
                    or item['source_path'] != seed['source_path']
                    or type(ordinal) is not int or not 0 <= ordinal < len(item['chunk_ids'])
                    or item['chunk_ids'][ordinal] != seed['id']):
                raise ValueError('seed does not match active memory revision')
            group = groups.setdefault(seed['file_id'], {'item': item, 'stat': seed['_source_stat'], 'ordinals': set()})
            group['ordinals'].add(ordinal)
            limit = max(limit, ordinal, len(item['chunk_ids']) - 1 - ordinal)
        # Distances beyond every endpoint produce the same union. Never loop in
        # proportion to an arbitrarily large user-supplied integer.
        radius = min(distance, limit)
        expected = {}
        for file_id, group in groups.items():
            item = group['item']
            selected = set()
            for ordinal in group['ordinals']:
                selected.update(range(max(0, ordinal - radius), min(len(item['chunk_ids']), ordinal + radius + 1)))
            for ordinal in sorted(selected):
                expected[item['chunk_ids'][ordinal]] = (file_id, item, ordinal, group['stat'])
        rows = {}
        ids = list(expected)
        for start in range(0, len(ids), 512):
            if time.monotonic() >= deadline or aborted():
                return [], radius
            with self.lock:
                fetched = self.store.fetch_rows(ids[start:start + 512])
            for row in fetched:
                identity = expected.get(row.get('id'))
                if identity is None or row['id'] in rows:
                    raise ValueError('unexpected memory neighbor identity')
                file_id, item, ordinal, metadata = identity
                if (row.get('file_id') != file_id or row.get('revision_id') != item['revision_id']
                        or row.get('source_path') != item['source_path']
                        or type(row.get('ordinal')) is not int or row['ordinal'] != ordinal
                        or not isinstance(row.get('text'), str)
                        or digest(file_id + item['revision_id'] + str(ordinal) + digest(row['text'])) != row['id']):
                    raise ValueError('neighbor does not match active memory revision')
                rows[row['id']] = dict(row, _source_stat=metadata)
        if set(rows) != set(expected):
            raise ValueError('incomplete memory neighbor union')
        return [rows[chunk_id] for chunk_id in ids], radius

    def close(self):
        if self.store:
            self.store.flush()
            self.store.close()
            self.store = None
