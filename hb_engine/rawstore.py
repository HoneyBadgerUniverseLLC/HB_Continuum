# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Access to the archive's copy of each original message.

Two layouts exist:

``raw/<hash>.eml``
    A plaintext archive keeps the message bytes exactly as received. This has
    always been the layout, and it stays unchanged so existing archives and
    their backups keep working.

``raw/<hash>.eml.enc``
    An encrypted archive stores the same bytes sealed with the chunked
    AES-256-GCM codec from :mod:`objects_crypto`. The ciphertext is
    self-describing (its header carries the salt and nonce prefix) and bound to
    the message hash, so a renamed or swapped file fails authentication.

Every reader goes through this module. Nothing else should build a path under
``raw/`` and open it directly, because for an encrypted archive that path holds
ciphertext, and reading it as a message would either fail confusingly or, worse,
succeed on garbage.
"""
from __future__ import annotations

import hashlib
import io
import os
import tempfile
from pathlib import Path

from . import objects_crypto

PLAIN_SUFFIX = '.eml'
SEALED_SUFFIX = '.eml.enc'
DIRECTORY = 'raw'
SECRET_LIMIT = 128 * 1024 * 1024


class RawStoreError(Exception):
    """The stored copy of a message is missing or failed authentication."""


class RawStoreLocked(RawStoreError):
    """The archive is encrypted and has not been unlocked."""


def _digest_of(path):
    name = path.name
    if name.endswith(SEALED_SUFFIX):
        return name[:-len(SEALED_SUFFIX)]
    if name.endswith(PLAIN_SUFFIX):
        return name[:-len(PLAIN_SUFFIX)]
    return None


def _valid_digest(value):
    if not isinstance(value, str) or len(value) != 64:
        return False
    try:
        int(value, 16)
    except ValueError:
        return False
    return True


class RawStore:
    """Read and write the archive's own copy of each message."""

    def __init__(self, root, content_key=None, sealed=None):
        self.root = Path(root).expanduser()
        self.directory = self.root / DIRECTORY
        if self.directory.is_symlink():
            raise RawStoreError('the raw store must not be a symbolic link')
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if sealed is None:
            sealed = (self.root / '.hb-encryption.json').is_file()
        self.sealed = bool(sealed)
        if self.sealed and content_key is None:
            from .encryption import content_key as archive_key
            content_key = archive_key(self.root)
        if self.sealed and content_key is None:
            raise RawStoreLocked('the archive must be unlocked to read its messages')
        self._key = bytes(content_key) if content_key is not None else None

    # ------------------------------------------------------------------ paths
    def path(self, digest):
        if not _valid_digest(digest):
            raise RawStoreError(f'{digest!r} is not a message hash')
        suffix = SEALED_SUFFIX if self.sealed else PLAIN_SUFFIX
        return self.directory / (digest + suffix)

    def exists(self, digest):
        try:
            return self.path(digest).is_file()
        except RawStoreError:
            return False

    def digests(self):
        """Every message hash with a stored copy, in name order."""
        suffix = SEALED_SUFFIX if self.sealed else PLAIN_SUFFIX
        for path in sorted(self.directory.glob('*' + suffix)):
            if path.is_symlink() or not path.is_file():
                continue
            digest = _digest_of(path)
            if digest and _valid_digest(digest):
                yield digest

    def _object_id(self, digest):
        # Deterministic and archive-local, so a sealed copy can be reopened
        # without extra metadata and a swapped file fails authentication.
        return 'raw:' + digest

    # ------------------------------------------------------------------ write
    def write(self, raw, digest):
        """Store one message atomically. Returns the path written."""
        if not _valid_digest(digest):
            raise RawStoreError('message hash must be 64 hexadecimal characters')
        target = self.path(digest)
        if target.exists():
            return target
        if len(raw) > SECRET_LIMIT:
            raise RawStoreError('message exceeds the 128 MiB limit')
        handle = tempfile.NamedTemporaryFile(dir=self.directory, delete=False)
        temporary = Path(handle.name)
        try:
            with handle:
                if self.sealed:
                    objects_crypto.seal_stream(io.BytesIO(raw), handle, self._key,
                                               self._object_id(digest))
                else:
                    handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        return target

    # ------------------------------------------------------------------- read
    def open(self, digest):
        """Return a binary reader over the plaintext of one message."""
        path = self.path(digest)
        if not path.is_file():
            raise RawStoreError(f'no stored copy of message {digest}')
        if not self.sealed:
            return open(path, 'rb')
        handle = open(path, 'rb')
        try:
            chunks = objects_crypto.read_stream(handle, self._key,
                                                self._object_id(digest))
        except BaseException:
            handle.close()
            raise
        return _ChunkReader(handle, chunks)

    def read(self, digest):
        with self.open(digest) as handle:
            return handle.read()

    def verify(self, digest):
        """Recompute the message hash from the stored copy."""
        try:
            if self.path(digest).is_symlink():
                return False
            with self.open(digest) as handle:
                checksum = hashlib.sha256()
                while chunk := handle.read(64 * 1024):
                    checksum.update(chunk)
            return checksum.hexdigest() == digest
        except (OSError, RawStoreError, objects_crypto.ObjectAuthenticationError, ValueError):
            return False

    def read_if_present(self, digest):
        """Bytes of one message, or ``None`` when no copy exists."""
        try:
            return self.read(digest)
        except RawStoreError:
            return None


class _ChunkReader(io.RawIOBase):
    """Minimal file-like wrapper over a decrypting chunk iterator."""

    def __init__(self, handle, chunks):
        self._handle = handle
        self._chunks = chunks
        self._buffer = bytearray()

    def readable(self):
        return True

    def read(self, size=-1):
        if size is None or size < 0:
            for chunk in self._chunks:
                self._buffer.extend(chunk)
            data = bytes(self._buffer)
            self._buffer.clear()
            return data
        while len(self._buffer) < size:
            try:
                self._buffer.extend(next(self._chunks))
            except StopIteration:
                break
        data = bytes(self._buffer[:size])
        del self._buffer[:size]
        return data

    def close(self):
        if not self.closed:
            try:
                self._handle.close()
            finally:
                self._buffer.clear()
                super().close()


def open_for(root, content_key=None):
    """Return the raw store for an archive, discovering the layout itself."""
    return RawStore(root, content_key=content_key)


def reader_for(root):
    """Return ``callable(digest) -> bytes | None`` for read-only callers."""
    store = open_for(root)
    return store.read_if_present
