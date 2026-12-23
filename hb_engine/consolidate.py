# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Inspect several archives and plan a consolidated destination.

Consolidation has to answer "what would happen" before it changes anything, so
this module is read-only by construction:

* every source database is opened with ``mode=ro`` and ``query_only``;
* nothing is copied, migrated or rewritten;
* an encrypted source is opened only when its password is supplied, and is
  otherwise reported as locked with a problem entry rather than skipped
  silently.

``preview`` then describes the destination: how many records are unique across
the sources, how much content deduplicates, where names collide, and whether the
target volume has room. It never creates the destination.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import tempfile
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path

from . import db as db_module
from .migrations import current_version
from .rawstore import RawStore, RawStoreError

DATABASES = ('archive.sqlite3', 'catalog.sqlite3', 'research.sqlite3')
MANIFEST = 'consolidation-plan.json'


class ConsolidationError(ValueError):
    """A consolidation cannot proceed as requested."""


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _ro(path, key=None):
    """Open a database strictly read-only, encrypted only with a supplied key."""
    if not path.is_file():
        return None
    if key is None:
        conn = sqlite3.connect(f'file:{path.as_posix()}?mode=ro', uri=True, timeout=10)
        conn.execute('PRAGMA query_only=ON')
        return conn
    conn = db_module.connect(path, key=key, readonly=True)
    return conn


def _version(conn):
    if conn is None:
        return None
    try:
        return current_version(conn)
    except sqlite3.Error:
        return None


def _count(conn, sql, params=()):
    if conn is None:
        return 0
    try:
        return int(conn.execute(sql, params).fetchone()[0])
    except sqlite3.Error:
        return 0


def _table_exists(conn, name):
    if conn is None:
        return False
    try:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,)).fetchone() is not None
    except sqlite3.Error:
        return False


def source_keys(root, password):
    """Return ``(database_key, content_key)`` for an encrypted source.

    The database key opens the SQLCipher files; the content key opens preserved
    objects and sealed message copies. They are different keys, and conflating
    them makes every encrypted source look corrupted.
    """
    from . import objects_crypto
    from .encryption import EncryptionError, _derive_key, read_descriptor
    descriptor = read_descriptor(root)
    try:
        key = _derive_key(password, descriptor)
        content = None
        if descriptor.get('version') == 2:
            content = objects_crypto.unwrap_content_key(
                key, descriptor['wrapped_content_key'])
        return key, content
    except (EncryptionError, objects_crypto.ObjectAuthenticationError):
        raise ConsolidationError(
            f'{root}: incorrect password or unreadable encrypted archive') from None


def source_password_key(root, password):
    """Derive the database key for an encrypted source, or raise."""
    return source_keys(root, password)[0]


def inspect_source(path, password=None):
    """Describe one archive without changing anything."""
    root = Path(path).expanduser()
    report = {
        'path': str(root),
        'exists': root.is_dir(),
        'readable': False,
        'encrypted': (root / '.hb-encryption.json').is_file(),
        'locked': False,
        'schema': {'archive': None, 'catalog': None, 'research': None},
        'messages': 0, 'records': 0, 'objects': 0, 'object_bytes': 0,
        'raw_files': 0, 'raw_bytes': 0,
        'collections': 0, 'dossiers': 0, 'journal_entries': 0,
        'entities': 0, 'summaries': 0,
        'missing_raw': 0, 'problems': [],
    }
    if not report['exists']:
        report['problems'].append('no such directory')
        return report
    if not (root / 'archive.sqlite3').is_file():
        report['problems'].append('no archive.sqlite3: not an HB Continuum archive')
        return report
    key = None
    content = None
    if report['encrypted']:
        if password is None:
            report['locked'] = True
            report['problems'].append(
                'encrypted archive needs its password before it can be inspected')
            return report
        key, content = source_keys(root, password)
    connections = {}
    try:
        for name in DATABASES:
            connections[name] = _ro(root / name, key)
        archive = connections['archive.sqlite3']
        catalog = connections['catalog.sqlite3']
        research = connections['research.sqlite3']
        report['schema'] = {'archive': _version(archive),
                            'catalog': _version(catalog),
                            'research': _version(research)}
        report['messages'] = _count(archive, 'SELECT count(*) FROM messages')
        report['records'] = _count(catalog, 'SELECT count(*) FROM records')
        report['objects'] = _count(catalog, 'SELECT count(*) FROM objects')
        report['object_bytes'] = _count(
            catalog, 'SELECT COALESCE(sum(stored_size),0) FROM objects')
        report['collections'] = _count(research, 'SELECT count(*) FROM collections')
        report['dossiers'] = _count(research, 'SELECT count(*) FROM dossiers')
        report['journal_entries'] = _count(
            research, 'SELECT count(*) FROM journal_entries WHERE deleted_at IS NULL')
        report['entities'] = _count(archive, 'SELECT count(*) FROM entities')
        report['summaries'] = _count(research, 'SELECT count(*) FROM summaries')
        expected = {row[0] for row in archive.execute('SELECT hash FROM messages')}
        observed = set()
        try:
            # RawStore's constructor creates the directory. Never invoke it
            # against a missing source directory during read-only inspection.
            raw_dir = root / 'raw'
            if raw_dir.is_symlink():
                raise RawStoreError('unsafe raw directory')
            if raw_dir.is_dir():
                store = RawStore(root, content_key=content)
                for digest in store.digests():
                    observed.add(digest)
                    try:
                        report['raw_bytes'] += store.path(digest).stat().st_size
                    except OSError:
                        pass
                    if not store.verify(digest):
                        report['problems'].append(f'message copy failed verification: {digest}')
        except (RawStoreError, OSError) as exc:
            report['problems'].append(f'raw store unreadable: {type(exc).__name__}')
        report['raw_files'] = len(observed)
        report['missing_raw'] = len(expected - observed)
        report['unexpected_raw'] = len(observed - expected)
        if expected and not observed:
            report['problems'].append('messages stored but no message copies found')
        elif report['missing_raw']:
            report['problems'].append(f"{report['missing_raw']} message copies missing")
        if report['unexpected_raw']:
            report['problems'].append(f"{report['unexpected_raw']} unexpected raw message copies")
        report['readable'] = True
    finally:
        for conn in connections.values():
            if conn is not None:
                conn.close()
    return report


def _database_key(root, report, password, keys=None):
    """The SQLCipher key for a source, derived once per run when supplied."""
    if not report['encrypted']:
        return None
    if keys is not None:
        return keys[0]
    if password is None:
        return None
    return source_keys(root, password)[0]


def _message_hashes(report, path, password=None, keys=None):
    root = Path(path).expanduser()
    key = _database_key(root, report, password, keys)
    conn = _ro(root / 'archive.sqlite3', key)
    try:
        return {row[0] for row in conn.execute('SELECT hash FROM messages')}
    except sqlite3.Error:
        return set()
    finally:
        conn.close()


def _object_hashes(path, report, password=None, keys=None):
    root = Path(path).expanduser()
    key = _database_key(root, report, password, keys)
    conn = _ro(root / 'catalog.sqlite3', key)
    if conn is None:
        return {}
    try:
        return {row[0]: row[1] for row in
                conn.execute('SELECT content_hash, stored_size FROM objects')}
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


def _names(path, report, sql, password=None, keys=None):
    root = Path(path).expanduser()
    key = _database_key(root, report, password, keys)
    conn = _ro(root / (sql['db']), key)
    if conn is None:
        return set()
    try:
        return {row[0] for row in conn.execute(sql['sql'])}
    except sqlite3.Error:
        return set()
    finally:
        conn.close()


def inspect(sources, passwords=None):
    """Inspect every source. ``passwords`` maps a source path to its password."""
    passwords = passwords or {}
    reports = [inspect_source(source, passwords.get(str(Path(source).expanduser())))
               for source in sources]
    return {'sources': reports,
            'totals': {
                'sources': len(reports),
                'readable': sum(1 for report in reports if report['readable']),
                'locked': sum(1 for report in reports if report['locked']),
                'messages': sum(report['messages'] for report in reports),
                'objects': sum(report['objects'] for report in reports),
                'object_bytes': sum(report['object_bytes'] for report in reports),
            },
            'problems': [{'path': report['path'], 'problem': problem}
                         for report in reports for problem in report['problems']],
            'inspected_at': _now()}


COLLISION_QUERIES = {
    'collections': {'db': 'research.sqlite3',
                    'sql': 'SELECT workspace || " / " || name FROM collections'},
    'dossiers': {'db': 'research.sqlite3',
                 'sql': 'SELECT workspace || " / " || name FROM dossiers'},
    'entities': {'db': 'archive.sqlite3',
                 'sql': 'SELECT canonical_name FROM entities'},
}


def _source_revision(path):
    """Fingerprint database/descriptor bytes and nonempty WALs conservatively.

    A surprising change (including a checkpoint) invalidates the migration
    plan rather than silently reusing progress. Reads do not hash SHM locks.
    """
    root = Path(path).expanduser().resolve()
    if (root / '.hb-rotation-pending').exists():
        raise ConsolidationError(f'{root}: password rotation recovery required')
    result = hashlib.sha256()
    for name in (*DATABASES, '.hb-encryption.json',
                 *(name + '-wal' for name in DATABASES)):
        file = root / name
        if file.is_symlink():
            raise ConsolidationError(f'{root}: unsafe source database entry {name}')
        result.update(name.encode('ascii') + b'\0')
        if not file.exists() or (name.endswith('-wal') and file.stat().st_size == 0):
            result.update(b'missing\n')
            continue
        if not file.is_file():
            raise ConsolidationError(f'{root}: invalid source database entry {name}')
        try:
            with file.open('rb') as handle:
                result.update(hashlib.file_digest(handle, 'sha256').digest())
        except OSError as exc:
            raise ConsolidationError(f'{root}: source changed or could not be read ({name})') from exc
    return result.hexdigest()


def _identity_digest(values):
    """A stable fingerprint of unique content IDs without recording the IDs."""
    result = hashlib.sha256()
    for value in sorted(set(values)):
        result.update(str(value).encode('ascii'))
        result.update(b'\n')
    return result.hexdigest()


def preview(sources, destination=None, passwords=None, free_bytes=None):
    """Plan a consolidation. Creates nothing and modifies nothing."""
    passwords = passwords or {}
    sources = list(sources)
    revisions = [_source_revision(source) for source in sources]
    listing = inspect(sources, passwords)
    reports = listing['sources']
    if not any(report['readable'] for report in reports):
        raise ConsolidationError(
            'no readable source archive; supply a password for encrypted sources')

    seen_messages = {}
    message_duplicates = 0
    unique_messages = 0
    object_sizes = {}
    object_duplicates = 0
    derived = {report['path']: source_keys(Path(report['path']), passwords[
        str(Path(report['path']).expanduser())]) if report['encrypted']
        else (None, None)
        for report in reports if report['readable'] and report['encrypted']}
    for source, report in zip(sources, reports):
        if not report['readable']:
            continue
        password = passwords.get(str(Path(source).expanduser()))
        keys = derived.get(report['path'])
        for digest in _message_hashes(report, source, password, keys):
            if digest in seen_messages:
                message_duplicates += 1
            else:
                seen_messages[digest] = report['path']
                unique_messages += 1
        for content_hash, stored_size in _object_hashes(
                source, report, password, keys).items():
            if content_hash in object_sizes:
                object_duplicates += 1
            else:
                object_sizes[content_hash] = stored_size

    collisions = {}
    for kind, query in COLLISION_QUERIES.items():
        seen = {}
        clashes = []
        for source, report in zip(sources, reports):
            if not report['readable']:
                continue
            password = passwords.get(str(Path(source).expanduser()))
            keys = derived.get(report['path'])
            for name in _names(source, report, query, password, keys):
                if name in seen and seen[name] != report['path']:
                    clashes.append({'name': name, 'sources': [seen[name], report['path']]})
                else:
                    seen[name] = report['path']
        if clashes:
            collisions[kind] = clashes

    if revisions != [_source_revision(source) for source in sources]:
        raise ConsolidationError('source revision changed during preview; retry')
    unique_object_bytes = sum(object_sizes.values())
    unique_raw_bytes = sum(report['raw_bytes'] for report in reports
                           if report['readable'])
    required = unique_object_bytes + unique_raw_bytes
    plan = {
        'destination': str(Path(destination).expanduser()) if destination else None,
        'sources': [{'path': report['path'], 'readable': report['readable'],
                     'locked': report['locked'], 'encrypted': report['encrypted'],
                     'messages': report['messages'], 'objects': report['objects'],
                     'revision': revision}
                    for report, revision in zip(reports, revisions)],
        'messages': {'copied': listing['totals']['messages'],
                     'unique': unique_messages,
                     'duplicates': message_duplicates,
                     'identity': _identity_digest(seen_messages)},
        'objects': {'copied': listing['totals']['objects'],
                    'unique': len(object_sizes),
                    'duplicates': object_duplicates,
                    'unique_bytes': unique_object_bytes,
                    'identity': _identity_digest(object_sizes)},
        'raw_bytes': unique_raw_bytes,
        'estimated_bytes': required,
        'free_bytes': free_bytes,
        'sufficient': None if free_bytes is None else free_bytes > required,
        'collisions': collisions,
        'problems': listing['problems'],
        'warnings': [
            'User-authored research notes with the same name in two archives '
            'will be reported, never merged silently.'],
        'planned_at': _now(),
        'destructive': False,
        'next_step': ('consolidation writes to a NEW archive; no source is '
                      'modified and nothing is switched automatically'),
    }
    if destination is not None:
        target = Path(destination).expanduser().resolve()
        for report in reports:
            source_root = Path(report['path']).expanduser().resolve()
            if target == source_root or target.is_relative_to(source_root) \
                    or source_root.is_relative_to(target):
                raise ConsolidationError(
                    f'destination {target} overlaps source {source_root}; '
                    'consolidation must write somewhere else')
    return plan


# --------------------------------------------------------------- migration
# Bookkeeping lives in the destination's own catalog database rather than in a
# plaintext JSON file. An encrypted destination would otherwise leak source
# paths and counts in the clear right next to the archive.
STATE_TABLE = 'consolidation_state'
STAGES = ('messages', 'catalog', 'objects', 'entities', 'research')


def _state_table(conn):
    conn.execute(
        f'CREATE TABLE IF NOT EXISTS {STATE_TABLE}('
        'id INTEGER PRIMARY KEY CHECK(id=1), plan_json TEXT NOT NULL, '
        'state_json TEXT NOT NULL, updated_at TEXT NOT NULL)')
    conn.commit()


def _state_table_exists(conn):
    try:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (STATE_TABLE,)).fetchone() is not None
    except Exception:
        # sqlcipher3 raises its own error classes; an unreadable catalogue is
        # reported by the caller as "not a partial consolidation".
        return False


def _read_state(conn):
    if not _state_table_exists(conn):
        return None, None
    row = conn.execute(
        f'SELECT plan_json, state_json FROM {STATE_TABLE} WHERE id=1').fetchone()
    if row is None:
        return None, None
    return json.loads(row[0]), json.loads(row[1])


def _write_state(conn, plan, state):
    _state_table(conn)
    state['updated_at'] = _now()
    conn.execute(f'INSERT OR REPLACE INTO {STATE_TABLE} VALUES(1,?,?,?)',
                 (json.dumps(plan, sort_keys=True), json.dumps(state, sort_keys=True),
                  state['updated_at']))
    conn.commit()


def _rows(conn, sql, params=(), batch=200):
    """Iterate a read-only query without holding every row in memory."""
    cursor = conn.execute(sql, params)
    try:
        while True:
            chunk = cursor.fetchmany(batch)
            if not chunk:
                return
            yield from chunk
    finally:
        cursor.close()


def _insert(conn, sql, rows):
    count = 0
    for row in rows:
        count += max(0, conn.execute(sql, tuple(row)).rowcount)
    return count


def _open_source(source, report, password):
    """Open a source read-only and return its connections plus keys."""
    root = Path(source).expanduser()
    keys = (None, None)
    if report['encrypted']:
        if password is None:
            raise ConsolidationError(f'{root}: password required')
        keys = source_keys(root, password)
    return {'root': root, 'keys': keys,
            'archive': _ro(root / 'archive.sqlite3', keys[0]),
            'catalog': _ro(root / 'catalog.sqlite3', keys[0]),
            'research': _ro(root / 'research.sqlite3', keys[0])}


def _close_source(conns):
    for name in ('archive', 'catalog', 'research'):
        conn = conns.get(name)
        if conn is not None:
            conn.close()


def _copy_messages(conns, archive):
    """Re-ingest every preserved message copy so indexes are rebuilt honestly."""
    store = RawStore(conns['root'], content_key=conns['keys'][1])
    copied = 0
    for (digest,) in _rows(conns['archive'], 'SELECT hash FROM messages ORDER BY hash'):
        try:
            raw = store.read(digest)
        except (RawStoreError, OSError) as exc:
            raise ConsolidationError(
                f'{conns["root"]}: cannot read the preserved copy of {digest}: '
                f'{type(exc).__name__}') from None
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ConsolidationError(
                f'{conns["root"]}: preserved copy of {digest} is corrupt')
        archive.ingest(raw)
        copied += 1
    with archive.db:
        _insert(archive.db,
                'INSERT OR IGNORE INTO origins(account,folder,validity,uid,hash) '
                'VALUES(?,?,?,?,?)',
                _rows(conns['archive'],
                      'SELECT account,folder,validity,uid,hash FROM origins'))
    return copied


def _copy_source_metadata(conns, archive):
    """Copy non-message provenance: settings, folder state and run history."""
    copied = {}
    with archive.db:
        copied['source_settings'] = _insert(
            archive.db, 'INSERT OR IGNORE INTO source_settings VALUES(?,?,?,?)',
            _rows(conns['archive'],
                  'SELECT source,source_key,disabled_at,note FROM source_settings'))
        copied['imap_folder_state'] = _insert(
            archive.db, 'INSERT OR IGNORE INTO imap_folder_state VALUES(?,?,?,?,?,?,?,?)',
            _rows(conns['archive'],
                  'SELECT account_id,folder_name,uidvalidity,last_seen_uid,'
                  'remote_message_count,local_message_count,last_synced_at,status '
                  'FROM imap_folder_state'))
        # Run history has no natural key, so each row is matched on the fields
        # that identify the run before it is copied; a resumed migration must
        # not duplicate the history it already carried over.
        copied['import_runs'] = _insert(
            archive.db,
            'INSERT INTO import_runs(source,source_key,started_at,finished_at,status,'
            'files_seen,records_seen,records_new,records_existing,records_failed,detail) '
            'SELECT ?,?,?,?,?,?,?,?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM import_runs '
            'WHERE source=? AND COALESCE(source_key,\'\')=COALESCE(?,\'\') '
            'AND started_at=?)',
            [(tuple(row) + (row[0], row[1], row[2])) for row in _rows(
                conns['archive'],
                'SELECT source,source_key,started_at,finished_at,status,files_seen,'
                'records_seen,records_new,records_existing,records_failed,detail '
                'FROM import_runs')])
        copied['record_embeddings'] = _insert(
            archive.db,
            'INSERT OR IGNORE INTO record_embeddings(record_id,source_type,model,'
            'dimensions,vector,updated_at) VALUES(?,?,?,?,?,?)',
            _rows(conns['archive'],
                  'SELECT record_id,source_type,model,dimensions,vector,updated_at '
                  'FROM record_embeddings'))
        copied['sync_checkpoints'] = _insert(
            archive.db,
            'INSERT INTO sync_checkpoints(account_id,folder_name,started_at,finished_at,'
            'status,last_seen_uid,messages_seen,messages_new,messages_failed,detail) '
            'SELECT ?,?,?,?,?,?,?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM '
            'sync_checkpoints WHERE account_id=? AND folder_name=? AND started_at=?)',
            [(tuple(row) + (row[0], row[1], row[2])) for row in _rows(
                conns['archive'],
                'SELECT account_id,folder_name,started_at,finished_at,status,'
                'last_seen_uid,messages_seen,messages_new,messages_failed,detail '
                'FROM sync_checkpoints')])
    return copied


def _copy_catalog(conns, catalog):
    copied = {'source_files': 0, 'records': 0}
    if conns['catalog'] is None:
        return copied
    with catalog.db:
        copied['source_files'] = _insert(
            catalog.db, 'INSERT OR IGNORE INTO source_files VALUES(?,?,?,?,?,?)',
            _rows(conns['catalog'],
                  'SELECT file_hash,source_type,source_key,path,size,imported_at '
                  'FROM source_files'))
        copy = ('INSERT OR IGNORE INTO records(record_id,source_type,source_key,'
                'record_kind,actor,occurred_at,occurred_precision,body,original_json,'
                'file_hash,created_at,updated_at,revision_kind,revision_key,'
                'revision_index,attachments_json,attachments_text) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)')
        for row in _rows(conns['catalog'],
                         'SELECT record_id,source_type,source_key,record_kind,actor,'
                         'occurred_at,occurred_precision,body,original_json,file_hash,'
                         'created_at,updated_at,revision_kind,revision_key,'
                         'revision_index,attachments_json,attachments_text '
                         'FROM records ORDER BY record_id'):
            copied['records'] += max(0, catalog.db.execute(copy, tuple(row)).rowcount)
    return copied


def _copy_objects(conns, store, progress=None):
    """Re-preserve every managed object, streaming through a bounded temp file.

    Objects are re-sealed under the destination's own content key, so no
    ciphertext (and no relationship between two private archives) crosses over.
    """
    from .objects import KINDS, ObjectStore

    copied = {'objects': 0, 'deduplicated': 0, 'associations': 0, 'bytes': 0, 'map': {}}
    if conns['catalog'] is None:
        return copied
    source_store = ObjectStore(conns['root'], content_key=conns['keys'][1])
    staging = Path(tempfile.mkdtemp(prefix='hb-consolidate-'))
    try:
        for object_id, size in _rows(
                conns['catalog'],
                'SELECT object_id, size FROM objects ORDER BY content_hash'):
            associations = list(_rows(
                conns['catalog'],
                'SELECT original_name,original_path,mime,kind,origin,source_type,'
                'record_id,metadata_json FROM object_sources WHERE object_id=? '
                'ORDER BY id', (object_id,)))
            if not associations:
                associations = [(object_id, '', '', 'other', '', None, None, '{}')]
            temporary = staging / f'{object_id}.bin'
            try:
                with source_store.open(object_id) as source, open(temporary, 'wb') as out:
                    for chunk in iter(lambda: source.read(1024 * 1024), b''):
                        out.write(chunk)
                first, *rest = associations
                result = store.put_path(
                    temporary, name=_safe_name(first[0]), mime=first[2] or '',
                    kind=first[3] if first[3] in KINDS else 'other',
                    origin=first[4] or '', record_id=first[6],
                    source_type=first[5], metadata=_metadata(first[7]))
                if result['deduplicated']:
                    copied['deduplicated'] += 1
                else:
                    copied['objects'] += 1
                    copied['bytes'] += int(result['stored_size'])
                copied['map'][object_id] = result['object_id']
                for name, path, mime, kind, origin, source_type, record_id, meta in rest:
                    store.associate(
                        result['object_id'], name=_safe_name(name), original_path=path,
                        mime=mime or '', kind=kind if kind in KINDS else 'other',
                        origin=origin or '', record_id=record_id,
                        source_type=source_type, metadata=_metadata(meta))
                    copied['associations'] += 1
            finally:
                temporary.unlink(missing_ok=True)
            if progress is not None:
                progress(copied['objects'], size)
    finally:
        source_store.close()
        shutil.rmtree(staging, ignore_errors=True)
    return copied


def _metadata(value):
    try:
        parsed = json.loads(value or '{}')
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _safe_name(value):
    name = Path(str(value or '')).name
    return name if name not in ('', '.', '..') else 'unnamed'


def _copy_entities(conns, archive, state):
    """Merge the entity registry, keeping source ids in an explicit map."""
    copied = {'entities': 0, 'aliases': 0, 'mentions': 0, 'merged': 0}
    mapping = state['maps'].setdefault('entities', {}).setdefault(
        str(conns['root']), {})
    with archive.db:
        for entity_id, name, kind, notes, created_at in _rows(
                conns['archive'],
                'SELECT entity_id,canonical_name,entity_type,notes,created_at '
                'FROM entities ORDER BY entity_id'):
            before = archive.db.total_changes
            archive.db.execute(
                'INSERT OR IGNORE INTO entities(canonical_name,entity_type,notes,'
                'created_at) VALUES(?,?,?,?)', (name, kind, notes, created_at))
            if archive.db.total_changes == before:
                copied['merged'] += 1
            else:
                copied['entities'] += 1
            row = archive.db.execute(
                'SELECT entity_id FROM entities WHERE canonical_name=? AND entity_type=?',
                (name, kind)).fetchone()
            mapping[str(entity_id)] = row[0]
        for alias in _rows(conns['archive'],
                           'SELECT entity_id,alias_value,alias_type,confidence '
                           'FROM entity_aliases ORDER BY alias_id'):
            target = mapping.get(str(alias[0]))
            if target is None:
                continue
            copied['aliases'] += _insert(
                archive.db,
                'INSERT OR IGNORE INTO entity_aliases(entity_id,alias_value,'
                'alias_type,confidence) VALUES(?,?,?,?)',
                [((target,) + tuple(alias[1:]))])
        for mention in _rows(conns['archive'],
                            'SELECT entity_id,source_type,record_id,role,timestamp '
                            'FROM entity_mentions ORDER BY id'):
            target = mapping.get(str(mention[0]))
            if target is None:
                continue
            copied['mentions'] += _insert(
                archive.db,
                'INSERT OR IGNORE INTO entity_mentions(entity_id,source_type,'
                'record_id,role,timestamp) VALUES(?,?,?,?,?)',
                [((target,) + tuple(mention[1:]))])
    return copied


def _lookup(conn, sql, params, insert_sql, insert_params):
    """Return the id of a natural-key row, inserting it when absent."""
    row = conn.execute(sql, params).fetchone()
    if row is not None:
        return row[0], False
    cursor = conn.execute(insert_sql, insert_params)
    return int(cursor.lastrowid), True


def _free_name(conn, table, workspace, name, label):
    """A name that is not already used, derived from the source it came from."""
    candidate = f'{name} [{label}]'
    suffix = 2
    while conn.execute(f'SELECT 1 FROM {table} WHERE workspace=? AND name=?',
                       (workspace, candidate)).fetchone() is not None:
        candidate = f'{name} [{label} {suffix}]'
        suffix += 1
    return candidate


def _owned_id(conn, table, workspace, name, *insert_args):
    """Id of a named row, inserting it unless another source already owns it.

    Returns ``(id, created, taken)``. ``taken`` means a row with that name came
    from a different archive; the caller renames instead of merging, because
    merging two people's research notes is not a decision a migration can make.
    """
    row = conn.execute(f'SELECT id FROM {table} WHERE workspace=? AND name=?',
                       (workspace, name)).fetchone()
    if row is not None:
        return row[0], False, True
    cursor = conn.execute(
        f'INSERT INTO {table}(workspace,name,{insert_args[0]}) '
        f'VALUES(?,?,{insert_args[1]})', (workspace, name, *insert_args[2]))
    return int(cursor.lastrowid), True, False


def _copy_research(conns, research, state):
    """Copy research material, remapping every integer id it references."""
    copied = {'journal_entries': 0, 'collections': 0, 'dossiers': 0, 'items': 0,
              'conversations': 0, 'renamed': [], 'other': 0}
    if conns['research'] is None:
        return copied
    source = conns['research']
    label = conns['root'].name
    journal_map = state['maps'].setdefault('journal', {}).setdefault(
        str(conns['root']), {})
    collection_map = state['maps'].setdefault('collections', {}).setdefault(
        str(conns['root']), {})
    dossier_map = state['maps'].setdefault('dossiers', {}).setdefault(
        str(conns['root']), {})
    db = research.db
    with db:
        _insert(db, 'INSERT OR IGNORE INTO workspaces VALUES(?,?)',
                _rows(source, 'SELECT name,description FROM workspaces'))
        _insert(db, 'INSERT OR IGNORE INTO searches VALUES(?,?,?,?,?)',
                _rows(source, 'SELECT workspace,name,query,tag,limit_n FROM searches'))
        _insert(db, 'INSERT OR IGNORE INTO tags VALUES(?,?,?)',
                _rows(source, 'SELECT hash,tag,source FROM tags'))
        _insert(db, 'INSERT OR IGNORE INTO rules VALUES(?,?,?,?,?,?)',
                _rows(source, 'SELECT name,field,operator,value,tag,enabled FROM rules'))
        _insert(db, 'INSERT OR IGNORE INTO fields VALUES(?,?,?)',
                _rows(source, 'SELECT name,type,choices FROM fields'))
        _insert(db, 'INSERT OR IGNORE INTO metadata VALUES(?,?,?)',
                _rows(source, 'SELECT hash,field,value FROM metadata'))
        _insert(db, 'INSERT OR IGNORE INTO reports VALUES(?,?,?,?,?)',
                _rows(source, 'SELECT name,workspace,search,columns,group_by FROM reports'))
        _insert(db,
                'INSERT OR IGNORE INTO summaries(message_hash,summary_type,model_name,'
                'prompt_version,summary_text,created_at,input_digest,thread_members) '
                'VALUES(?,?,?,?,?,?,?,?)',
                _rows(source, 'SELECT message_hash,summary_type,model_name,'
                              'prompt_version,summary_text,created_at,input_digest,'
                              'thread_members FROM summaries'))
        _insert(db,
                'INSERT OR IGNORE INTO advanced_queries(workspace,name,description,'
                'query_json,sources,created_at,updated_at) VALUES(?,?,?,?,?,?,?)',
                _rows(source, 'SELECT workspace,name,description,query_json,sources,'
                              'created_at,updated_at FROM advanced_queries'))

        for entry in _rows(source, 'SELECT id,title,body,event_date,created_at,'
                                   'updated_at,revision,deleted_at '
                                   'FROM journal_entries ORDER BY id'):
            entry_id, created = _lookup(
                db,
                'SELECT id FROM journal_entries WHERE title=? AND body=? '
                "AND COALESCE(event_date,'')=? AND created_at=?",
                (entry[1], entry[2], entry[3] or '', entry[4]),
                'INSERT INTO journal_entries(title,body,event_date,created_at,'
                'updated_at,revision,deleted_at) VALUES(?,?,?,?,?,?,?)',
                tuple(entry[1:]))
            journal_map[str(entry[0])] = entry_id
            copied['journal_entries'] += int(created)
        _insert(db,
                'INSERT OR IGNORE INTO journal_revisions(entry_id,revision,title,body,'
                'event_date,recorded_at) VALUES(?,?,?,?,?,?)',
                ((journal_map[str(entry)],) + tuple(row) for entry, *row in _rows(
                    source, 'SELECT entry_id,revision,title,body,event_date,recorded_at '
                            'FROM journal_revisions ORDER BY id')
                 if str(entry) in journal_map))

        for collection in _rows(source, 'SELECT id,workspace,name,description,'
                                        'created_at,updated_at FROM collections '
                                        'ORDER BY id'):
            target = collection_map.get(str(collection[0]))
            if target is None:
                name = collection[2]
                target, created, taken = _owned_id(
                    db, 'collections', collection[1], name, 'description,created_at,'
                    'updated_at', '?,?,?', collection[3:])
                if taken:
                    free = _free_name(db, 'collections', collection[1], name, label)
                    target, created, _ = _owned_id(
                        db, 'collections', collection[1], free, 'description,created_at,'
                        'updated_at', '?,?,?', collection[3:])
                    copied['renamed'].append(
                        {'table': 'collections', 'from': name, 'to': free,
                         'source': str(conns['root'])})
                collection_map[str(collection[0])] = target
                copied['collections'] += int(created)
        copied['items'] += _insert(
            db,
            'INSERT OR IGNORE INTO collection_items(collection_id,item_type,item_id,'
            'note,added_at) VALUES(?,?,?,?,?)',
            ((collection_map[str(cid)], item_type, item_id, note, added)
             for cid, item_type, item_id, note, added in _rows(
                 source, 'SELECT collection_id,item_type,item_id,note,added_at '
                         'FROM collection_items ORDER BY collection_id,item_id')
             if str(cid) in collection_map))
        for draft in _rows(source, 'SELECT collection_id,title,notes,created_at,'
                                  'updated_at FROM report_drafts ORDER BY id'):
            if str(draft[0]) not in collection_map:
                continue
            _insert(db,
                    'INSERT INTO report_drafts(collection_id,title,notes,created_at,'
                    'updated_at) SELECT ?,?,?,?,? WHERE NOT EXISTS ('
                    'SELECT 1 FROM report_drafts WHERE collection_id=? AND title=? '
                    'AND created_at=?)',
                    [((collection_map[str(draft[0])],) + tuple(draft[1:])
                      + (collection_map[str(draft[0])], draft[1], draft[3]))])

        for row in _rows(source, 'SELECT id,workspace,name,summary,created_at,'
                                 'updated_at FROM dossiers ORDER BY id'):
            target = dossier_map.get(str(row[0]))
            if target is None:
                target, created, taken = _owned_id(
                    db, 'dossiers', row[1], row[2], 'summary,created_at,updated_at',
                    '?,?,?', row[3:])
                if taken:
                    free = _free_name(db, 'dossiers', row[1], row[2], label)
                    target, created, _ = _owned_id(
                        db, 'dossiers', row[1], free, 'summary,created_at,updated_at',
                        '?,?,?', row[3:])
                    copied['renamed'].append(
                        {'table': 'dossiers', 'from': row[2], 'to': free,
                         'source': str(conns['root'])})
                dossier_map[str(row[0])] = target
                copied['dossiers'] += int(created)
        for item in _rows(source, 'SELECT dossier_id,position,source_type,record_id,'
                                  'pinned_quote,investigator_note,tags,added_at '
                                  'FROM dossier_items ORDER BY id'):
            target = dossier_map.get(str(item[0]))
            if target is None:
                continue
            record_id = item[3]
            if item[2] == 'journal':
                record_id = str(journal_map.get(str(record_id), record_id))
            copied['items'] += _insert(
                db,
                'INSERT OR IGNORE INTO dossier_items(dossier_id,position,source_type,'
                'record_id,pinned_quote,investigator_note,tags,added_at) '
                'VALUES(?,?,?,?,?,?,?,?)',
                [(target, item[1], item[2], record_id, item[4], item[5], item[6],
                  item[7])])

        for conversation in _rows(source, 'SELECT id,workspace,title,created_at,'
                                          'updated_at FROM research_conversations '
                                          'ORDER BY id'):
            target, created = _lookup(
                db,
                'SELECT id FROM research_conversations WHERE workspace=? AND title=? '
                'AND created_at=?', (conversation[1], conversation[2], conversation[3]),
                'INSERT INTO research_conversations(workspace,title,created_at,'
                'updated_at) VALUES(?,?,?,?)',
                (conversation[1], conversation[2], conversation[3], conversation[4]))
            copied['conversations'] += int(created)
            _insert(db,
                    'INSERT INTO research_turns(conversation_id,role,content,'
                    'request_json,answer_json,model_name,created_at) '
                    'SELECT ?,?,?,?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM '
                    'research_turns WHERE conversation_id=? AND role=? '
                    'AND created_at=? AND content=?)',
                    [((target,) + tuple(turn) + (target, turn[0], turn[5], turn[1]))
                     for turn in _rows(
                         source, 'SELECT role,content,request_json,answer_json,'
                                 'model_name,created_at FROM research_turns '
                                 'WHERE conversation_id=? ORDER BY id',
                         (conversation[0],))])
    return copied


# -------------------------------------------------------------- orchestration
def _prepare_destination(destination, *, encrypt, password):
    """Create the destination archive, or reopen a previous partial attempt.

    An existing archive is only ever *resumed*; the caller confirms that it
    really is an interrupted consolidation by finding the state table inside
    it. Nothing is written to a directory that already holds other data.
    """
    root = Path(destination).expanduser().resolve()
    if root.exists() and (root / 'archive.sqlite3').is_file():
        return root, True
    if root.exists() and any(root.iterdir()):
        raise ConsolidationError(f'{root} is not empty')
    if encrypt:
        if password is None:
            raise ConsolidationError('an encrypted destination needs a password')
        from . import encryption
        encryption.create(root, password)
    else:
        from .dispatch import Archive
        archive = Archive(root)
        archive.db.close()
    return root, False


def _open_destination(root, *, encrypted, password):
    from .catalog import Catalog
    from .dispatch import Archive
    from .objects import ObjectStore
    from .research import Research
    if encrypted:
        if password is None:
            raise ConsolidationError(
                'the destination archive is encrypted and needs its password')
        from . import encryption
        encryption.unlock(root, password)
    archive = Archive(root)
    catalog = Catalog(root)
    research = Research(archive)
    store = ObjectStore(root)
    return archive, catalog, research, store


def _close_destination(archive, catalog, research, store):
    for handle in (store, research, catalog, archive):
        try:
            if handle is not None:
                handle.close()
        except Exception:
            pass


def validate(destination, plan=None, *, deep=True):
    """Check all required destination databases and approved content IDs."""
    root = Path(destination).expanduser().resolve()
    report = {'destination': str(root), 'ok': False, 'problems': [],
              'databases': {}, 'objects': {}, 'coverage': {}}
    connections = {}
    try:
        for name in DATABASES:
            path = root / name
            if not path.is_file() or path.is_symlink():
                report['problems'].append(f'{name}: required database missing or unsafe')
                continue
            try:
                conn = _ro(path, db_module.session_key(root))
                connections[name] = conn
                integrity = [row[0] for row in conn.execute('PRAGMA integrity_check')]
                foreign = list(conn.execute('PRAGMA foreign_key_check'))
                report['databases'][name] = {
                    'integrity': 'ok' if integrity == ['ok'] else '; '.join(integrity),
                    'foreign_key_errors': len(foreign)}
                if integrity != ['ok']:
                    report['problems'].append(f'{name}: integrity check failed')
                if foreign:
                    report['problems'].append(f'{name}: {len(foreign)} foreign key errors')
            except Exception as exc:
                report['problems'].append(f'{name}: database check failed ({type(exc).__name__})')
        archive = connections.get('archive.sqlite3')
        catalog = connections.get('catalog.sqlite3')
        if archive is not None:
            try:
                ids = {row[0] for row in archive.execute('SELECT hash FROM messages')}
                indexed = archive.execute('SELECT count(*) FROM search').fetchone()[0]
                report['coverage']['messages'] = len(ids)
                report['coverage']['message_index'] = indexed
                if len(ids) != indexed:
                    report['problems'].append(f'{len(ids)} messages but {indexed} search rows')
                if plan is not None and (len(ids) != plan['messages']['unique']
                        or _identity_digest(ids) != plan['messages'].get('identity')):
                    report['problems'].append('message identities differ from approved plan')
                if deep:
                    raw_dir = root / 'raw'
                    if raw_dir.is_symlink():
                        raise RawStoreError('unsafe raw directory')
                    raw = RawStore(root) if raw_dir.is_dir() else None
                    stored = set(raw.digests()) if raw else set()
                    if ids != stored:
                        report['problems'].append(
                            f'raw message identity mismatch: {len(ids - stored)} missing, '
                            f'{len(stored - ids)} unexpected')
                    corrupt = sum(not raw.verify(digest) for digest in ids & stored)
                    if corrupt:
                        report['problems'].append(f'{corrupt} preserved message copies failed verification')
            except Exception as exc:
                report['problems'].append(f'message validation failed ({type(exc).__name__})')
        if catalog is not None:
            try:
                records = catalog.execute('SELECT count(*) FROM records').fetchone()[0]
                indexed = catalog.execute('SELECT count(*) FROM record_search').fetchone()[0]
                ids = {row[0] for row in catalog.execute('SELECT content_hash FROM objects')}
                report['coverage']['records'] = records
                report['coverage']['record_index'] = indexed
                report['coverage']['objects'] = len(ids)
                if records != indexed:
                    report['problems'].append(f'{records} records but {indexed} index rows')
                if plan is not None and (len(ids) != plan['objects']['unique']
                        or _identity_digest(ids) != plan['objects'].get('identity')):
                    report['problems'].append('object identities differ from approved plan')
            except Exception as exc:
                report['problems'].append(f'catalog validation failed ({type(exc).__name__})')
    finally:
        for conn in connections.values():
            if conn is not None:
                conn.close()
    report['ok'] = not report['problems']
    return report


def _verify_objects(root):
    from .objects import ObjectStore
    store = ObjectStore(root)
    try:
        report = store.audit(deep=True)
        report['ok'] = not (report['missing'] or report['corrupt'] or report['orphaned']
                            or report['staging'])
        return report
    finally:
        store.close()


def execute(sources, destination, *, approve=None, passwords=None, encrypt=False,
            password=None, progress=None, free_bytes=None, cancel_event=None):
    """Build a NEW consolidated archive from several sources.

    The workflow is inspect -> preview -> approve -> migrate -> validate. Every
    source is opened read-only, every stage is resumable, and the destination is
    never the active archive until the operator says so.
    """
    sources = [Path(source).expanduser() for source in sources]
    passwords = passwords or {}
    plan = preview(sources, destination, passwords, free_bytes)
    if plan['problems']:
        detail = '; '.join(f'{item["path"]}: {item["problem"]}'
                           for item in plan['problems'][:5])
        raise ConsolidationError(f'sources are not ready: {detail}')
    readable = [report for report in inspect(sources, passwords)['sources']
                if report['readable']]
    if len(readable) != len(sources):
        raise ConsolidationError('every source must be readable before migrating')
    if plan['sufficient'] is False:
        raise ConsolidationError(
            f'the destination needs about {plan["estimated_bytes"]} bytes but only '
            f'{plan["free_bytes"]} are free')
    if approve is None:
        raise ConsolidationError(
            'consolidation requires explicit approval of the migration preview')
    if approve(plan) is not True:
        raise ConsolidationError('consolidation was not approved; nothing was written')

    if any(_source_revision(source) != approved['revision']
           for source, approved in zip(sources, plan['sources'])):
        raise ConsolidationError('source revision changed after approval; nothing was written')

    root, resuming = _prepare_destination(destination, encrypt=encrypt, password=password)
    encrypted = (root / '.hb-encryption.json').is_file()
    if encrypted and not encrypt and password is None:
        raise ConsolidationError('this destination is encrypted; a password is required')

    archive = catalog = research = store = None
    try:
        # No lock is held across the whole migration: ingest and reindex take
        # the archive write lock themselves, and it is not reentrant.
        with nullcontext():
            archive, catalog, research, store = _open_destination(
                root, encrypted=encrypted, password=password)
            previous, state = _read_state(catalog.db)
            if resuming and state is None:
                raise ConsolidationError(
                    f'{root} already holds an archive that is not an interrupted '
                    'consolidation; choosing it as the destination would mix two '
                    'histories')
            if state is None:
                state = {'created_at': _now(), 'completed': [],
                         'maps': {}, 'counts': {}, 'encrypted': encrypted}
            if previous is not None:
                if state.get('status') == 'complete':
                    raise ConsolidationError('completed consolidation destination cannot be resumed')
                for field in ('sources', 'messages', 'objects'):
                    if previous.get(field) != plan.get(field):
                        raise ConsolidationError(
                            'approved source content or plan changed; choose a new destination')
                plan = previous
            state['plan'] = {'sources': plan['sources'], 'messages': plan['messages'],
                             'objects': plan['objects']}
            _write_state(catalog.db, plan, state)
            completed = set(state['completed'])

            def mark(stage, key, counts):
                state['counts'][f'{stage}:{key}'] = counts
                state['completed'].append(f'{stage}:{key}')
                completed.add(f'{stage}:{key}')
                _write_state(catalog.db, plan, state)

            def cancelled():
                if cancel_event is None or not cancel_event.is_set():
                    return None
                state['status'] = 'cancelled'
                _write_state(catalog.db, plan, state)
                return {'status': 'cancelled', 'destination': str(root),
                        'completed': sorted(completed), 'plan': plan}

            for source, source_report, approved_source in zip(sources, readable, plan['sources']):
                if (stopped := cancelled()) is not None:
                    return stopped
                if _source_revision(source) != approved_source['revision']:
                    raise ConsolidationError('source revision changed after approval; choose a new destination')
                conns = _open_source(source, source_report,
                                     passwords.get(str(source.expanduser())))
                try:
                    key = str(conns['root'])
                    if f'messages:{key}' not in completed:
                        counts = _copy_messages(conns, archive)
                        counts = {**_copy_source_metadata(conns, archive),
                                  'messages': counts}
                        mark('messages', key, counts)
                        if progress is not None:
                            progress('messages', key, counts)
                    if (stopped := cancelled()) is not None:
                        return stopped
                    if f'catalog:{key}' not in completed:
                        counts = _copy_catalog(conns, catalog)
                        mark('catalog', key, counts)
                        if progress is not None:
                            progress('catalog', key, counts)
                    if (stopped := cancelled()) is not None:
                        return stopped
                    if f'objects:{key}' not in completed:
                        counts = _copy_objects(conns, store)
                        if counts.pop('map', None):
                            counts['mapped'] = True
                        mark('objects', key, counts)
                        if progress is not None:
                            progress('objects', key, counts)
                    if (stopped := cancelled()) is not None:
                        return stopped
                    if f'entities:{key}' not in completed:
                        mark('entities', key, _copy_entities(conns, archive, state))
                    if (stopped := cancelled()) is not None:
                        return stopped
                    if f'research:{key}' not in completed:
                        mark('research', key, _copy_research(conns, research, state))
                finally:
                    _close_source(conns)
                if _source_revision(source) != approved_source['revision']:
                    raise ConsolidationError('source revision changed during migration; choose a new destination')
                if (stopped := cancelled()) is not None:
                    return stopped

            if any(_source_revision(source) != approved['revision']
                   for source, approved in zip(sources, plan['sources'])):
                raise ConsolidationError('source revision changed before final validation; choose a new destination')
            if 'index:destination' not in completed:
                archive.reindex()
                catalog.reindex()
                mark('index', 'destination',
                     {'messages': archive.db.execute(
                         'SELECT count(*) FROM search').fetchone()[0],
                      'records': catalog.db.execute(
                          'SELECT count(*) FROM record_search').fetchone()[0]})
    finally:
        _close_destination(archive, catalog, research, store)

    result = validate(root, plan)
    objects = _verify_objects(root)
    result['objects'] = {'objects': objects['objects'],
                         'missing': len(objects['missing']),
                         'corrupt': len(objects['corrupt']),
                         'orphaned': len(objects['orphaned']),
                         'staging': len(objects['staging']),
                         'associations': objects['associations']}
    if not objects['ok']:
        result['problems'].append('managed objects failed verification')
    result['ok'] = result['ok'] and objects['ok']

    from .catalog import Catalog
    catalog = Catalog(root)
    try:
        _, state = _read_state(catalog.db)
        if state is not None:
            state['status'] = 'complete' if result['ok'] else 'needs_attention'
            state['report'] = result
            _write_state(catalog.db, plan, state)
    finally:
        catalog.close()
    result.update({
        'status': 'complete' if result['ok'] else 'needs_attention',
        'encrypted': encrypted,
        'resumed': resuming,
        'sources': [report['path'] for report in readable],
        'next_step': ('the destination is NOT the active archive; open it '
                      'explicitly once you have reviewed this report'),
        'finished_at': _now(),
    })
    return result
