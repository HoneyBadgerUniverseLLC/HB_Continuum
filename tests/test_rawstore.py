# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""The archive's own copy of each message, plain or sealed."""
import hashlib
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from hb_engine import objects_crypto, rawstore
from hb_engine.dispatch import Archive


def message(subject='Subject', body='Body text', message_id='m@example.invalid'):
    return (f'From: a@example.invalid\r\nSubject: {subject}\r\n'
            f'Date: Tue, 14 Mar 2023 09:15:00 +0000\r\n'
            f'Message-ID: <{message_id}>\r\n\r\n{body}').encode()


def sqlcipher():
    from hb_engine import db
    return db.encryption_available()


class PlainRawStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'archive'
        self.archive = Archive(self.root)

    def tearDown(self):
        self.archive.db.close()

    def test_plaintext_archive_keeps_the_eml_layout(self):
        digest = self.archive.ingest(message('Plain lay-out'))
        path = self.root / 'raw' / f'{digest}.eml'
        self.assertTrue(path.is_file())
        self.assertEqual(path.read_bytes(), message('Plain lay-out'))
        self.assertTrue(self.archive.raw_store.verify(digest))

    def test_reader_exposes_bytes_and_handles_missing(self):
        digest = self.archive.ingest(message('Reader'))
        store = self.archive.raw_store
        self.assertEqual(store.read(digest), message('Reader'))
        self.assertEqual(hashlib.sha256(store.read(digest)).hexdigest(), digest)
        self.assertIsNone(store.read_if_present('0' * 64))
        self.assertFalse(store.exists('0' * 64))

    def test_digests_enumerates_stored_messages(self):
        first = self.archive.ingest(message('One', message_id='m1@example.invalid'))
        second = self.archive.ingest(message('Two', message_id='m2@example.invalid'))
        self.assertEqual(sorted(self.archive.raw_store.digests()), sorted([first, second]))

    def test_unsafe_hash_is_rejected(self):
        store = self.archive.raw_store
        for value in ('../../etc/passwd', 'short', 'z' * 64):
            with self.assertRaises(rawstore.RawStoreError):
                store.path(value)


@unittest.skipUnless(sqlcipher(), 'sqlcipher3 is not installed')
class SealedRawStoreTests(unittest.TestCase):
    def setUp(self):
        from hb_engine import encryption
        if not objects_crypto.available():
            self.skipTest('cryptography is not installed')
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'archive'
        self.password = 'a long enough passphrase'
        encryption.create(self.root, self.password)
        self.archive = Archive(self.root)

    def tearDown(self):
        from hb_engine import encryption
        self.archive.db.close()
        encryption.lock(self.root)

    def test_encrypted_archive_writes_only_sealed_copies(self):
        digest = self.archive.ingest(message('Sealed', 'SECRET-BODY-TEXT'))
        self.assertFalse((self.root / 'raw' / f'{digest}.eml').exists())
        sealed = self.root / 'raw' / f'{digest}.eml.enc'
        self.assertTrue(sealed.is_file())
        self.assertNotIn(b'SECRET-BODY-TEXT', sealed.read_bytes())
        self.assertIn(b'SECRET-BODY-TEXT', self.archive.raw_store.read(digest))
        self.assertTrue(self.archive.raw_store.verify(digest))

    def test_no_message_plaintext_anywhere_in_the_archive(self):
        self.archive.ingest(message('Scan me', 'SECRET-MESSAGE-MARKER'))
        for path in self.root.rglob('*'):
            if not path.is_file():
                continue
            self.assertNotIn(b'SECRET-MESSAGE-MARKER', path.read_bytes(),
                             f'plaintext found in {path}')

    def test_swapped_ciphertext_fails_authentication(self):
        first = self.archive.ingest(message('One', message_id='m1@example.invalid'))
        second = self.archive.ingest(message('Two', message_id='m2@example.invalid'))
        shutil.copyfile(self.root / 'raw' / f'{second}.eml.enc',
                        self.root / 'raw' / f'{first}.eml.enc')
        with self.assertRaises(Exception):
            self.archive.raw_store.read(first)
        self.assertFalse(self.archive.raw_store.verify(first))

    def test_truncated_ciphertext_is_detected(self):
        digest = self.archive.ingest(message('Cut'))
        sealed = self.root / 'raw' / f'{digest}.eml.enc'
        sealed.write_bytes(sealed.read_bytes()[:-20])
        self.assertFalse(self.archive.raw_store.verify(digest))
        with self.assertRaises(Exception):
            self.archive.raw_store.read(digest)

    def test_locked_archive_refuses_message_access(self):
        from hb_engine import encryption
        digest = self.archive.ingest(message('Locked'))
        encryption.lock(self.root)
        with self.assertRaises(rawstore.RawStoreLocked):
            rawstore.RawStore(self.root)
        encryption.unlock(self.root, self.password)
        self.assertEqual(self.archive.raw_store.read(digest), message('Locked'))

    def test_export_after_losing_every_external_source(self):
        digest = self.archive.ingest(message('Portable', 'kept in the archive'))
        destination = Path(self.tmp.name) / 'out'
        self.archive.export([digest], destination)
        exported = (destination / f'{digest}.eml').read_bytes()
        self.assertEqual(exported, message('Portable', 'kept in the archive'))
        self.assertEqual(hashlib.sha256(exported).hexdigest(), digest)
        manifest = json.loads((destination / 'manifest.json').read_text(encoding='utf-8'))
        self.assertEqual(len(manifest), 1)
        self.assertEqual(manifest[0]['sha256'], digest)
        self.assertEqual(manifest[0]['file'], f'{digest}.eml')

    def test_verify_reports_nothing_bad_for_a_sealed_archive(self):
        self.archive.ingest(message('Verified'))
        self.assertEqual(self.archive.verify(), [])

    def test_ipc_verify_authenticates_encrypted_messages(self):
        from hb_engine.ipc import _verify
        digest = self.archive.ingest(message('IPC verification'))
        self.assertEqual(_verify(self.root), {'checked': 1, 'bad': []})
        sealed = self.root / 'raw' / f'{digest}.eml.enc'
        sealed.write_bytes(sealed.read_bytes()[:-20])
        self.assertEqual(_verify(self.root), {'checked': 1, 'bad': [digest]})
        self.assertEqual(self.archive.verify(), [digest])

    def test_backup_refuses_corrupt_ciphertext_and_rehashed_snapshot(self):
        from hb_engine import backup, db
        digest = self.archive.ingest(message('Backup corruption'))
        snapshot = Path(self.tmp.name) / 'snapshot'
        backup.backup(self.root, snapshot)
        sealed = self.root / 'raw' / f'{digest}.eml.enc'
        original = sealed.read_bytes()
        sealed.write_bytes(original[:-20])
        refused = Path(self.tmp.name) / 'refused'
        with self.assertRaisesRegex(ValueError, 'authentication'):
            backup.backup(self.root, refused)
        self.assertFalse(refused.exists())
        copied = snapshot / 'raw' / sealed.name
        copied.write_bytes(original + b'extra')
        manifest_path = snapshot / backup.MANIFEST
        manifest = json.loads(manifest_path.read_text())
        manifest['files']['raw/' + sealed.name] = backup.digest(copied)
        manifest_path.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, 'authentication'):
            backup.validate_snapshot(snapshot, key=db.session_key(self.root))
        restored = Path(self.tmp.name) / 'restored'
        with self.assertRaisesRegex(ValueError, 'authentication'):
            backup.restore(snapshot, restored, key=db.session_key(self.root))
        self.assertFalse(restored.exists())

    def test_backup_carries_sealed_copies_and_validates(self):
        from hb_engine import backup
        digest = self.archive.ingest(message('Backed up'))
        snapshot = Path(self.tmp.name) / 'snapshot'
        result = backup.backup(self.root, snapshot)
        self.assertTrue(result['encrypted'])
        self.assertTrue((snapshot / 'raw' / f'{digest}.eml.enc').is_file())
        self.assertFalse((snapshot / 'raw' / f'{digest}.eml').exists())
        for path in snapshot.rglob('*'):
            if path.is_file():
                self.assertNotIn(b'Backed up', path.read_bytes())


class SelfContainedTests(unittest.TestCase):
    """A plaintext archive still needs nothing from outside after ingestion."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'archive'
        self.sources = Path(self.tmp.name) / 'sources'
        self.sources.mkdir()
        self.archive = Archive(self.root)

    def tearDown(self):
        self.archive.db.close()

    def test_archive_is_readable_after_the_source_eml_is_gone(self):
        path = self.sources / 'incoming.eml'
        path.write_bytes(message('From disk'))
        digest = self.archive.ingest(path.read_bytes())
        path.unlink()
        self.assertEqual(self.archive.raw_store.read(digest), message('From disk'))
        self.assertTrue(self.archive.raw_store.verify(digest))

    def test_moving_the_archive_does_not_break_message_access(self):
        digest = self.archive.ingest(message('Moved'))
        self.archive.db.close()
        moved = Path(self.tmp.name) / 'moved-archive'
        os.replace(self.root, moved)
        archive = Archive(moved)
        try:
            self.assertEqual(archive.raw_store.read(digest), message('Moved'))
        finally:
            archive.db.close()
        self.archive = Archive(self.root)


if __name__ == '__main__':
    unittest.main()
