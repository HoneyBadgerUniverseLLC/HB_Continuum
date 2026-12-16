# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Authenticated, chunked encryption for managed archive objects.

A preserved object is written as a header followed by authenticated records::

    magic "HBCO1" | version | chunk size | nonce prefix (8) | salt (16)
    record*: u32 length | AES-256-GCM ciphertext (plaintext chunk + 16 byte tag)

The last record is *terminal*: its plaintext is a small JSON summary holding the
plaintext size, chunk count and SHA-256 of the plaintext. Each record's
additional authenticated data binds the header, the archive-local object id,
the record index and whether the record is terminal, so chunk reordering,
deletion, duplication, substitution between objects and truncation all fail
authentication.

Nonces are an 8-byte random prefix per object plus the 4-byte record index, and
every object gets its own key derived with HKDF-SHA256 from the archive content
key and a random 16-byte salt. Re-encrypting identical bytes therefore produces
different ciphertext: nothing here is deterministic and nothing supports
cross-archive deduplication.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os

MAGIC = b'HBCO1'
VERSION = 1
CHUNK_SIZE = 1024 * 1024
TAG_BYTES = 16
NONCE_PREFIX_BYTES = 8
SALT_BYTES = 16
KEY_BYTES = 32
HEADER_BYTES = len(MAGIC) + 1 + 4 + NONCE_PREFIX_BYTES + SALT_BYTES
CODEC_NAME = 'aes-256-gcm-chunked-v1'
HKDF_INFO = b'hb-continuum/object/v1'
WRAP_AAD = b'hb-continuum/content-key/v1'
MAX_CHUNKS = (1 << 32) - 1
MAX_TERMINAL_BYTES = 512


class CryptoUnavailable(Exception):
    """The optional cryptography dependency is missing."""


class ObjectAuthenticationError(Exception):
    """Ciphertext failed authentication: wrong key, tampering or corruption."""


class ObjectTruncatedError(ObjectAuthenticationError):
    """The stream ended before its terminal record."""


def _cryptography():
    try:
        from cryptography.exceptions import InvalidTag  # noqa: F401
        from cryptography.hazmat.primitives import hashes  # noqa: F401
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF  # noqa: F401
    except ImportError as exc:  # pragma: no cover - packaging checks cover this
        raise CryptoUnavailable(
            'authenticated object encryption requires the optional cryptography '
            'package; no unencrypted fallback was attempted') from exc


def available() -> bool:
    try:
        _cryptography()
    except CryptoUnavailable:
        return False
    return True


def _aesgcm(key):
    _cryptography()
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    return AESGCM(key)


def _invalid_tag():
    _cryptography()
    from cryptography.exceptions import InvalidTag
    return InvalidTag


def object_key(master_key, salt):
    """Derive one object's key from the archive content key."""
    _cryptography()
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    if len(master_key) != KEY_BYTES:
        raise ValueError('archive content key must be 32 bytes')
    if len(salt) != SALT_BYTES:
        raise ValueError(f'object salt must be {SALT_BYTES} bytes')
    return HKDF(algorithm=hashes.SHA256(), length=KEY_BYTES, salt=salt,
                info=HKDF_INFO).derive(master_key)


def wrap_content_key(kek, content_key):
    """Wrap the archive content key under a password-derived key."""
    _cryptography()
    if len(kek) != KEY_BYTES or len(content_key) != KEY_BYTES:
        raise ValueError('keys must be 32 bytes')
    nonce = os.urandom(12)
    sealed = _aesgcm(kek).encrypt(nonce, content_key, WRAP_AAD)
    return {'nonce': base64.b64encode(nonce).decode('ascii'),
            'ciphertext': base64.b64encode(sealed).decode('ascii')}


def unwrap_content_key(kek, blob):
    """Recover the content key, failing closed on any authentication error."""
    _cryptography()
    if not isinstance(blob, dict):
        raise ObjectAuthenticationError('wrapped content key is malformed')
    try:
        nonce = base64.b64decode(blob['nonce'], validate=True)
        sealed = base64.b64decode(blob['ciphertext'], validate=True)
    except (KeyError, TypeError, ValueError):
        raise ObjectAuthenticationError('wrapped content key is malformed') from None
    if len(nonce) != 12 or len(sealed) != KEY_BYTES + TAG_BYTES:
        raise ObjectAuthenticationError('wrapped content key is malformed')
    try:
        value = _aesgcm(kek).decrypt(nonce, sealed, WRAP_AAD)
    except _invalid_tag():
        raise ObjectAuthenticationError(
            'the archive key could not be authenticated') from None
    if len(value) != KEY_BYTES:
        raise ObjectAuthenticationError('wrapped content key has the wrong length')
    return value


def _aad(header, object_id, index, terminal):
    return (header + object_id.encode('utf-8') + index.to_bytes(4, 'big')
            + (b'F' if terminal else b'C'))


def build_header(chunk_size=CHUNK_SIZE):
    """Return ``(header, nonce_prefix, salt)`` for one newly sealed object."""
    if not 4096 <= chunk_size <= 16 * 1024 * 1024:
        raise ValueError('chunk size must be between 4 KiB and 16 MiB')
    nonce_prefix = os.urandom(NONCE_PREFIX_BYTES)
    salt = os.urandom(SALT_BYTES)
    header = (MAGIC + bytes([VERSION]) + chunk_size.to_bytes(4, 'big')
              + nonce_prefix + salt)
    return header, nonce_prefix, salt


def parse_header(blob):
    if len(blob) < HEADER_BYTES or not blob.startswith(MAGIC):
        raise ObjectAuthenticationError('object header is missing or unrecognised')
    if blob[len(MAGIC)] != VERSION:
        raise ObjectAuthenticationError('unsupported object format version')
    start = len(MAGIC) + 1
    chunk_size = int.from_bytes(blob[start:start + 4], 'big')
    if not 4096 <= chunk_size <= 16 * 1024 * 1024:
        raise ObjectAuthenticationError('object header declares an invalid chunk size')
    start += 4
    nonce_prefix = blob[start:start + NONCE_PREFIX_BYTES]
    salt = blob[start + NONCE_PREFIX_BYTES:start + NONCE_PREFIX_BYTES + SALT_BYTES]
    return {'chunk_size': chunk_size, 'nonce_prefix': nonce_prefix, 'salt': salt,
            'header': blob[:HEADER_BYTES]}


def seal_stream(source, destination, content_key, object_id,
                chunk_size=CHUNK_SIZE, cancel_event=None, progress=None):
    """Encrypt *source* into *destination* in bounded memory.

    Returns the metadata the object catalogue needs. A cancelled or failed seal
    leaves a partial staging file; the caller removes it.
    """
    if not object_id:
        raise ValueError('object id is required')
    header, nonce_prefix, salt = build_header(chunk_size)
    aead = _aesgcm(object_key(content_key, salt))
    digest = hashlib.sha256()
    size = 0
    index = 0
    stored = 0
    destination.write(header)
    stored += len(header)
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise ObjectAuthenticationError('ingestion cancelled')
        chunk = source.read(chunk_size)
        if not chunk:
            break
        digest.update(chunk)
        size += len(chunk)
        nonce = nonce_prefix + index.to_bytes(4, 'big')
        sealed = aead.encrypt(nonce, chunk, _aad(header, object_id, index, False))
        destination.write(len(sealed).to_bytes(4, 'big'))
        destination.write(sealed)
        stored += 4 + len(sealed)
        index += 1
        if index > MAX_CHUNKS:
            raise ValueError('object is too large for this format')
        if progress is not None:
            progress(size)
    summary = json.dumps({'size': size, 'chunks': index,
                          'sha256': digest.hexdigest()},
                         separators=(',', ':')).encode('utf-8')
    nonce = nonce_prefix + index.to_bytes(4, 'big')
    sealed = aead.encrypt(nonce, summary, _aad(header, object_id, index, True))
    destination.write(len(sealed).to_bytes(4, 'big'))
    destination.write(sealed)
    stored += 4 + len(sealed)
    return {'content_hash': digest.hexdigest(), 'size': size, 'stored_size': stored,
            'chunk_size': chunk_size, 'chunks': index,
            'nonce_prefix': nonce_prefix, 'salt': salt, 'codec': CODEC_NAME}


def read_stream(source, content_key, object_id):
    """Yield plaintext chunks, authenticating every record in order."""
    parsed = parse_header(source.read(HEADER_BYTES))
    header = parsed['header']
    aead = _aesgcm(object_key(content_key, parsed['salt']))
    digest = hashlib.sha256()
    size = 0
    index = 0
    while True:
        length_bytes = source.read(4)
        if not length_bytes:
            raise ObjectTruncatedError('object stream ended before its terminal record')
        if len(length_bytes) != 4:
            raise ObjectTruncatedError('object stream is truncated mid-record')
        length = int.from_bytes(length_bytes, 'big')
        if not TAG_BYTES < length <= parsed['chunk_size'] + TAG_BYTES + 4:
            raise ObjectAuthenticationError('object record has an invalid length')
        sealed = source.read(length)
        if len(sealed) != length:
            raise ObjectTruncatedError('object stream is truncated mid-record')
        nonce = parsed['nonce_prefix'] + index.to_bytes(4, 'big')
        terminal = False
        try:
            plaintext = aead.decrypt(nonce, sealed,
                                     _aad(header, object_id, index, False))
        except _invalid_tag():
            if length > MAX_TERMINAL_BYTES + TAG_BYTES:
                raise ObjectAuthenticationError(
                    f'object record {index} failed authentication') from None
            try:
                plaintext = aead.decrypt(nonce, sealed,
                                         _aad(header, object_id, index, True))
            except _invalid_tag():
                raise ObjectAuthenticationError(
                    f'object record {index} failed authentication') from None
            terminal = True
        if not terminal:
            digest.update(plaintext)
            size += len(plaintext)
            index += 1
            yield plaintext
            continue
        try:
            summary = json.loads(plaintext.decode('utf-8'))
        except (UnicodeDecodeError, ValueError):
            raise ObjectAuthenticationError('terminal record is malformed') from None
        if summary.get('size') != size or summary.get('chunks') != index:
            raise ObjectAuthenticationError(
                'terminal record does not match the bytes that were read back')
        if summary.get('sha256') != digest.hexdigest():
            raise ObjectAuthenticationError(
                'object content hash does not match its terminal record')
        if source.read(1):
            raise ObjectAuthenticationError('unexpected bytes after terminal record')
        return


def verify_stream(source, content_key, object_id):
    """Read an object to completion and return its plaintext size and digest."""
    digest = hashlib.sha256()
    size = 0
    for chunk in read_stream(source, content_key, object_id):
        digest.update(chunk)
        size += len(chunk)
    return {'size': size, 'content_hash': digest.hexdigest()}
