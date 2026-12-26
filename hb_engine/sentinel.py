# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Explicit, encrypted, local HB Sentinel interchange (report or v1 package)."""
from __future__ import annotations

import hashlib
import json
import os
import stat
from datetime import datetime, timezone
from pathlib import Path

MAX_BYTES = 16 * 1024 * 1024
MAX_RECORDS = 5000
MAX_RECORD_BYTES = 128 * 1024
KINDS = frozenset(('source', 'source_occurrence', 'article', 'story', 'claim',
                   'signal', 'assessment', 'alert', 'dossier', 'action'))


class SentinelError(ValueError):
    """An input was refused without indexing unverifiable data."""


def _hash(raw):
    return hashlib.sha256(raw).hexdigest()


def _canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(',', ':'), allow_nan=False).encode('utf-8')


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise SentinelError('Duplicate JSON key')
        result[key] = value
    return result


def _read(path):
    path = Path(path).expanduser()
    if path.is_symlink() or not path.is_file():
        raise SentinelError('Select a regular Sentinel export file')
    with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0)), 'rb') as f:
        before = os.fstat(f.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_BYTES:
            raise SentinelError('Sentinel export exceeds the size limit or is not regular')
        raw = f.read(MAX_BYTES + 1)
        after = os.fstat(f.fileno())
    if len(raw) != before.st_size or len(raw) > MAX_BYTES or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise SentinelError('Sentinel export changed while reading')
    return raw


def _record(kind, identity, record):
    canonical = _canonical(record)
    if len(canonical) > MAX_RECORD_BYTES:
        raise SentinelError('Sentinel record exceeds the size limit')
    digest = _hash(canonical)
    revision = 'hb-sentinel-v1|' + identity
    return dict(id=_hash((revision + '|' + digest).encode('utf-8')), key=revision,
                kind=kind, hash=digest, body='HB Sentinel ' + kind + '\n' +
                canonical.decode('utf-8'), identity=identity)


def _decode(path, raw):
    try:
        text = raw.decode('utf-8')
        if path.suffix.lower() == '.md':
            if not text.lstrip().startswith('# HB Sentinel') and not text.lstrip().startswith('# HB Briefing'):
                raise SentinelError('Markdown must be an HB Sentinel intelligence report')
            if 'Intelligence Report' not in text.splitlines()[0]:
                raise SentinelError('Markdown must be an HB Sentinel intelligence report')
            return {}, [_record('report', 'daily-report', {'report': text})]
        if path.suffix.lower() != '.json':
            raise SentinelError('Choose Sentinel Markdown or JSON')
        package = json.loads(text, object_pairs_hook=_unique,
                             parse_constant=lambda _: (_ for _ in ()).throw(SentinelError('Non-finite JSON number')))
        if not isinstance(package, dict) or type(package.get('schema_version')) is not int or package['schema_version'] != 1:
            raise SentinelError('Unsupported Sentinel schema version')
        origin = package.get('origin')
        if not isinstance(origin, dict) or origin.get('application') != 'HB Sentinel' or not isinstance(origin.get('version'), str) or len(origin['version']) > 64:
            raise SentinelError('Unexpected Sentinel package origin')
        records = package.get('records')
        if not isinstance(records, list) or len(records) > MAX_RECORDS or type(package.get('record_count')) is not int or package['record_count'] != len(records):
            raise SentinelError('Invalid Sentinel record count')
        seen = set()
        output = []
        for entry in records:
            if not isinstance(entry, dict) or type(entry.get('contract')) is not int or entry['contract'] != 1:
                raise SentinelError('Unsupported Sentinel record contract')
            kind, identity, record = entry.get('kind'), entry.get('id'), entry.get('record')
            if kind not in KINDS or not isinstance(identity, str) or not 1 <= len(identity) <= 512 or any(ord(c) < 32 for c in identity) or not isinstance(record, dict):
                raise SentinelError('Invalid Sentinel record')
            if identity in seen:
                raise SentinelError('Duplicate Sentinel record identity')
            seen.add(identity)
            item = _record(kind, identity, record)
            if entry.get('sha256') != item['hash']:
                raise SentinelError('Sentinel record hash mismatch')
            output.append(item)
        dossier = package.get('dossier')
        if not isinstance(dossier, dict) or not isinstance(dossier.get('id'), (str, int)):
            raise SentinelError('Invalid Sentinel dossier')
        if not isinstance(package.get('notes'), list) or not isinstance(package.get('report'), str):
            raise SentinelError('Invalid Sentinel dossier notes or report')
        identity = 'package-dossier:' + str(dossier['id'])
        if identity in seen:
            raise SentinelError('Conflicting dossier identity')
        output.append(_record('dossier-report', identity, {
            'dossier': dossier, 'notes': package['notes'], 'report': package['report']}))
        generated = package.get('generated_at')
        if not isinstance(generated, str) or len(generated) > 64:
            raise SentinelError('Invalid Sentinel generation date')
        datetime.fromisoformat(generated.replace('Z', '+00:00'))
        return {'origin': {'application': 'HB Sentinel', 'version': origin['version']}, 'generated_at': generated}, output
    except (UnicodeError, TypeError, ValueError, RecursionError) as exc:
        if isinstance(exc, SentinelError):
            raise
        raise SentinelError('Invalid or unsupported Sentinel export') from None


def inspect(path):
    path = Path(path).expanduser()
    raw = _read(path)
    metadata, rows = _decode(path, raw)
    return {'sha256': _hash(raw), 'bytes': len(raw), 'records': len(rows),
            'format': 'package' if metadata else 'report'}


def ingest(path, root, *, cancel_event=None):
    """Verify everything first, preserve exact bytes, then index atomically.

    The catalog uses the existing document search class for compatibility;
    stable Sentinel identities and content hashes distinguish revisions.
    A preserved raw export can be replayed if interrupted before catalog commit.
    """
    from .catalog import Catalog
    from .encryption import is_encrypted_archive, objects_codec
    from .objects import ObjectStore
    from .sync_lock import sync_lock
    from . import db
    path, root = Path(path).expanduser(), Path(root).expanduser()
    if not is_encrypted_archive(root) or not db.session_unlocked(root):
        raise SentinelError('Sentinel intake requires an unlocked encrypted archive')
    if path.resolve().is_relative_to(root.resolve()):
        raise SentinelError('Sentinel export must be outside the archive')
    raw = _read(path)
    metadata, rows = _decode(path, raw)
    digest = _hash(raw)
    now = datetime.now(timezone.utc).isoformat()
    def cancelled():
        return cancel_event is not None and cancel_event.is_set()
    if cancelled():
        return {'status': 'cancelled', 'indexed': 0}
    with sync_lock(root):
        store = ObjectStore(root, codec=objects_codec(root))
        try:
            saved = store.put_path(path, name=path.name, kind='export', origin='sentinel',
                                   expected_hash=digest, max_bytes=MAX_BYTES, dedupe_source=True,
                                   cancel_event=cancel_event)
            if not store.verify(saved['object_id'])['ok']:
                raise SentinelError('Preserved Sentinel export did not verify')
            catalog = Catalog(root)
            try:
                count = 0
                with catalog.db:
                    catalog.add_file(digest, 'document', 'HB Sentinel export', str(path), len(raw), now)
                    for row in rows:
                        if cancelled():
                            raise SentinelError('Sentinel indexing cancelled; retry is safe')
                        # ObjectStore and Catalog share catalog.sqlite3. Use the
                        # same write transaction, never a competing connection.
                        assoc_meta = json.dumps({'record_hash': row['hash']}, sort_keys=True)
                        prior = catalog.db.execute(
                            'SELECT 1 FROM object_sources WHERE object_id=? AND original_name=? '
                            'AND kind=? AND origin=? AND record_id=? AND metadata_json=?',
                            (saved['object_id'], path.name, 'export', 'sentinel', row['id'], assoc_meta)).fetchone()
                        if prior is None:
                            catalog.db.execute(
                                'INSERT INTO object_sources(object_id,original_name,original_path,mime,'
                                'kind,origin,source_type,record_id,metadata_json,preserved_at) '
                                'VALUES(?,?,?,?,?,?,?,?,?,?)',
                                (saved['object_id'],path.name,str(path),'','export','sentinel',
                                 'document',row['id'],assoc_meta,now))
                        index = catalog.db.execute('SELECT count(*) FROM records WHERE revision_key=?',
                                                   (row['key'],)).fetchone()[0] + 1
                        inserted = catalog.add_record(row['id'], 'document',
                            'HB Sentinel ' + row['kind'] + ' ' + row['identity'],
                            row['kind'], 'HB Sentinel', metadata.get('generated_at', now),
                            'second', row['body'], json.dumps({**metadata, 'sentinel_id': row['identity'],
                            'record_hash': row['hash'], 'object_id': saved['object_id']},
                            ensure_ascii=False), digest, now, revision_key=row['key'],
                            revision_index=index)
                        count += int(inserted)
                return {'status': 'ok', 'indexed': count, 'duplicates': len(rows)-count,
                        'preserved_objects': int(not saved['deduplicated']), 'verified': True}
            finally:
                catalog.close()
        finally:
            store.close()


def schedule_status(root):
    from .schedule import read_json
    root = Path(root)
    config = read_json(root / 'sentinel-schedule.json', {})
    state = read_json(root / 'sentinel-status.json', {})
    return {'configured': bool(config.get('path')), 'enabled': config.get('enabled') is True,
            'path': config.get('path'), 'state': state}


def configure(root, path, enabled):
    """Explicit selection; never discover or scan Sentinel private data."""
    from . import db
    from .encryption import is_encrypted_archive
    from .schedule import write_json
    from .sync_lock import file_lock
    root = Path(root)
    if type(enabled) is not bool:
        raise SentinelError('enabled must be a boolean')
    if not is_encrypted_archive(root) or not db.session_unlocked(root):
        raise SentinelError('Unlock an encrypted archive before configuring Sentinel')
    with file_lock(root / 'schedule.lock'):
        if not enabled:
            current = schedule_status(root)
            write_json(root / 'sentinel-schedule.json', {'enabled': False, 'path': current['path']})
        else:
            if not isinstance(path, (str, Path)) or not str(path).strip():
                raise SentinelError('Choose a Sentinel export path')
            p = Path(path).expanduser()
            if p.is_symlink() or p.resolve().is_relative_to(root.resolve()):
                raise SentinelError('Select a regular export outside the archive')
            inspect(p)
            write_json(root / 'sentinel-schedule.json', {'enabled': True, 'path': str(p.resolve())})
            write_json(root / 'sentinel-status.json', {})
        return schedule_status(root)


def is_due(root, now):
    try:
        report = schedule_status(root)
        if not report['enabled'] or not report['configured']:
            return False
        last = report['state'].get('last_attempt')
        return not last or (now - datetime.fromisoformat(last)).total_seconds() >= 300
    except (OSError, TypeError, ValueError, AttributeError):
        return False


def deferred(root, reason):
    from .schedule import write_json
    report = schedule_status(root)
    write_json(Path(root) / 'sentinel-status.json', {**report['state'], 'status': reason})


def scheduled_tick(root, now):
    """Called under the existing scheduler lock and scoped archive unlock."""
    from .schedule import write_json
    from .sync_lock import SyncBusy
    if not is_due(root, now):
        return
    report = schedule_status(root)
    previous = report['state']
    state = {**previous, 'last_attempt': now.isoformat(), 'status': 'running'}
    try:
        path = Path(report['path'])
        if now.timestamp() - path.stat().st_mtime < 90:
            deferred(root, 'deferred: export settling')
            return
        # Re-check on every ingest, including repeated inputs. No unverified
        # status can substitute for content integrity or duplicate detection.
        result = ingest(path, root)
        state.update(result, last_success=now.isoformat())
    except SyncBusy:
        deferred(root, 'deferred: archive busy')
        return
    except (OSError, ValueError, RuntimeError) as exc:
        state.update(status='error: ' + type(exc).__name__, indexed=0)
    write_json(Path(root) / 'sentinel-status.json', state)
