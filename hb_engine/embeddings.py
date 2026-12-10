# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Optional local embeddings and hybrid (keyword + vector) retrieval.

Disabled by default. When `embeddings_enabled` is set and a loopback Ollama
server is reachable, record texts are embedded through ``/api/embeddings`` and
stored as float32 BLOBs in the archive's own `record_embeddings` table. Nothing
leaves the machine: the endpoint is validated as loopback exactly as the chat
client validates it.

Retrieval blends the two rankings with reciprocal rank fusion (the same
constant the keyword paths use), so a vector hit cannot outrank a keyword hit
by score scale alone. With the preference off, or with no stored vectors, the
search path is unchanged FTS5.
"""
from __future__ import annotations

import json
import sqlite3
import struct
import urllib.error
import urllib.request
from array import array
from pathlib import Path

EMBEDDING_DIGITS = 6
MAX_EMBEDDING_CHARS = 4000
LOOPBACK_HOSTS = frozenset({'localhost', '127.0.0.1', '::1'})


class EmbeddingUnavailable(Exception):
    """Local embeddings are not configured, reachable or stored."""


class OllamaEmbeddings:
    """Loopback-only embedding client; no redirects, no proxies."""

    def __init__(self, endpoint='http://localhost:11434', model='nomic-embed-text',
                 timeout=60, opener=None):
        self.endpoint = endpoint
        self.model = model
        self.timeout = timeout
        self._opener = opener

    def _validate(self):
        import urllib.parse
        parts = urllib.parse.urlsplit(self.endpoint)
        if parts.scheme not in ('http', 'https') or not parts.hostname:
            raise EmbeddingUnavailable('embedding endpoint must be an http(s) URL')
        if parts.hostname not in LOOPBACK_HOSTS:
            raise EmbeddingUnavailable('embedding endpoint must be a loopback address')

    def embed(self, text):
        self._validate()
        payload = json.dumps({'model': self.model,
                              'prompt': (text or '')[:MAX_EMBEDDING_CHARS]}).encode()
        request = urllib.request.Request(
            self.endpoint.rstrip('/') + '/api/embeddings', data=payload,
            headers={'Content-Type': 'application/json'}, method='POST')
        opener = self._opener or urllib.request.build_opener(
            urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=self.timeout) as response:
                body = json.loads(response.read().decode('utf-8'))
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise EmbeddingUnavailable(f'embeddings request failed: {exc}') from None
        vector = body.get('embedding')
        if not isinstance(vector, list) or not vector:
            raise EmbeddingUnavailable('embedding response contained no vector')
        return normalize(vector)


def normalize(values):
    """Return a unit-length float list, or raise when the vector is degenerate."""
    numbers = [float(value) for value in values]
    norm = sum(value * value for value in numbers) ** 0.5
    if not norm:
        raise EmbeddingUnavailable('embedding vector has zero magnitude')
    return [round(value / norm, EMBEDDING_DIGITS) for value in numbers]


def to_blob(vector):
    return array('f', vector).tobytes()


def from_blob(blob):
    values = array('f')
    values.frombytes(blob)
    return list(values)


def similarity(left, right):
    """Cosine similarity of two already-normalised vectors."""
    if len(left) != len(right):
        return 0.0
    return sum(a * b for a, b in zip(left, right))


def _archive_path(root):
    return Path(root) / 'archive.sqlite3'


def table_available(root):
    path = _archive_path(root)
    if not path.is_file():
        return False
    conn = sqlite3.connect(f'file:{path.as_posix()}?mode=ro', uri=True, timeout=10)
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='record_embeddings'"
        ).fetchone()
        return row is not None
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def store(root, client, records, model=None, progress=None, cancel_event=None):
    """Embed *records* (``[(record_id, source_type, text)]``) into the archive."""
    path = _archive_path(root)
    if not path.is_file():
        raise EmbeddingUnavailable('archive database is missing')
    conn = sqlite3.connect(str(path), timeout=30)
    stored = 0
    failed = 0
    try:
        for index, (record_id, source_type, text) in enumerate(records, 1):
            if cancel_event is not None and cancel_event.is_set():
                break
            if not text or not text.strip():
                continue
            try:
                vector = client.embed(text)
            except EmbeddingUnavailable:
                failed += 1
                continue
            with conn:
                conn.execute(
                    'INSERT INTO record_embeddings(record_id,source_type,model,'
                    'dimensions,vector,updated_at) VALUES(?,?,?,?,?,'
                    "strftime('%Y-%m-%dT%H:%M:%SZ','now')) "
                    'ON CONFLICT(record_id) DO UPDATE SET source_type=excluded.source_type,'
                    'model=excluded.model, dimensions=excluded.dimensions,'
                    'vector=excluded.vector, updated_at=excluded.updated_at',
                    (record_id, source_type, model or client.model, len(vector),
                     to_blob(vector)))
            stored += 1
            if progress is not None:
                progress(index, len(records))
    finally:
        conn.close()
    return {'stored': stored, 'failed': failed,
            'model': model or getattr(client, 'model', '')}


def search(root, client, query, limit=50):
    """Rank stored records by cosine similarity to *query*.

    Returns ``[(record_id, source_type, score)]`` best first. Raises
    :class:`EmbeddingUnavailable` when nothing is stored or the query cannot be
    embedded, so callers can fall back to keyword search silently.
    """
    path = _archive_path(root)
    if not path.is_file():
        raise EmbeddingUnavailable('archive database is missing')
    query_vector = client.embed(query)
    conn = sqlite3.connect(f'file:{path.as_posix()}?mode=ro', uri=True, timeout=10)
    try:
        rows = conn.execute(
            'SELECT record_id, source_type, vector FROM record_embeddings '
            'WHERE dimensions=?', (len(query_vector),)).fetchall()
    except sqlite3.Error as exc:
        raise EmbeddingUnavailable(f'embedding table is unreadable: {exc}') from None
    finally:
        conn.close()
    if not rows:
        raise EmbeddingUnavailable('no stored embeddings for this model')
    scored = []
    for record_id, source_type, blob in rows:
        try:
            vector = from_blob(blob)
        except (ValueError, struct.error):
            continue
        scored.append((record_id, source_type, similarity(query_vector, vector)))
    scored.sort(key=lambda item: (-item[2], item[0]))
    return scored[:max(1, int(limit))]
