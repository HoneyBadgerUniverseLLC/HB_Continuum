# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Managed object repository: the archive's own copy of preserved material.

Phase 1 of the managed-storage foundation. An archive can treat source material
in one of two ways:

``Reference``
    Index files where they already live and record that path. Nothing is copied,
    so moving or deleting the source breaks the reference (the previous
    behaviour).

``Preserve``
    Copy the bytes into this repository first and record a durable
    archive-relative object id. Retrieval never depends on the original path
    again.

Objects are content addressed. The physical name is a random archive-local id,
and the catalogue (in ``catalog.sqlite3``) maps that id to the SHA-256 of the
plaintext plus every logical association that points at it:

==================  ==========================================================
``objects``         one row per physical blob: content hash, size, stored size,
                    codec, nonce material, salt, verification timestamp.
``object_sources``  one row per logical association: original name, original
                    path (as observed), MIME type, kind, origin, optional
                    catalog record, free-form source metadata.
==================  ==========================================================

Identical bytes are stored once *within an archive*; a second import of the same
content adds an association and no new blob. Nothing here supports deduplication
across archives, and encrypted objects are never deterministically encrypted.

Layout::

    objects/.staging/            in-progress writes; never referenced
    objects/ab/cd/<object-id>    published blobs, fsynced and renamed into place

Ingestion streams in fixed-size chunks, so memory use is bounded by
``chunk_size`` regardless of file size. Publication is a same-filesystem
``os.replace``, so a blob is either absent or complete.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import secrets
import shutil
import stat
from pathlib import Path

from . import objects_crypto
from .db import connect as db_connect
from .migrations import apply as apply_migrations

OBJECTS_DIR = 'objects'
STAGING_DIR = '.staging'
DEFAULT_CHUNK = 1024 * 1024
DEFAULT_MAX_BYTES = 8 * 1024 * 1024 * 1024
PLAIN_CODEC = 'copy-v1'
KINDS = ('email', 'attachment', 'document', 'media', 'export', 'calendar',
         'contacts', 'log', 'other')
STORAGE_MODES = ('Reference', 'Preserve')
ARCHIVE_METADATA_NAMES = frozenset({
    'archive.sqlite3', 'catalog.sqlite3', 'research.sqlite3',
    '.hb-encryption.json', 'preferences.json', 'boundary-notice.log',
    'mcp-audit.log'})


class ObjectError(Exception):
    """Base class for object repository failures."""


class ObjectNotFound(ObjectError):
    """No such object id in this archive."""


class UnsafeSource(ObjectError):
    """The source path is not safe to preserve."""


class InsufficientSpace(ObjectError):
    """There is not enough free disk space to preserve the requested bytes."""


class ObjectLocked(ObjectError):
    """Encrypted archive content is unavailable until the archive is unlocked."""


class PlaintextReader(io.RawIOBase):
    """File-like access to one object's plaintext, decrypting lazily if needed."""

    def __init__(self, handle, chunks=None):
        self._handle = handle
        self._chunks = chunks
        self._buffer = bytearray()
        self._finished = chunks is None

    def readable(self):
        return True

    def read(self, size=-1):
        if self._chunks is None:
            return self._handle.read() if size is None or size < 0 \
                else self._handle.read(size)
        if size is None or size < 0:
            for chunk in self._chunks:
                self._buffer.extend(chunk)
            self._finished = True
        else:
            while len(self._buffer) < size and not self._finished:
                try:
                    self._buffer.extend(next(self._chunks))
                except StopIteration:
                    self._finished = True
        if size is None or size < 0:
            data = bytes(self._buffer)
            self._buffer.clear()
            return data
        data = bytes(self._buffer[:size])
        del self._buffer[:size]
        return data

    def close(self):
        if not self.closed:
            try:
                self._handle.close()
            finally:
                self._chunks = None
                self._buffer.clear()
                super().close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class CopyCodec:
    """Identity codec: preserved bytes are stored exactly as received."""

    name = PLAIN_CODEC

    def seal(self, source, destination, object_id, chunk_size=DEFAULT_CHUNK,
             cancel_event=None, progress=None, content_key=None):
        digest = hashlib.sha256()
        size = 0
        stored = 0
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise ObjectError('ingestion cancelled')
            chunk = source.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
            destination.write(chunk)
            size += len(chunk)
            stored += len(chunk)
            if progress is not None:
                progress(size)
        return {'content_hash': digest.hexdigest(), 'size': size,
                'stored_size': stored, 'chunk_size': chunk_size, 'chunks': None,
                'nonce_prefix': None, 'salt': None, 'codec': self.name}

    def read(self, path, object_id, content_key=None):
        return PlaintextReader(open(path, 'rb'))

    def verify(self, path, object_id, content_key=None):
        digest = hashlib.sha256()
        size = 0
        with open(path, 'rb') as handle:
            for chunk in iter(lambda: handle.read(DEFAULT_CHUNK), b''):
                digest.update(chunk)
                size += len(chunk)
        return {'size': size, 'content_hash': digest.hexdigest()}


class SealedCodec:
    """Chunked AES-256-GCM codec for encrypted archives."""

    name = objects_crypto.CODEC_NAME

    def __init__(self, content_key):
        if content_key is None:
            raise ObjectLocked('the archive must be unlocked to read preserved content')
        self._content_key = bytes(content_key)

    def seal(self, source, destination, object_id, chunk_size=DEFAULT_CHUNK,
             cancel_event=None, progress=None, content_key=None):
        return objects_crypto.seal_stream(
            source, destination, self._content_key, object_id,
            chunk_size=chunk_size, cancel_event=cancel_event, progress=progress)

    def read(self, path, object_id, content_key=None):
        handle = open(path, 'rb')
        try:
            chunks = objects_crypto.read_stream(handle, self._content_key, object_id)
            return PlaintextReader(handle, chunks)
        except BaseException:
            handle.close()
            raise

    def verify(self, path, object_id, content_key=None):
        with open(path, 'rb') as handle:
            return objects_crypto.verify_stream(handle, self._content_key, object_id)


def codec_for(root, content_key=None):
    """Return the codec an archive's objects are stored with.

    Falls back to the identity codec only when the archive is not encrypted;
    an encrypted archive that is locked raises :class:`ObjectLocked` instead of
    silently reading ciphertext as if it were plaintext.
    """
    from .encryption import content_key as archive_content_key
    from .encryption import is_encrypted_archive
    if not is_encrypted_archive(root):
        return CopyCodec()
    if not objects_crypto.available():
        raise ObjectLocked(
            'managed object encryption needs the optional cryptography package; '
            'install it or use a plaintext archive')
    if content_key is None:
        content_key = archive_content_key(root)
    if content_key is None:
        raise ObjectLocked('the archive must be unlocked to read preserved content')
    return SealedCodec(content_key)


def object_id_for(content_hash):
    """Derive a stable, archive-local identifier from content.

    Deterministic within an archive so re-import after restore keeps ids, and
    opaque outside it: an id reveals nothing about the content.
    """
    return hashlib.sha256(('hb-continuum-object-v1:' + content_hash).encode()).hexdigest()


def _now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _within(path, parent):
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except (ValueError, OSError):
        return False


def _mime_for(path):
    import mimetypes
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or 'application/octet-stream'


class _BoundedSource:
    """Limit a verified-file stream even if the source grows during sealing."""
    def __init__(self, stream, limit):
        self.stream, self.remaining = stream, limit

    def read(self, size):
        chunk = self.stream.read(min(size, self.remaining + 1))
        if len(chunk) > self.remaining:
            raise UnsafeSource('source grew beyond the approved byte limit')
        self.remaining -= len(chunk)
        return chunk


class ObjectStore:
    """Content-addressed preservation store for one archive."""

    def __init__(self, root, codec=None, content_key=None):
        self.root = Path(root).expanduser()
        if self.root.is_symlink():
            raise ObjectError('archive root must not be a symbolic link')
        # Resolve the codec before touching any database: a locked encrypted
        # archive must fail closed here, not present ciphertext to SQLite.
        if codec is None:
            codec = codec_for(self.root, content_key)
        self.objects = self.root / OBJECTS_DIR
        self.staging = self.objects / STAGING_DIR
        self.objects.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.staging.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = db_connect(self.root / 'catalog.sqlite3', timeout=30)
        self.db.execute('PRAGMA foreign_keys=ON')
        apply_migrations(self.db, 'catalog')
        self.codec = codec

    def close(self):
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    @property
    def encrypted(self):
        return self.codec.name != PLAIN_CODEC

    # ---------------------------------------------------------------- paths
    def path_for(self, object_id):
        if not isinstance(object_id, str) or len(object_id) != 64:
            raise ObjectNotFound('object id must be a 64-character hex string')
        try:
            int(object_id, 16)
        except ValueError:
            raise ObjectNotFound('object id must be hexadecimal') from None
        return self.objects / object_id[:2] / object_id[2:4] / object_id

    # ------------------------------------------------------------ ingestion
    def _guard_source(self, path, *, allow_inside=False):
        try:
            lstat = path.lstat()
        except OSError as exc:
            raise UnsafeSource(f'{path}: cannot be read ({exc.strerror})') from None
        if stat.S_ISLNK(lstat.st_mode):
            raise UnsafeSource(f'{path}: symbolic links are not preserved')
        if not stat.S_ISREG(lstat.st_mode):
            raise UnsafeSource(f'{path}: not a regular file')
        if '..' in path.parts:
            raise UnsafeSource(f'{path}: paths containing ".." are rejected')
        if not allow_inside and _within(path, self.objects):
            # Re-importing the managed store would recurse into its own output.
            raise UnsafeSource(
                f'{path}: the managed object store cannot preserve itself')
        if not allow_inside and _within(path, self.root):
            resolved = path.resolve()
            if (resolved.parent == self.root.resolve()
                    and resolved.name in ARCHIVE_METADATA_NAMES):
                raise UnsafeSource(
                    f'{path}: archive databases and metadata are not preserved '
                    'as objects')

    def _check_space(self, size):
        free = self.disk_free()
        needed = int(size * (1.02 if self.encrypted else 1.0)) + objects_crypto.HEADER_BYTES
        if free is not None and free < needed:
            raise InsufficientSpace(
                f'{needed} bytes are required but only {free} are free')

    def disk_free(self):
        try:
            return shutil.disk_usage(str(self.objects)).free
        except OSError:
            return None

    def put_path(self, path, *, name=None, mime=None, kind='other', origin='',
                 record_id=None, source_type=None, metadata=None,
                 chunk_size=DEFAULT_CHUNK, progress=None, cancel_event=None,
                 max_bytes=DEFAULT_MAX_BYTES, require_space=True,
                 allow_inside=False, expected_hash=None, dedupe_source=False):
        """Preserve one file. Returns the object row plus ``deduplicated``."""
        source_path = Path(path).expanduser()
        self._guard_source(source_path, allow_inside=allow_inside)
        if kind not in KINDS:
            raise ObjectError(f'kind must be one of {", ".join(KINDS)}')
        if max_bytes is None:
            max_bytes = DEFAULT_MAX_BYTES
        try:
            size = source_path.stat().st_size
        except OSError as exc:
            raise UnsafeSource(f'{path}: cannot be read') from None
        if size > max_bytes:
            raise ObjectError(
                f'{path}: {size} bytes exceeds the {max_bytes} byte limit')
        if require_space:
            self._check_space(size)
        original_name = name or source_path.name
        if '/' in original_name or '\\' in original_name or original_name in ('', '.', '..'):
            raise UnsafeSource(f'{original_name!r}: invalid original filename')

        staged = self.staging / f'.part-{secrets.token_hex(8)}'
        object_id = secrets.token_hex(32)
        metadata = dict(metadata or {})
        try:
            if expected_hash is not None:
                flags = (os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
                         | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0))
                opened = os.fdopen(os.open(source_path, flags), 'rb')
            else:
                opened = open(source_path, 'rb')
            with opened as source, open(staged, 'wb') as destination:
                if expected_hash is not None and not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                    raise UnsafeSource('source is no longer a regular file')
                stream = _BoundedSource(source, max_bytes) if expected_hash is not None else source
                sealed = self.codec.seal(
                    stream, destination, object_id, chunk_size=chunk_size,
                    cancel_event=cancel_event, progress=progress)
                destination.flush()
                os.fsync(destination.fileno())
            content_hash = sealed['content_hash']
            if sealed['size'] > max_bytes or (expected_hash is not None and content_hash != expected_hash):
                raise UnsafeSource('source bytes changed or exceeded the approved limit')
            existing = self._by_content(content_hash)
            if existing is not None:
                staged.unlink(missing_ok=True)
                if dedupe_source:
                    association = self.associate(existing['object_id'], name=original_name,
                        original_path=str(source_path), mime=mime or '', kind=kind,
                        origin=origin, record_id=record_id, source_type=source_type, metadata=metadata)
                else:
                    association = self._associate(existing['object_id'], original_name,
                                                  str(source_path), mime, kind, origin,
                                                  record_id, source_type, metadata)
                return {**existing, 'deduplicated': True, 'association_id': association}
            final = self.path_for(object_id)
            final.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.replace(staged, final)
            self._fsync_dir(final.parent)
            with self.db:
                self.db.execute(
                    'INSERT INTO objects(object_id,content_hash,size,stored_size,mime,'
                    'codec,nonce_prefix,salt,created_at,last_verified_at) '
                    'VALUES(?,?,?,?,?,?,?,?,?,NULL)',
                    (object_id, content_hash, sealed['size'], sealed['stored_size'],
                     mime or _mime_for(source_path), sealed['codec'],
                     sealed['nonce_prefix'], sealed['salt'], _now()))
        except BaseException:
            staged.unlink(missing_ok=True)
            raise
        association = self._associate(object_id, original_name, str(source_path), mime,
                                      kind, origin, record_id, source_type, metadata)
        return {**self.get(object_id), 'deduplicated': False,
                'association_id': association}

    def put_bytes(self, data, *, name, **kwargs):
        """Preserve in-memory bytes under a name, streaming them through a temp file."""
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise ObjectError('put_bytes requires bytes')
        temporary = self.staging / f'.src-{secrets.token_hex(8)}'
        try:
            temporary.write_bytes(bytes(data))
            return self.put_path(temporary, name=name, allow_inside=True, **kwargs)
        finally:
            temporary.unlink(missing_ok=True)

    def _by_content(self, content_hash):
        row = self.db.execute(
            'SELECT object_id,content_hash,size,stored_size,mime,codec,created_at '
            'FROM objects WHERE content_hash=?', (content_hash,)).fetchone()
        if row is None:
            return None
        keys = ('object_id', 'content_hash', 'size', 'stored_size', 'mime', 'codec',
                'created_at')
        return dict(zip(keys, row))

    def associate(self, object_id, *, name, original_path=None, mime='', kind='other',
                  origin='', record_id=None, source_type=None, metadata=None):
        """Attach another logical source to a preserved object.

        Used when the same bytes are known by several names or records; the
        blob is not written again. Repeating an identical association is a
        no-op so imports and migrations can be re-run safely.
        """
        self.get(object_id)
        metadata_json = json.dumps(dict(metadata or {}), sort_keys=True)
        existing = self.db.execute(
            'SELECT id FROM object_sources WHERE object_id=? AND original_name=? '
            'AND kind=? AND origin=? AND record_id IS ? AND metadata_json=?',
            (object_id, name, kind, origin or '', record_id, metadata_json)).fetchone()
        if existing is not None:
            return int(existing[0])
        return self._associate(object_id, name, original_path or '', mime, kind, origin,
                               record_id, source_type, dict(metadata or {}))

    def _associate(self, object_id, original_name, original_path, mime, kind, origin,
                   record_id, source_type, metadata):
        with self.db:
            cursor = self.db.execute(
                'INSERT INTO object_sources(object_id,original_name,original_path,mime,'
                'kind,origin,source_type,record_id,metadata_json,preserved_at) '
                'VALUES(?,?,?,?,?,?,?,?,?,?)',
                (object_id, original_name, original_path, mime or '', kind, origin or '',
                 source_type, record_id, json.dumps(metadata, sort_keys=True), _now()))
        return int(cursor.lastrowid)

    def _fsync_dir(self, directory):
        try:
            fd = os.open(directory, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    # ------------------------------------------------------------- retrieval
    def get(self, object_id):
        row = self.db.execute(
            'SELECT object_id,content_hash,size,stored_size,mime,codec,created_at,'
            'last_verified_at FROM objects WHERE object_id=?', (object_id,)).fetchone()
        if row is None:
            raise ObjectNotFound(f'no such object: {object_id}')
        keys = ('object_id', 'content_hash', 'size', 'stored_size', 'mime', 'codec',
                'created_at', 'last_verified_at')
        return dict(zip(keys, row))

    def open(self, object_id, *, record=False):
        """Open one object's plaintext for reading; records access if asked."""
        info = self.get(object_id)
        path = self.path_for(object_id)
        if not path.is_file():
            raise ObjectNotFound(f'object file is missing for {object_id}')
        if record:
            with self.db:
                self.db.execute('UPDATE objects SET last_verified_at=? WHERE object_id=?',
                                (_now(), object_id))
        return self.codec.read(path, object_id, info.get('content_hash'))

    def read_bytes(self, object_id, limit=None):
        with self.open(object_id) as handle:
            data = handle.read() if limit is None else handle.read(limit)
        return data

    def export(self, object_id, destination):
        """Stream one object back out to *destination*, verifying as it goes."""
        info = self.get(object_id)
        digest = hashlib.sha256()
        size = 0
        target = Path(destination).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        with self.open(object_id) as source, open(target, 'wb') as handle:
            for chunk in iter(lambda: source.read(DEFAULT_CHUNK), b''):
                digest.update(chunk)
                handle.write(chunk)
                size += len(chunk)
        if digest.hexdigest() != info['content_hash'] or size != info['size']:
            target.unlink(missing_ok=True)
            raise ObjectError(f'object {object_id} did not verify while exporting')
        return {'object_id': object_id, 'destination': str(target), 'size': size,
                'content_hash': digest.hexdigest()}

    # ------------------------------------------------------------- inspection
    def references(self, object_id):
        rows = self.db.execute(
            'SELECT id,original_name,original_path,mime,kind,origin,source_type,'
            'record_id,preserved_at FROM object_sources WHERE object_id=? '
            'ORDER BY id', (object_id,)).fetchall()
        keys = ('id', 'original_name', 'original_path', 'mime', 'kind', 'origin',
                'source_type', 'record_id', 'preserved_at')
        return [dict(zip(keys, row)) for row in rows]

    def verify(self, object_id, *, record=False):
        """Read-only integrity check of one object against its recorded digest."""
        info = self.get(object_id)
        path = self.path_for(object_id)
        if not path.is_file():
            return {'object_id': object_id, 'ok': False, 'reason': 'missing',
                    'expected_hash': info['content_hash']}
        try:
            measured = self.codec.verify(path, object_id, info['content_hash'])
        except objects_crypto.ObjectAuthenticationError as exc:
            return {'object_id': object_id, 'ok': False, 'reason': 'unauthenticated',
                    'detail': str(exc), 'expected_hash': info['content_hash']}
        ok = (measured['content_hash'] == info['content_hash']
              and measured['size'] == info['size']
              and path.stat().st_size == info['stored_size'])
        if ok and record:
            with self.db:
                self.db.execute('UPDATE objects SET last_verified_at=? WHERE object_id=?',
                                (_now(), object_id))
        return {'object_id': object_id, 'ok': ok,
                'reason': None if ok else 'mismatch',
                'expected_hash': info['content_hash'],
                'measured_hash': measured['content_hash'],
                'expected_size': info['size'], 'measured_size': measured['size'],
                'stored_size': path.stat().st_size}

    def audit(self, deep=True, progress=None, cancel_event=None):
        """Detect missing, corrupted and orphaned objects. Read-only.

        ``progress(done, total, object_id)`` lets a caller with a user interface
        report a deep check that can take minutes on a large archive;
        ``cancel_event`` stops after the object in hand and reports what was
        checked.
        """
        rows = self.db.execute(
            'SELECT object_id,content_hash,size,stored_size FROM objects').fetchall()
        known = {row[0] for row in rows}
        missing = []
        corrupt = []
        checked = 0
        total = len(rows)
        for object_id, content_hash, size, stored_size in rows:
            if cancel_event is not None and cancel_event.is_set():
                break
            checked += 1
            if progress is not None:
                progress(checked, total, object_id)
            path = self.path_for(object_id)
            if not path.is_file():
                missing.append({'object_id': object_id})
                continue
            if path.stat().st_size != stored_size:
                corrupt.append({'object_id': object_id, 'reason': 'stored size changed'})
                continue
            if deep:
                result = self.verify(object_id)
                if not result['ok']:
                    corrupt.append({'object_id': object_id,
                                    'reason': result.get('reason') or 'mismatch'})
        orphaned = []
        for path in self._blob_paths():
            if path.name not in known:
                orphaned.append({'path': str(path), 'size': path.stat().st_size})
        staged = [{'path': str(path), 'size': path.stat().st_size}
                  for path in sorted(self.staging.iterdir()) if path.is_file()]
        return {'objects': len(rows), 'checked': checked, 'missing': missing,
                'corrupt': corrupt, 'orphaned': orphaned, 'staging': staged,
                'associations': self.db.execute(
                    'SELECT count(*) FROM object_sources').fetchone()[0]}

    def _blob_paths(self):
        for path in sorted(self.objects.glob('*/*/*')):
            if path.is_file():
                yield path

    def recover(self, *, dry_run=False, prune_orphans=False):
        """Remove interrupted writes, optionally pruning unreferenced blobs."""
        removed_staging = []
        for path in sorted(self.staging.iterdir()):
            if not path.is_file():
                continue
            removed_staging.append(str(path))
            if not dry_run:
                path.unlink(missing_ok=True)
        removed_orphans = []
        if prune_orphans:
            known = {row[0] for row in self.db.execute('SELECT object_id FROM objects')}
            for path in self._blob_paths():
                if path.name in known:
                    continue
                removed_orphans.append(str(path))
                if not dry_run:
                    path.unlink(missing_ok=True)
        for parent in sorted(self.objects.glob('*/*')):
            if parent.is_dir() and not any(parent.iterdir()):
                try:
                    parent.rmdir()
                except OSError:
                    pass
        return {'dry_run': dry_run, 'staging_removed': removed_staging,
                'orphans_removed': removed_orphans}

    def status(self):
        totals = self.db.execute(
            'SELECT count(*), COALESCE(sum(size),0), COALESCE(sum(stored_size),0) '
            'FROM objects').fetchone()
        sources = self.db.execute(
            'SELECT kind, count(*), COALESCE(sum(size),0) FROM object_sources o '
            'JOIN objects b ON b.object_id=o.object_id GROUP BY kind ORDER BY kind'
        ).fetchall()
        return {'objects': totals[0], 'plaintext_bytes': totals[1],
                'stored_bytes': totals[2],
                'associations': self.db.execute(
                    'SELECT count(*) FROM object_sources').fetchone()[0],
                'by_kind': [{'kind': row[0], 'references': row[1], 'bytes': row[2]}
                            for row in sources],
                'codec': self.codec.name, 'encrypted': self.encrypted,
                'free_bytes': self.disk_free()}

    def estimate(self, paths, *, deep=True, max_bytes=DEFAULT_MAX_BYTES):
        """Estimate what preserving *paths* would add before touching anything."""
        candidates, problems = [], []
        for raw in paths:
            path = Path(raw).expanduser()
            if path.is_symlink():
                problems.append(f'{path}: symbolic links are not preserved')
                continue
            if not path.exists():
                problems.append(f'{path}: not found')
                continue
            if path.is_file():
                candidates.append(path)
                continue
            for child in sorted(path.rglob('*')):
                if child.is_symlink():
                    problems.append(f'{child}: symbolic links are not preserved')
                    continue
                if child.is_file():
                    candidates.append(child)
        files = 0
        total = 0
        duplicates = 0
        duplicate_bytes = 0
        seen = set()
        for path in candidates:
            try:
                size = path.stat().st_size
            except OSError:
                problems.append(f'{path}: cannot be read')
                continue
            files += 1
            total += size
            if deep:
                digest = hashlib.sha256()
                try:
                    with open(path, 'rb') as handle:
                        for chunk in iter(lambda: handle.read(DEFAULT_CHUNK), b''):
                            digest.update(chunk)
                except OSError:
                    problems.append(f'{path}: cannot be read')
                    continue
                hexdigest = digest.hexdigest()
                if hexdigest in seen or self._by_content(hexdigest) is not None:
                    duplicates += 1
                    duplicate_bytes += size
                else:
                    seen.add(hexdigest)
        additional = max(0, total - duplicate_bytes)
        free = self.disk_free()
        return {'files': files, 'bytes': total, 'duplicates': duplicates,
                'duplicate_bytes': duplicate_bytes, 'additional_bytes': additional,
                'encrypted': self.encrypted,
                'free_bytes': free,
                'sufficient': free is None or free > additional,
                'over_limit': total > max_bytes,
                'problems': problems[:50], 'problem_count': len(problems)}
