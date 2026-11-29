# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe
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

import sqlite3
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


def source_password_key(root, password):
    """Derive the database key for an encrypted source, or raise."""
    from .encryption import EncryptionError, _derive_key, read_descriptor
    descriptor = read_descriptor(root)
    try:
        return _derive_key(password, descriptor)
    except EncryptionError:
        raise ConsolidationError(
            f'{root}: incorrect password or unreadable encrypted archive') from None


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
    if report['encrypted']:
        if password is None:
            report['locked'] = True
            report['problems'].append(
                'encrypted archive needs its password before it can be inspected')
            return report
        key = source_password_key(root, password)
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
        try:
            store = RawStore(root, content_key=key)
            for digest in store.digests():
                report['raw_files'] += 1
                try:
                    report['raw_bytes'] += store.path(digest).stat().st_size
                except OSError:
                    pass
                if not store.verify(digest):
                    report['problems'].append(f'message copy failed verification: {digest}')
        except (RawStoreError, OSError) as exc:
            report['problems'].append(f'raw store unreadable: {type(exc).__name__}')
        if report['messages'] and not report['raw_files']:
            report['problems'].append('messages stored but no message copies found')
        report['readable'] = True
    finally:
        for conn in connections.values():
            if conn is not None:
                conn.close()
    report['missing_raw'] = max(0, report['messages'] - report['raw_files'])
    return report


def _message_hashes(report, path, password=None):
    root = Path(path).expanduser()
    key = None
    if report['encrypted'] and password is not None:
        key = source_password_key(root, password)
    conn = _ro(root / 'archive.sqlite3', key)
    try:
        return {row[0] for row in conn.execute('SELECT hash FROM messages')}
    except sqlite3.Error:
        return set()
    finally:
        conn.close()


def _object_hashes(path, report, password=None):
    root = Path(path).expanduser()
    key = None
    if report['encrypted'] and password is not None:
        key = source_password_key(root, password)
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


def _names(path, report, sql, password=None):
    root = Path(path).expanduser()
    key = None
    if report['encrypted'] and password is not None:
        key = source_password_key(root, password)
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


def preview(sources, destination=None, passwords=None, free_bytes=None):
    """Plan a consolidation. Creates nothing and modifies nothing."""
    passwords = passwords or {}
    listing = inspect(list(sources), passwords)
    reports = listing['sources']
    if not any(report['readable'] for report in reports):
        raise ConsolidationError(
            'no readable source archive; supply a password for encrypted sources')

    seen_messages = {}
    message_duplicates = 0
    unique_messages = 0
    object_sizes = {}
    object_duplicates = 0
    for source, report in zip(sources, reports):
        if not report['readable']:
            continue
        password = passwords.get(str(Path(source).expanduser()))
        for digest in _message_hashes(report, source, password):
            if digest in seen_messages:
                message_duplicates += 1
            else:
                seen_messages[digest] = report['path']
                unique_messages += 1
        for content_hash, stored_size in _object_hashes(source, report, password).items():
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
            for name in _names(source, report, query, password):
                if name in seen and seen[name] != report['path']:
                    clashes.append({'name': name, 'sources': [seen[name], report['path']]})
                else:
                    seen[name] = report['path']
        if clashes:
            collisions[kind] = clashes

    unique_object_bytes = sum(object_sizes.values())
    unique_raw_bytes = sum(report['raw_bytes'] for report in reports
                           if report['readable'])
    required = unique_object_bytes + unique_raw_bytes
    plan = {
        'destination': str(Path(destination).expanduser()) if destination else None,
        'sources': [{'path': report['path'], 'readable': report['readable'],
                     'locked': report['locked'], 'encrypted': report['encrypted'],
                     'messages': report['messages'], 'objects': report['objects']}
                    for report in reports],
        'messages': {'copied': listing['totals']['messages'],
                     'unique': unique_messages,
                     'duplicates': message_duplicates},
        'objects': {'copied': listing['totals']['objects'],
                    'unique': len(object_sizes),
                    'duplicates': object_duplicates,
                    'unique_bytes': unique_object_bytes},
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
