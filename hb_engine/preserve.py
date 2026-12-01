# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Preserve email and attachments in the managed object repository.

Preserve mode keeps the bytes Continuum is responsible for inside the archive:

* the complete RFC 5322 message exactly as received, and
* every attachment payload, decoded from its transfer encoding.

Both go through the same content-addressed store documents use, so an
attachment that appears in a dozen messages is stored once and referenced a
dozen times, and a preserved message can be retrieved even if `raw/` is lost.

Preservation is additive: `raw/<hash>.eml` and `attachment_index` behaviour is
unchanged, so archives remain compatible and read-only IMAP synchronization is
untouched. Failures never abort an ingest - they are recorded on the archive so
a caller can report them, because losing a message because its copy failed would
be worse than reporting the gap.
"""
from __future__ import annotations

from email import policy
from email.parser import BytesParser
from pathlib import Path

MAX_ATTACHMENTS = 200
MAX_ATTACHMENT_BYTES = 512 * 1024 * 1024


def enabled(root):
    """Whether this archive preserves email and attachments as objects."""
    from .preferences import load
    try:
        return load(root).get('storage_mode') == 'Preserve'
    except (OSError, ValueError):
        return False


def _parts(raw):
    """Yield ``(index, filename, mime, payload)`` for each attachment part."""
    message = BytesParser(policy=policy.default).parsebytes(raw)
    for index, part in enumerate(message.walk()):
        if part.is_multipart():
            continue
        disposition = (part.get_content_disposition() or '').lower()
        filename = part.get_filename()
        if disposition != 'attachment' and not filename:
            continue
        try:
            payload = part.get_payload(decode=True)
        except Exception:
            continue
        if not payload:
            continue
        if len(payload) > MAX_ATTACHMENT_BYTES:
            continue
        yield index, filename or f'part-{index}', part.get_content_type(), payload
        if index > MAX_ATTACHMENTS:
            return


def preserve_message(store, raw, digest, *, account=None, folder=None,
                     uid=None, origin='eml'):
    """Preserve one message and its attachments. Returns a small report."""
    metadata = {'account': account or '', 'folder': folder or '',
                'uid': '' if uid is None else str(uid)}
    message = store.put_bytes(
        raw, name=f'{digest}.eml', mime='message/rfc822', kind='email',
        origin=origin, source_type='email', record_id=digest,
        metadata={**metadata, 'complete_message': True})
    report = {'message': message['object_id'], 'message_deduplicated':
              message['deduplicated'], 'attachments': 0,
              'attachments_deduplicated': 0, 'errors': []}
    for index, filename, mime, payload in _parts(raw):
        try:
            stored = store.put_bytes(
                payload, name=filename, mime=mime, kind='attachment',
                origin=origin, source_type='email', record_id=digest,
                metadata={**metadata, 'part': index})
        except Exception as exc:
            report['errors'].append({'part': index, 'name': filename,
                                     'error': type(exc).__name__})
            continue
        report['attachments'] += 1
        if stored['deduplicated']:
            report['attachments_deduplicated'] += 1
    return report


def preserve_message_in_archive(root, raw, digest, *, account=None, folder=None,
                                uid=None, origin='eml'):
    """Open the archive store, preserve the message and close it again.

    Returns ``None`` when preservation is disabled for this archive. Raises
    nothing about storage problems: the caller decides how loudly to report
    ``ObjectLocked`` or a codec failure.
    """
    if not enabled(root):
        return None
    from .encryption import objects_codec
    from .objects import ObjectStore
    store = ObjectStore(Path(root), codec=objects_codec(root))
    try:
        return preserve_message(store, raw, digest, account=account, folder=folder,
                                uid=uid, origin=origin)
    finally:
        store.close()


def attachments_for(root, digest):
    """List preserved attachments associated with one message hash."""
    from .encryption import objects_codec
    from .objects import ObjectStore
    store = ObjectStore(Path(root), codec=objects_codec(root))
    try:
        rows = store.db.execute(
            "SELECT b.object_id, s.original_name, s.mime, b.size "
            'FROM object_sources s JOIN objects b ON b.object_id = s.object_id '
            "WHERE s.source_type='email' AND s.record_id=? AND s.kind='attachment' "
            'ORDER BY s.id', (digest,)).fetchall()
        return [{'object_id': row[0], 'filename': row[1], 'mime': row[2],
                 'size': row[3]} for row in rows]
    finally:
        store.close()


MEDIA_SUFFIXES = frozenset({
    '.jpg', '.jpeg', '.png', '.gif', '.webp', '.heic', '.heif', '.bmp', '.tif',
    '.tiff', '.mp4', '.mov', '.m4v', '.avi', '.mkv', '.webm', '.mp3', '.m4a',
    '.wav', '.ogg', '.opus', '.aac', '.flac'})
EXPORT_SUFFIXES = frozenset({'.json', '.html', '.htm', '.csv', '.txt', '.xml'})
ARCHIVE_SUFFIXES = frozenset({'.zip', '.tar', '.gz', '.tgz', '.7z', '.rar'})


def kind_for(path):
    """Classify a file for preservation when no importer claims it."""
    suffix = Path(path).suffix.lower()
    if suffix in MEDIA_SUFFIXES:
        return 'media'
    if suffix in EXPORT_SUFFIXES:
        return 'export'
    if suffix in ARCHIVE_SUFFIXES:
        return 'export'
    return 'other'


def export_files(paths):
    """Expand user-supplied paths to the files a preservation pass should copy.

    Directories are walked without following symbolic links and without hidden
    entries, matching the importers' own discovery rules.
    """
    found = []
    problems = []
    for raw in paths:
        path = Path(raw).expanduser()
        if path.is_symlink():
            problems.append(f'{path}: symbolic links are not preserved')
            continue
        if path.is_file():
            found.append(path)
            continue
        if not path.is_dir():
            problems.append(f'{path}: not found')
            continue
        for child in sorted(path.rglob('*')):
            if child.is_symlink():
                problems.append(f'{child}: symbolic links are not preserved')
                continue
            if not child.is_file():
                continue
            relative = child.relative_to(path)
            if any(part.startswith('.') for part in relative.parts):
                continue
            found.append(child)
    return list(dict.fromkeys(found)), problems


def preserve_tree(store, roots, *, origin='export', progress=None,
                  cancel_event=None, max_bytes=None):
    """Preserve every file under *roots* as an object, indexed or not.

    This is what makes preservation coverage measurable against index
    coverage: a photograph or an unsupported file is copied to the archive even
    though no record is created for it.
    """
    files, problems = export_files(roots)
    report = {'files': len(files), 'bytes': 0, 'preserved': 0, 'duplicates': 0,
              'failed': 0, 'skipped': 0, 'problems': problems, 'errors': [],
              'cancelled': False}
    for index, path in enumerate(files, 1):
        if cancel_event is not None and cancel_event.is_set():
            report['cancelled'] = True
            break
        try:
            size = path.stat().st_size
        except OSError as exc:
            report['failed'] += 1
            report['errors'].append({'path': str(path),
                                     'error': type(exc).__name__})
            continue
        report['bytes'] += size
        try:
            stored = store.put_path(path, kind=kind_for(path), origin=origin,
                                    metadata={'preserved_by': origin},
                                    cancel_event=cancel_event,
                                    max_bytes=max_bytes)
        except Exception as exc:
            report['failed'] += 1
            report['errors'].append({'path': str(path),
                                     'error': type(exc).__name__,
                                     'detail': str(exc)})
            continue
        if stored['deduplicated']:
            report['duplicates'] += 1
        else:
            report['preserved'] += 1
        if progress is not None:
            progress(index, len(files), str(path))
    return report


def preserve_export_in_archive(root, paths, *, origin='export', progress=None,
                               cancel_event=None):
    """Preserve an export tree into this archive, or return ``None`` if disabled."""
    if not enabled(root):
        return None
    from .encryption import objects_codec
    from .objects import ObjectStore
    store = ObjectStore(Path(root), codec=objects_codec(root))
    try:
        return preserve_tree(store, paths, origin=origin, progress=progress,
                             cancel_event=cancel_event)
    finally:
        store.close()


def coverage(root):
    """Preservation coverage versus index coverage for this archive."""
    from .encryption import objects_codec
    from .objects import ObjectStore
    store = ObjectStore(Path(root), codec=objects_codec(root))
    try:
        status = store.status()
        indexed = store.db.execute(
            "SELECT count(*) FROM object_sources WHERE record_id IS NOT NULL"
        ).fetchone()[0]
        preserved_only = store.db.execute(
            'SELECT count(*) FROM object_sources WHERE record_id IS NULL'
        ).fetchone()[0]
        return {'objects': status['objects'],
                'stored_bytes': status['stored_bytes'],
                'associations': status['associations'],
                'indexed_associations': indexed,
                'preserved_only_associations': preserved_only,
                'by_kind': status['by_kind']}
    finally:
        store.close()
