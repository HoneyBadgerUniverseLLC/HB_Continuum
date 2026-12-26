# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Chunked authenticated encryption: ordering, truncation and key handling."""
import io
import os
import unittest

from hb_engine import objects_crypto

requires_crypto = unittest.skipUnless(
    objects_crypto.available(), 'cryptography is not installed')


@requires_crypto
class SealAndOpenTests(unittest.TestCase):
    def setUp(self):
        self.key = os.urandom(32)
        self.object_id = 'a' * 64

    def seal(self, payload, chunk_size=4096, object_id=None):
        sealed = io.BytesIO()
        info = objects_crypto.seal_stream(
            io.BytesIO(payload), sealed, self.key, object_id or self.object_id,
            chunk_size=chunk_size)
        return sealed.getvalue(), info

    def open(self, blob, object_id=None):
        return b''.join(objects_crypto.read_stream(
            io.BytesIO(blob), self.key, object_id or self.object_id))

    def test_round_trip_preserves_bytes_and_reports_metadata(self):
        payload = os.urandom(10_000)
        blob, info = self.seal(payload)
        self.assertEqual(self.open(blob), payload)
        self.assertEqual(info['size'], len(payload))
        self.assertEqual(info['content_hash'],
                         __import__('hashlib').sha256(payload).hexdigest())
        self.assertEqual(info['codec'], objects_crypto.CODEC_NAME)
        self.assertGreater(info['stored_size'], info['size'])
        self.assertEqual(info['chunks'], 3)

    def test_empty_object_round_trips(self):
        blob, info = self.seal(b'')
        self.assertEqual(self.open(blob), b'')
        self.assertEqual(info['chunks'], 0)

    def test_ciphertext_contains_no_plaintext(self):
        payload = b'SECRET-MARKER-' * 100
        blob, _ = self.seal(payload)
        self.assertNotIn(b'SECRET-MARKER', blob)

    def test_identical_plaintext_seals_differently_each_time(self):
        payload = b'repeatable plaintext'
        first, _ = self.seal(payload)
        second, _ = self.seal(payload)
        self.assertNotEqual(first, second)

    def test_wrong_key_fails_authentication(self):
        blob, _ = self.seal(b'protected')
        with self.assertRaises(objects_crypto.ObjectAuthenticationError):
            b''.join(objects_crypto.read_stream(
                io.BytesIO(blob), os.urandom(32), self.object_id))

    def test_altered_tag_fails_authentication(self):
        blob, _ = self.seal(b'protected content')
        tampered = bytearray(blob)
        tampered[-1] ^= 0x01
        with self.assertRaises(objects_crypto.ObjectAuthenticationError):
            self.open(bytes(tampered))

    def test_altered_ciphertext_fails_authentication(self):
        blob, _ = self.seal(os.urandom(9000))
        tampered = bytearray(blob)
        tampered[-60] ^= 0x80
        with self.assertRaises(objects_crypto.ObjectAuthenticationError):
            self.open(bytes(tampered))

    def test_truncation_is_detected(self):
        blob, info = self.seal(os.urandom(9000))
        with self.assertRaises(objects_crypto.ObjectTruncatedError):
            self.open(blob[:len(blob) // 2])

    def test_dropping_the_terminal_record_is_detected(self):
        blob, info = self.seal(os.urandom(9000))
        records = []
        header = blob[:objects_crypto.HEADER_BYTES]
        rest = blob[objects_crypto.HEADER_BYTES:]
        while rest:
            length = int.from_bytes(rest[:4], 'big')
            records.append(rest[:4 + length])
            rest = rest[4 + length:]
        without_terminal = header + b''.join(records[:-1])
        with self.assertRaises(objects_crypto.ObjectTruncatedError):
            self.open(without_terminal)

    def test_reordered_records_are_rejected(self):
        blob, _ = self.seal(os.urandom(20_000), chunk_size=4096)
        header = blob[:objects_crypto.HEADER_BYTES]
        rest = blob[objects_crypto.HEADER_BYTES:]
        records = []
        while rest:
            length = int.from_bytes(rest[:4], 'big')
            records.append(rest[:4 + length])
            rest = rest[4 + length:]
        swapped = header + records[1] + records[0] + b''.join(records[2:])
        with self.assertRaises(objects_crypto.ObjectAuthenticationError):
            self.open(swapped)

    def test_object_identity_is_bound_to_the_ciphertext(self):
        blob, _ = self.seal(b'identity bound')
        with self.assertRaises(objects_crypto.ObjectAuthenticationError):
            self.open(blob, object_id='b' * 64)

    def test_tampered_header_is_rejected(self):
        blob, _ = self.seal(b'header bound')
        tampered = bytearray(blob)
        tampered[4] = 2
        with self.assertRaises(objects_crypto.ObjectAuthenticationError):
            self.open(bytes(tampered))
        with self.assertRaises(objects_crypto.ObjectAuthenticationError):
            objects_crypto.parse_header(b'not-an-object')

    def test_chunk_size_bounds_are_enforced(self):
        with self.assertRaises(ValueError):
            objects_crypto.build_header(1024)
        with self.assertRaises(ValueError):
            objects_crypto.build_header(64 * 1024 * 1024)

    def test_verify_stream_reports_the_plaintext_digest(self):
        payload = os.urandom(5000)
        blob, info = self.seal(payload)
        measured = objects_crypto.verify_stream(
            io.BytesIO(blob), self.key, self.object_id)
        self.assertEqual(measured['size'], len(payload))
        self.assertEqual(measured['content_hash'], info['content_hash'])


@requires_crypto
class ContentKeyWrapTests(unittest.TestCase):
    def test_wrap_and_unwrap_round_trip(self):
        kek = os.urandom(32)
        content = os.urandom(32)
        blob = objects_crypto.wrap_content_key(kek, content)
        self.assertEqual(set(blob), {'nonce', 'ciphertext'})
        self.assertEqual(objects_crypto.unwrap_content_key(kek, blob), content)

    def test_wrapping_is_randomised(self):
        kek = os.urandom(32)
        content = os.urandom(32)
        first = objects_crypto.wrap_content_key(kek, content)
        second = objects_crypto.wrap_content_key(kek, content)
        self.assertNotEqual(first['ciphertext'], second['ciphertext'])

    def test_wrong_kek_fails_closed(self):
        blob = objects_crypto.wrap_content_key(os.urandom(32), os.urandom(32))
        with self.assertRaises(objects_crypto.ObjectAuthenticationError):
            objects_crypto.unwrap_content_key(os.urandom(32), blob)

    def test_malformed_wrapping_is_rejected(self):
        with self.assertRaises(objects_crypto.ObjectAuthenticationError):
            objects_crypto.unwrap_content_key(os.urandom(32), {'nonce': 'x'})
        with self.assertRaises(objects_crypto.ObjectAuthenticationError):
            objects_crypto.unwrap_content_key(os.urandom(32), None)

    def test_object_keys_are_domain_separated(self):
        master = os.urandom(32)
        left = objects_crypto.object_key(master, os.urandom(16))
        right = objects_crypto.object_key(master, os.urandom(16))
        self.assertNotEqual(left, right)
        self.assertEqual(len(left), 32)
        with self.assertRaises(ValueError):
            objects_crypto.object_key(b'short', os.urandom(16))


if __name__ == '__main__':
    unittest.main()


@unittest.skipUnless(objects_crypto.available(), 'cryptography is not installed')
class ArchiveContentKeyTests(unittest.TestCase):
    """The archive content key is wrapped by the password-derived key."""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = io.os.path.join(self.tmp.name, 'archive') if False else None
        from pathlib import Path
        self.path = Path(self.tmp.name) / 'archive'
        self.password = 'correct horse battery staple'

    def _available(self):
        from hb_engine import db
        return db.encryption_available()

    def test_create_wraps_a_content_key_and_lock_forgets_it(self):
        if not self._available():
            self.skipTest('sqlcipher3 is not installed')
        from hb_engine import encryption
        encryption.create(self.path, self.password)
        try:
            descriptor = encryption.read_descriptor(self.path)
            self.assertEqual(descriptor['version'], 2)
            self.assertEqual(descriptor['objects'], encryption.OBJECT_CODEC)
            self.assertIn('wrapped_content_key', descriptor)
            self.assertNotIn(self.password,
                             (self.path / '.hb-encryption.json').read_text())
            self.assertIsNotNone(encryption.content_key(self.path))
            encryption.lock(self.path)
            self.assertIsNone(encryption.content_key(self.path))
            self.assertFalse(encryption.status(self.path)['content_key_available'])
        finally:
            encryption.lock(self.path)

    def test_unlock_restores_the_same_content_key(self):
        if not self._available():
            self.skipTest('sqlcipher3 is not installed')
        from hb_engine import encryption
        encryption.create(self.path, self.password)
        original = encryption.content_key(self.path)
        encryption.lock(self.path)
        encryption.unlock(self.path, self.password)
        try:
            self.assertEqual(encryption.content_key(self.path), original)
        finally:
            encryption.lock(self.path)

    def test_wrong_password_never_yields_a_content_key(self):
        if not self._available():
            self.skipTest('sqlcipher3 is not installed')
        from hb_engine import encryption
        encryption.create(self.path, self.password)
        encryption.lock(self.path)
        with self.assertRaises(encryption.EncryptionError):
            encryption.unlock(self.path, 'wrong password entirely')
        self.assertIsNone(encryption.content_key(self.path))

    def test_locked_archive_refuses_object_access(self):
        if not self._available():
            self.skipTest('sqlcipher3 is not installed')
        from hb_engine import encryption, objects
        encryption.create(self.path, self.password)
        encryption.lock(self.path)
        with self.assertRaises(objects.ObjectLocked):
            objects.ObjectStore(self.path)

    def test_tampered_wrapped_key_is_rejected(self):
        if not self._available():
            self.skipTest('sqlcipher3 is not installed')
        import json
        from hb_engine import encryption
        encryption.create(self.path, self.password)
        encryption.lock(self.path)
        descriptor_file = self.path / '.hb-encryption.json'
        payload = json.loads(descriptor_file.read_text())
        wrapped = bytearray(__import__('base64').b64decode(
            payload['wrapped_content_key']['ciphertext']))
        wrapped[-1] ^= 0x01
        payload['wrapped_content_key']['ciphertext'] = __import__('base64').b64encode(
            bytes(wrapped)).decode()
        descriptor_file.write_text(json.dumps(payload))
        with self.assertRaises(encryption.EncryptionError):
            encryption.unlock(self.path, self.password)


@unittest.skipUnless(objects_crypto.available(), 'cryptography is not installed')
class GracefulDegradationTests(unittest.TestCase):
    """Without cryptography an encrypted archive still works, minus objects."""

    def setUp(self):
        import tempfile
        from pathlib import Path
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'archive'
        self.password = 'another long passphrase'

    def _sqlcipher(self):
        from hb_engine import db
        return db.encryption_available()

    def test_create_without_cryptography_writes_a_version_one_descriptor(self):
        if not self._sqlcipher():
            self.skipTest('sqlcipher3 is not installed')
        from unittest import mock
        from hb_engine import encryption, objects
        with mock.patch.object(objects_crypto, 'available', return_value=False):
            encryption.create(self.path, self.password)
        try:
            descriptor = encryption.read_descriptor(self.path)
            self.assertEqual(descriptor['version'], 1)
            self.assertNotIn('wrapped_content_key', descriptor)
            status = encryption.status(self.path)
            self.assertTrue(status['encrypted'])
            self.assertFalse(status['content_key_available'])
            self.assertEqual(status['descriptor_version'], 1)
            self.assertIn('content key', status['warning'])
            with self.assertRaises(objects.ObjectLocked):
                objects.ObjectStore(self.path)
        finally:
            encryption.lock(self.path)

    def test_unlock_upgrades_a_version_one_descriptor_when_possible(self):
        if not self._sqlcipher():
            self.skipTest('sqlcipher3 is not installed')
        from unittest import mock
        from hb_engine import encryption
        with mock.patch.object(objects_crypto, 'available', return_value=False):
            encryption.create(self.path, self.password)
            encryption.lock(self.path)
        encryption.unlock(self.path, self.password)
        try:
            descriptor = encryption.read_descriptor(self.path)
            self.assertEqual(descriptor['version'], 2)
            self.assertIsNotNone(encryption.content_key(self.path))
        finally:
            encryption.lock(self.path)
