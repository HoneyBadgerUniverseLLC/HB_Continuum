# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Unified search across email and source-independent records.

Source-specific indexes rank their own matches (FTS5 bm25); the ranked lists
are fused with reciprocal rank fusion, so a result's position reflects
agreement between indexes rather than incomparable raw scores. Snippets are
plain text taken from the stored record, never from a model.

Filters are applied in SQL where the schema supports them and re-checked in
Python as a guard. Exact totals are available unless a tag filter is used,
because tags live in the research overlay and are applied after ranking.
"""
import base64
import heapq
import json
import sqlite3
from collections import deque
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from .catalog import Catalog
from .db import connect as db_connect

SNIPPET_LEN = 200
RRF_K = 60
CATALOG_KINDS = ('post', 'comment', 'message', 'event', 'media', 'reaction',
                 'document')
CATALOG_SOURCES = ('facebook', 'document', 'calendar', 'log')
CATALOG_SOURCE_LABELS = {'facebook': 'Facebook', 'document': 'Document',
                         'calendar': 'Calendar', 'log': 'Log'}

def _timestamp(value):
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (ValueError, TypeError, OverflowError):
        try:
            parsed = datetime.fromisoformat(str(value))
        except (ValueError, TypeError):
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    try:
        return parsed.timestamp()
    except (OverflowError, OSError):
        return None

def _normalize(values):
    if values is None:
        return None
    if isinstance(values, str):
        values = [values]
    cleaned = [value for value in dict.fromkeys(values) if isinstance(value, str) and value]
    return cleaned or None

def _in_clause(column, values):
    return column + ' IN (' + ','.join('?' for _ in values) + ')', list(values)

def _tagged_hashes(root, tags):
    path = Path(root) / 'research.sqlite3'
    if not path.is_file():
        return set()
    conn = db_connect(str(path), timeout=30)
    conn.execute('PRAGMA query_only=ON')
    try:
        values = list(dict.fromkeys(tags))
        placeholders = ','.join('?' for _ in values)
        return {h for h, in conn.execute(
            f'SELECT DISTINCT hash FROM tags WHERE tag IN ({placeholders})', values)}
    except sqlite3.OperationalError:
        return set()
    finally:
        conn.close()

def _email_where(senders, after, before, disabled_accounts=None):
    clauses = []
    params = []
    if senders:
        clause, values = _in_clause('m.sender', senders)
        clauses.append(clause)
        params.extend(values)
    if after is not None:
        clauses.append('m.sort_ts>=?')
        params.append(int(after))
    if before is not None:
        clauses.append('m.sort_ts<?')
        params.append(int(before))
    if disabled_accounts:
        values = sorted(disabled_accounts)
        placeholders = ','.join('?' for _ in values)
        clauses.append(
            '(NOT EXISTS (SELECT 1 FROM origins o WHERE o.hash=m.hash) OR EXISTS '
            '(SELECT 1 FROM origins o WHERE o.hash=m.hash AND o.account NOT IN ('
            + placeholders + ')))')
        params.extend(values)
    return (' AND ' + ' AND '.join(clauses)) if clauses else '', params

def _disabled_sources(root):
    """Accounts and catalog source types explicitly disabled for new ingestion."""
    path = Path(root) / 'archive.sqlite3'
    if not path.is_file():
        return set(), set()
    conn = db_connect(str(path), timeout=30)
    conn.execute('PRAGMA query_only=ON')
    try:
        rows = conn.execute(
            "SELECT source, source_key FROM source_settings WHERE disabled_at IS NOT NULL"
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        conn.close()
    return ({key for source, key in rows if source == 'email'},
            {key for source, key in rows if source == 'catalog'})

def _email_count(root, query, senders=None, after=None, before=None,
                 disabled_accounts=None):
    conn = db_connect(str(Path(root) / 'archive.sqlite3'), timeout=30)
    try:
        extra, params = _email_where(senders, after, before, disabled_accounts)
        sql = ('SELECT count(*) FROM search JOIN messages m ON m.hash = search.hash '
               f'WHERE search MATCH ?{extra}')
        try:
            return conn.execute(sql, (query, *params)).fetchone()[0]
        except sqlite3.OperationalError:
            return None
    finally:
        conn.close()

def _catalog_count(root, source_type, query, senders=None, kinds=None,
                   after=None, before=None):
    catalog = Catalog(root)
    try:
        return catalog.count_ranked(query, source_type, actor=senders,
                                    kinds=kinds, after=after, before=before)
    finally:
        catalog.close()

def _matches(item, senders, kinds, tagged):
    if senders and item['actor'] not in senders:
        return False
    if kinds and item['kind'] not in kinds:
        return False
    if tagged is not None and item['source'] == 'email' and item['id'] not in tagged:
        return False
    return True

def _public(item):
    return {'source': item['source'], 'id': item['id'], 'kind': item['kind'],
            'title': item['title'], 'actor': item['actor'], 'date': item['date'],
            'snippet': item['snippet']}

def _stream_key(item):
    return (-1.0 / (RRF_K + item['_rank'] + 1),
            -(item['_timestamp'] or 0), item['source'], item['id'])

class _RankedStream:
    """One index's post-filter matches in rank order, pulled lazily.

    Rows are fetched in bounded batches from a single read-only connection, so
    the merge never materializes the full match set in Python memory.
    """

    def __init__(self, conn, sql, params, mapper, accept, cancel=None):
        self._conn = conn
        self._cancel = cancel
        self._mapper = mapper
        self._accept = accept
        self._last_id = None
        self._rank = 0
        self._closed = False
        self._rows = deque()
        try:
            self._cursor = conn.execute(sql, params)
        except sqlite3.OperationalError:
            self._cursor = None
            self.close()

    def __iter__(self):
        return self

    def __next__(self):
        while not self._closed:
            if self._cancel is not None and self._cancel.is_set():
                self.close()
                raise StopIteration
            if not self._rows:
                try:
                    self._rows.extend(self._cursor.fetchmany(200))
                except sqlite3.OperationalError:
                    self.close()
                    raise StopIteration
                if not self._rows:
                    self.close()
                    raise StopIteration
            item, stamp = self._mapper(self._rows.popleft())
            if item['id'] == self._last_id:
                continue
            self._last_id = item['id']
            if not self._accept(item, stamp):
                continue
            item['_rank'] = self._rank
            item['_timestamp'] = stamp
            self._rank += 1
            return item
        raise StopIteration

    def close(self):
        if not self._closed:
            self._closed = True
            self._rows.clear()
            try:
                self._conn.close()
            except sqlite3.Error:
                pass

class _ListStream:
    """A precomputed ranked list exposed with the same interface as a stream."""

    def __init__(self, items):
        self._items = deque(items)
        self._rank = 0

    def __iter__(self):
        return self

    def __next__(self):
        while self._items:
            item = self._items.popleft()
            item['_rank'] = self._rank
            self._rank += 1
            return item
        raise StopIteration

    def close(self):
        self._items.clear()


def _semantic_stream(root, query, limit, senders, kinds, after, before, tagged,
                     model=None):
    """Optional vector candidate list, fused by the same RRF merge.

    Any failure - embeddings disabled, Ollama unreachable, no stored vectors -
    returns ``None`` so the caller keeps the pure FTS5 path.
    """
    from . import embeddings as embedding_module
    from .preferences import load as load_prefs
    try:
        prefs = load_prefs(root)
    except (OSError, ValueError):
        return None
    if not prefs.get('embeddings_enabled'):
        return None
    client = embedding_module.OllamaEmbeddings(
        prefs.get('ai_endpoint', 'http://localhost:11434'),
        model or prefs.get('ai_embedding_model', 'nomic-embed-text'))
    try:
        scored = embedding_module.search(root, client, query, limit)
    except Exception:
        return None
    items = []
    for record_id, source_type, _score in scored:
        hydrated = _hydrate(root, record_id, source_type)
        if hydrated is None:
            continue
        item, stamp = hydrated
        if not _matches(item, senders, kinds, tagged):
            continue
        if not _accept_range(stamp, after, before):
            continue
        item['_timestamp'] = stamp
        items.append(item)
    return _ListStream(items) if items else None


def _accept_range(stamp, after, before):
    if after is None and before is None:
        return True
    if stamp is None:
        return False
    if after is not None and stamp < after:
        return False
    if before is not None and stamp >= before:
        return False
    return True


def _hydrate(root, record_id, source_type):
    """Resolve one stored record into the same shape the index streams emit."""
    if source_type == 'email':
        path = Path(root) / 'archive.sqlite3'
        if not path.is_file():
            return None
        conn = db_connect(str(path), timeout=30)
        conn.execute('PRAGMA query_only=ON')
        try:
            row = conn.execute('SELECT subject, sender, date, body FROM messages '
                               'WHERE hash=?', (record_id,)).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        return ({'source': 'email', 'id': record_id, 'kind': 'message',
                 'title': row[0] or '', 'actor': row[1] or '', 'date': row[2] or '',
                 'snippet': (row[3] or '')[:SNIPPET_LEN]}, _timestamp(row[2]))
    path = Path(root) / 'catalog.sqlite3'
    if not path.is_file():
        return None
    conn = db_connect(str(path), timeout=30)
    conn.execute('PRAGMA query_only=ON')
    try:
        row = conn.execute('SELECT source_type, source_key, record_kind, actor, '
                           'occurred_at, body FROM records WHERE record_id=?',
                           (record_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    return ({'source': row[0], 'id': record_id, 'kind': row[2],
             'title': row[1] or '', 'actor': row[3] or '', 'date': row[4] or '',
             'snippet': (row[5] or '')[:SNIPPET_LEN]}, _timestamp(row[4]))


def _email_stream(root, query, senders, kinds, tagged, after, before,
                  disabled_accounts, cancel):
    if kinds and 'message' not in kinds:
        return None
    if tagged is not None and not tagged:
        return None
    path = Path(root) / 'archive.sqlite3'
    if not path.is_file():
        return None
    conn = db_connect(str(path), timeout=30)
    conn.execute('PRAGMA query_only=ON')
    extra, params = _email_where(senders, after, before, disabled_accounts)
    sql = ("SELECT search.hash, m.subject, m.sender, m.date, "
           "snippet(search, -1, '', '', '...', 24) "
           "FROM search JOIN messages m ON m.hash = search.hash "
           f"WHERE search MATCH ?{extra} ORDER BY bm25(search), m.hash")
    def mapper(row):
        return ({'source': 'email', 'id': row[0], 'kind': 'message',
                 'title': row[1] or '', 'actor': row[2] or '',
                 'date': row[3] or '', 'snippet': row[4] or ''},
                _timestamp(row[3]))
    def accept(item, stamp):
        if after is not None or before is not None:
            if stamp is None:
                return False
            if after is not None and stamp < after:
                return False
            if before is not None and stamp >= before:
                return False
        return _matches(item, senders, kinds, tagged)
    return _RankedStream(conn, sql, (query, *params), mapper, accept, cancel)

def _catalog_stream(root, query, senders, kinds, after, before, sources, cancel):
    path = Path(root) / 'catalog.sqlite3'
    if not path.is_file() or not sources:
        return None
    conn = db_connect(str(path), timeout=30)
    conn.execute('PRAGMA query_only=ON')
    source_clause = ','.join('?' for _ in sources)
    clauses = [f'r.source_type IN ({source_clause})', 'record_search MATCH ?']
    params = [*sources, query]
    if senders:
        clause, values = _in_clause('r.actor', senders)
        clauses.append(clause)
        params.extend(values)
    if kinds:
        clause, values = _in_clause('r.record_kind', kinds)
        clauses.append(clause)
        params.extend(values)
    if after is not None:
        clauses.append('r.occurred_at>=?')
        params.append(datetime.fromtimestamp(after, timezone.utc).isoformat())
    if before is not None:
        clauses.append('r.occurred_at<?')
        params.append(datetime.fromtimestamp(before, timezone.utc).isoformat())
    sql = ('SELECT r.record_id, r.source_type, r.source_key, r.record_kind, r.actor, '
           "r.occurred_at, r.body, snippet(record_search, -1, '', '', '...', 32) "
           'FROM records r JOIN record_search ON record_search.rowid = r.rowid '
           'WHERE ' + ' AND '.join(clauses) +
           ' ORDER BY bm25(record_search), r.record_id')
    def mapper(row):
        return ({'source': row[1], 'id': row[0], 'kind': row[3],
                 'title': row[2] or '', 'actor': row[4] or '',
                 'date': row[5] or '',
                 'snippet': (row[7] or row[6] or '')[:SNIPPET_LEN]},
                _timestamp(row[5]))
    def accept(item, stamp):
        if after is not None or before is not None:
            if stamp is None:
                return False
            if after is not None and stamp < after:
                return False
            if before is not None and stamp >= before:
                return False
        return _matches(item, senders, kinds, None)
    return _RankedStream(conn, sql, tuple(params), mapper, accept, cancel)

def search_unified_page(root, query, offset=0, limit=100,
                        sources=('email', 'facebook', 'document'),
                        after=None, before=None, senders=None, kinds=None, tags=None,
                        exclude_disabled=False, cancel=None, semantic=False):
    """Return one page of fused results ranked over the complete match sets.

    Source indexes are streamed in rank order and merged lazily, so results
    beyond any fixed candidate ceiling remain reachable without materializing
    the archive in memory. Filters and disabled-source rules are applied before
    a record receives its rank. `cancel` is an optional event-like object with
    an `is_set()` method; a cancelled request returns its partial page flagged
    `cancelled` rather than pretending the result set was complete.
    """
    offset = max(0, int(offset))
    limit = max(1, min(int(limit), 5000))
    senders = _normalize(senders)
    kinds = _normalize(kinds)
    tags = _normalize(tags)
    if not isinstance(query, str) or not query.strip():
        return {'items': [], 'has_more': False, 'scanned': 0, 'cancelled': False}
    if cancel is not None and cancel.is_set():
        return {'items': [], 'has_more': False, 'scanned': 0, 'cancelled': True}
    disabled_accounts, disabled_catalog = (
        _disabled_sources(root) if exclude_disabled else (set(), set()))
    tagged = _tagged_hashes(root, tags) if tags else None
    catalog_kinds = [kind for kind in kinds if kind in CATALOG_KINDS] if kinds else None
    catalog_sources = [source for source in sources if source in CATALOG_SOURCES
                       and source not in disabled_catalog]
    streams = []
    if 'email' in sources:
        stream = _email_stream(root, query, senders, kinds, tagged, after, before,
                               disabled_accounts, cancel)
        if stream is not None:
            streams.append(stream)
    if catalog_sources and tags is None and (not kinds or catalog_kinds):
        stream = _catalog_stream(root, query, senders, catalog_kinds, after, before,
                                 catalog_sources, cancel)
        if stream is not None:
            streams.append(stream)
    if semantic:
        vector_stream = _semantic_stream(root, query, max(50, limit), senders, kinds,
                                         after, before, tagged)
        if vector_stream is not None:
            streams.append(vector_stream)
    heap = []
    page = []
    scanned = 0
    has_more = False
    try:
        for index, stream in enumerate(streams):
            try:
                item = next(stream)
            except StopIteration:
                continue
            heapq.heappush(heap, (_stream_key(item), index, item, stream))
        if cancel is not None and cancel.is_set():
            return {'items': [], 'has_more': False, 'scanned': 0, 'cancelled': True}
        seen = set()
        while heap:
            if cancel is not None and cancel.is_set():
                return {'items': page, 'has_more': True, 'scanned': scanned,
                        'cancelled': True}
            _, index, item, stream = heapq.heappop(heap)
            marker = (item['source'], item['id'])
            if marker in seen:
                try:
                    nxt = next(stream)
                except StopIteration:
                    continue
                heapq.heappush(heap, (_stream_key(nxt), index, nxt, stream))
                continue
            seen.add(marker)
            if scanned >= offset:
                if len(page) < limit:
                    page.append(_public(item))
                else:
                    has_more = True
                    break
            scanned += 1
            try:
                nxt = next(stream)
            except StopIteration:
                continue
            heapq.heappush(heap, (_stream_key(nxt), index, nxt, stream))
        cancelled = cancel is not None and cancel.is_set()
        return {'items': page, 'has_more': has_more or cancelled, 'scanned': scanned,
                'cancelled': cancelled}
    finally:
        for stream in streams:
            stream.close()

def search_unified(root, query, limit=100, sources=('email', 'facebook', 'document'),
                   after=None, before=None, senders=None, kinds=None, tags=None,
                   exclude_disabled=False):
    """Fused, filtered search. `tags` matches any listed tag (email only).

    This compatibility wrapper returns the first `limit` results. Paged
    callers should use `search_unified_page` so later results remain reachable.
    With `exclude_disabled`, records belonging only to disabled email accounts
    or disabled catalog source types are omitted. Messages shared with an
    enabled account, and messages imported from `.eml` files, remain visible.
    """
    return search_unified_page(
        root, query, offset=0, limit=limit, sources=sources, after=after,
        before=before, senders=senders, kinds=kinds, tags=tags,
        exclude_disabled=exclude_disabled)['items']

def search_unified_count(root, query, sources=('email', 'facebook', 'document'),
                         after=None, before=None, senders=None, kinds=None, tags=None,
                         exclude_disabled=False):
    """Exact total across sources, or None when a tag filter makes it inexact."""
    senders = _normalize(senders)
    kinds = _normalize(kinds)
    tags = _normalize(tags)
    if tags:
        return None
    disabled_accounts, disabled_catalog = (
        _disabled_sources(root) if exclude_disabled else (set(), set()))
    total = 0
    if 'email' in sources and (not kinds or 'message' in kinds):
        count = _email_count(root, query, senders, after, before, disabled_accounts)
        if count is None:
            return None
        total += count
    catalog_kinds = [kind for kind in kinds if kind in CATALOG_KINDS] if kinds else None
    catalog_sources = [source for source in sources if source in CATALOG_SOURCES
                       and source not in disabled_catalog]
    if catalog_sources and (not kinds or catalog_kinds):
        for source in catalog_sources:
            count = _catalog_count(root, source, query, senders, catalog_kinds,
                                   after, before)
            if count is None:
                return None
            total += count
    return total

def validate_query(root, query):
    """Return whether the FTS5 expression is accepted, with an explanation.

    Search currently treats a rejected expression as no matches. This check
    runs the expression against every available index without returning rows,
    so the UI can explain a syntax problem instead of showing an empty list.
    """
    if not isinstance(query, str) or not query.strip():
        return {'valid': False, 'message': 'Enter a non-empty search query.'}
    root = Path(root)
    errors = []
    tried = 0
    attempts = []
    if (root / 'archive.sqlite3').is_file():
        attempts.append(('archive.sqlite3', 'SELECT 1 FROM search WHERE search MATCH ? LIMIT 1'))
    if (root / 'catalog.sqlite3').is_file():
        attempts.append(('catalog.sqlite3',
                         'SELECT 1 FROM record_search WHERE record_search MATCH ? LIMIT 1'))
    if not attempts:
        return {'valid': False, 'message': 'This archive has no searchable index.'}
    for filename, sql in attempts:
        tried += 1
        conn = db_connect(str(root / filename), timeout=30)
        conn.execute('PRAGMA query_only=ON')
        try:
            conn.execute(sql, (query,)).fetchone()
            return {'valid': True, 'message': ''}
        except sqlite3.OperationalError as exc:
            errors.append(str(exc))
        finally:
            conn.close()
    message = errors[0] if errors else 'The query was rejected by the index.'
    return {'valid': False,
            'message': f'{message}. Use quotes for phrases, * for a prefix, and uppercase '
                       'AND/OR/NOT for boolean expressions.'}


TIMELINE_SOURCES = ('email', 'facebook', 'document')
CATALOG_EPOCH = "CAST(strftime('%s', r.occurred_at) AS INTEGER)"


def _encode_cursor(item):
    raw = json.dumps({'t': item['timestamp'], 's': item['source'],
                      'i': item['record_id']}, separators=(',', ':'))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip('=')


def _decode_cursor(cursor):
    """Decode an opaque cursor into ``(timestamp, source, record_id)``."""
    if cursor is None:
        return None
    if not isinstance(cursor, str) or not cursor:
        raise ValueError('cursor must be an opaque non-empty string')
    padded = cursor + '=' * (-len(cursor) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(padded.encode()).decode())
        stamp, source, record = payload['t'], payload['s'], payload['i']
    except (ValueError, KeyError, TypeError):
        raise ValueError('cursor is not a valid timeline position') from None
    if stamp is not None and (not isinstance(stamp, int) or isinstance(stamp, bool)):
        raise ValueError('cursor is not a valid timeline position')
    if not isinstance(source, str) or not isinstance(record, str):
        raise ValueError('cursor is not a valid timeline position')
    return (None if stamp is None else int(stamp), source, record)


def _cursor_clause(stamp_column, source_expression, record_column, cursor, descending):
    """WHERE fragment selecting rows strictly after *cursor* in timeline order.

    Ordering is timestamp (descending by default, undated last), then source,
    then record id. Undated rows only become reachable once the cursor has
    moved past every dated row.
    """
    if cursor is None:
        return '', []
    stamp, source, record = cursor
    if stamp is None:
        return (f'({stamp_column} IS NULL AND ({source_expression}>? OR '
                f'({source_expression}=? AND {record_column}>?)))',
                [source, source, record])
    comparison = '<' if descending else '>'
    return (f'({stamp_column}{comparison}? OR ({stamp_column}=? AND {source_expression}>?) '
            f'OR ({stamp_column}=? AND {source_expression}=? AND {record_column}>?) '
            f'OR {stamp_column} IS NULL)',
            [stamp, stamp, source, stamp, source, record])


def _timeline_email(root, cursor, limit, descending, sender, after, before,
                    exclude_disabled):
    path = Path(root) / 'archive.sqlite3'
    if not path.is_file():
        return []
    from .dispatch import _visible_message_filter
    conn = db_connect(str(path), timeout=30)
    conn.execute('PRAGMA query_only=ON')
    try:
        visibility, visibility_params = _visible_message_filter(conn, exclude_disabled)
        clauses = []
        params = []
        if visibility:
            clauses.append(visibility)
            params.extend(visibility_params)
        if sender:
            clauses.append('m.sender=?')
            params.append(sender)
        if after is not None:
            clauses.append('m.sort_ts>=?')
            params.append(int(after))
        if before is not None:
            clauses.append('m.sort_ts<?')
            params.append(int(before))
        keyset, values = _cursor_clause('m.sort_ts', "'email'", 'm.hash', cursor,
                                       descending)
        if keyset:
            clauses.append(keyset)
            params.extend(values)
        if cursor is not None and cursor[0] is None:
            clauses.append('m.sort_ts IS NULL')
        direction = 'DESC' if descending else 'ASC'
        sql = ('SELECT m.hash, m.subject, m.sender, m.date, m.sort_ts FROM messages m '
               + ('WHERE ' + ' AND '.join(clauses) + ' ' if clauses else '')
               + f'ORDER BY m.sort_ts IS NULL, m.sort_ts {direction}, m.hash ASC '
                 'LIMIT ?')
        params.append(limit + 1)
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()
    return [{'source': 'email', 'record_id': digest, 'hash': digest,
             'kind': 'message', 'title': subject or '', 'actor': actor or '',
             'date': date or '', 'timestamp': stamp}
            for digest, subject, actor, date, stamp in rows]


def _timeline_catalog(root, cursor, limit, descending, sender, after, before,
                      sources):
    path = Path(root) / 'catalog.sqlite3'
    if not path.is_file() or not sources:
        return []
    conn = db_connect(str(path), timeout=30)
    conn.execute('PRAGMA query_only=ON')
    try:
        marks = ','.join('?' for _ in sources)
        clauses = [f'r.source_type IN ({marks})']
        params = list(sources)
        if sender:
            clauses.append('r.actor=?')
            params.append(sender)
        if after is not None:
            clauses.append(f'{CATALOG_EPOCH}>=?')
            params.append(int(after))
        if before is not None:
            clauses.append(f'{CATALOG_EPOCH}<?')
            params.append(int(before))
        keyset, values = _cursor_clause(CATALOG_EPOCH, 'r.source_type',
                                        'r.record_id', cursor, descending)
        if keyset:
            clauses.append(keyset)
            params.extend(values)
        direction = 'DESC' if descending else 'ASC'
        sql = ('SELECT r.record_id, r.source_type, r.source_key, r.record_kind, '
               f'r.actor, r.occurred_at, {CATALOG_EPOCH} AS epoch FROM records r '
               'WHERE ' + ' AND '.join(clauses) +
               f' ORDER BY epoch IS NULL, epoch {direction}, r.source_type ASC, '
               'r.record_id ASC LIMIT ?')
        params.append(limit + 1)
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()
    return [{'source': source, 'record_id': record, 'hash': None, 'kind': kind,
             'title': key or '', 'actor': actor or '', 'date': occurred or '',
             'timestamp': stamp}
            for record, source, key, kind, actor, occurred, stamp in rows]


def _timeline_key(item, descending):
    stamp = item['timestamp']
    if stamp is None:
        return (1, 0, item['source'], item['record_id'])
    return (0, -stamp if descending else stamp, item['source'], item['record_id'])


def timeline_page(root, cursor=None, limit=100, order='desc',
                  sources=TIMELINE_SOURCES, sender=None, after=None, before=None,
                  exclude_disabled=False):
    """One deterministic keyset page of the merged cross-source timeline.

    Ordering is ``(normalized timestamp, source, record id)`` - newest first by
    default, undated records last - so a page boundary is a position rather than
    an offset. No entry is skipped or repeated and no total row cap applies.
    """
    if order not in ('asc', 'desc'):
        raise ValueError('order must be asc or desc')
    try:
        size = int(limit)
    except (TypeError, ValueError):
        raise ValueError('limit must be an integer') from None
    if size < 1:
        raise ValueError('limit must be at least 1')
    for name, value in (('after', after), ('before', before)):
        if value is not None and (not isinstance(value, int) or isinstance(value, bool)):
            raise ValueError(f'{name} must be a UTC epoch integer')
    if sender is not None and not isinstance(sender, str):
        raise ValueError('sender must be a string')
    resolved = _decode_cursor(cursor)
    descending = order == 'desc'
    selected = [source for source in (sources or TIMELINE_SOURCES)
                if source in TIMELINE_SOURCES]
    disabled_catalog: set[str] = set()
    if exclude_disabled:
        _, disabled_catalog = _disabled_sources(root)
    entries = []
    if 'email' in selected:
        entries.extend(_timeline_email(root, resolved, size, descending, sender,
                                       after, before, exclude_disabled))
    catalog_sources = [source for source in selected
                       if source in CATALOG_SOURCES and source not in disabled_catalog]
    if catalog_sources:
        entries.extend(_timeline_catalog(root, resolved, size, descending, sender,
                                         after, before, catalog_sources))
    entries.sort(key=lambda item: _timeline_key(item, descending))
    page = entries[:size]
    has_more = len(entries) > size
    return {'items': page,
            'next_cursor': _encode_cursor(page[-1]) if page and has_more else None,
            'has_more': has_more,
            'order': order}
