"""The sole application vector-store adapter; one native owner per collection."""
import math
import os
from pathlib import Path
import stat
from .lexical import lexical_terms
from .safe_fs import open_directory

# Native zvec insert accepts at most 1024 documents per call. Bound all bulk
# operations at the adapter; a source file remains one corpus transaction.
_NATIVE_BATCH_SIZE = 1024
# zvec 0.7.0 rejects native queries above this topk.
MAX_QUERY_TOPK = 100_000
_LEXICAL_FIELD = 'lexical_terms'
_SOURCE_FIELDS = ('file_id', 'revision_id', 'source_path', 'text', 'heading', 'start_line', 'end_line', 'ordinal')


def _validate_collection_entries(fd):
    with os.scandir(fd) as entries:
        for entry in entries:
            mode = entry.stat(follow_symlinks=False).st_mode
            if stat.S_ISDIR(mode):
                child = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    _validate_collection_entries(child)
                finally:
                    os.close(child)
            elif not stat.S_ISREG(mode):
                raise ValueError('native collection contains an unsafe file type')


class ZvecStore:
    def __init__(self, path: Path, dimension: int | None = None, *, create: bool = True):
        import zvec
        self.zvec = zvec
        if dimension is not None and (type(dimension) is not int or dimension <= 0):
            raise ValueError('native embedding dimension must be a positive integer')
        # Reject unsafe components and existing descendants before native open.
        fd = open_directory(path.parent, create=create)
        os.close(fd)
        if path.exists() or path.is_symlink():
            fd = open_directory(path)
            try:
                _validate_collection_entries(fd)
            finally:
                os.close(fd)
            self.collection = zvec.open(str(path))
        else:
            if not create:
                raise FileNotFoundError('local memory collection is missing')
            schema = zvec.CollectionSchema(name='agent_local_memory', fields=[
                zvec.FieldSchema('file_id', zvec.DataType.STRING, index_param=zvec.InvertIndexParam()),
                zvec.FieldSchema('revision_id', zvec.DataType.STRING, index_param=zvec.InvertIndexParam()),
                *[zvec.FieldSchema(name, zvec.DataType.STRING) for name in ('source_path', 'text', 'heading')],
                *[zvec.FieldSchema(name, zvec.DataType.INT64) for name in ('start_line', 'end_line', 'ordinal')],
                zvec.FieldSchema(_LEXICAL_FIELD, zvec.DataType.STRING,
                                 index_param=zvec.FtsIndexParam(tokenizer_name='whitespace', filters=[])),
            ], vectors=zvec.VectorSchema('embedding', zvec.DataType.VECTOR_FP32, dimension or 384,
                        index_param=zvec.FlatIndexParam(metric_type=zvec.MetricType.IP)))
            self.collection = zvec.create_and_open(str(path), schema)
        try:
            collection_schema = self.collection.schema
            embedding = collection_schema.vector('embedding')
            if embedding is None or embedding.data_type != zvec.DataType.VECTOR_FP32 or embedding.dimension <= 0:
                raise ValueError('invalid native embedding schema')
            if dimension is not None and embedding.dimension != dimension:
                raise ValueError('native embedding dimension does not match the encoder')
            self.dimension = embedding.dimension
            self._lexical_available = collection_schema.field(_LEXICAL_FIELD) is not None
        except Exception:
            self.collection.close()
            raise

    @staticmethod
    def _check(statuses):
        if not isinstance(statuses, list):
            statuses = [statuses]
        for status in statuses:
            if not status.ok():
                raise RuntimeError('zvec document operation failed')

    def insert(self, rows):
        if not rows:
            return
        docs = []
        for row in rows:
            vector = row['embedding']
            if len(vector) != self.dimension or any(not math.isfinite(x) for x in vector) or not .999 < sum(x*x for x in vector) < 1.001:
                raise ValueError('invalid normalized vector')
            fields = {k: v for k, v in row.items() if k not in ('id', 'embedding')}
            if self._lexical_available:
                fields[_LEXICAL_FIELD] = lexical_terms(row['text'])
            docs.append(self.zvec.Doc(id=row['id'], fields=fields, vectors={'embedding': vector}))
        for start in range(0, len(docs), _NATIVE_BATCH_SIZE):
            self._check(self.collection.insert(docs[start:start + _NATIVE_BATCH_SIZE]))

    def delete(self, ids):
        if not ids:
            return
        # Idempotent recovery: do not treat an already removed ID as an error.
        for start in range(0, len(ids), _NATIVE_BATCH_SIZE):
            existing = self.fetch_ids(ids[start:start + _NATIVE_BATCH_SIZE])
            if existing:
                self._check(self.collection.delete(sorted(existing)))

    def fetch_ids(self, ids):
        if not ids:
            return set()
        existing = set()
        for start in range(0, len(ids), _NATIVE_BATCH_SIZE):
            existing.update(self.collection.fetch(ids[start:start + _NATIVE_BATCH_SIZE],
                                                  output_fields=[], include_vector=False))
        return existing

    def fetch_rows(self, ids):
        if not ids:
            return []
        rows = []
        for start in range(0, len(ids), _NATIVE_BATCH_SIZE):
            documents = self.collection.fetch(ids[start:start + _NATIVE_BATCH_SIZE],
                                              output_fields=list(_SOURCE_FIELDS), include_vector=False)
            rows.extend(dict(doc.fields, id=doc.id) for doc in documents.values())
        return rows

    @staticmethod
    def _revision_filter(revisions):
        if any(not isinstance(r, str) or len(r) != 64 or any(c not in '0123456789abcdef' for c in r) for r in revisions):
            raise ValueError('unsafe revision ID')
        return 'revision_id in (' + ','.join("'" + r + "'" for r in sorted(revisions)) + ')'

    def _query(self, query, revisions, topk):
        results = self.collection.query(query, filter=self._revision_filter(revisions), topk=topk,
                                        output_fields=list(_SOURCE_FIELDS))
        return [dict(doc.fields, id=doc.id, score=float(doc.score)) for doc in results]

    def search(self, vector, revisions, topk):
        if not revisions:
            return []
        return self._query(self.zvec.Query('embedding', vector=vector), revisions, topk)

    def search_lexical(self, text, revisions, topk):
        if not revisions or not self._lexical_available:
            return []
        terms = lexical_terms(text)
        if not terms:
            return []
        query = self.zvec.Query(_LEXICAL_FIELD, fts=self.zvec.Fts(match_string=terms))
        return self._query(query, revisions, topk)

    def all_ids(self):
        with self.collection.iter_docs(output_fields=[], include_vector=False) as iterator:
            return {doc.id for doc in iterator}

    def flush(self):
        self.collection.flush()

    def close(self):
        self.collection.close()
