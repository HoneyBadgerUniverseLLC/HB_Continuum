# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe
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
