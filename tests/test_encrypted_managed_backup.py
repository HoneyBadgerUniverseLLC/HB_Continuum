# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Release gate for SQLCipher backups containing sealed managed objects."""
import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from hb_engine import backup, db, encryption, objects, objects_crypto
from hb_engine.dispatch import Archive
from hb_engine.unified import search_unified


class EncryptedManagedBackupTests(unittest.TestCase):
    PASSWORD = 'synthetic release qualification passphrase'
    PAYLOAD = b'SYNTHETIC-SEALED-MANAGED-OBJECT\x00\xff' * 4096

    def setUp(self):
        if not (db.encryption_available() and objects_crypto.available()):
            self.skipTest('SQLCipher and cryptography bindings are required')
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / 'source'
        encryption.create(self.root, self.PASSWORD)
        self.addCleanup(encryption.lock, self.root)
        self.key = db.session_key(self.root)
        self.assertIsNotNone(self.key)

        archive = Archive(self.root)
        try:
            self.message = archive.ingest(
                b'From: test@example.invalid\r\nSubject: synthetic restore oracle\r\n'
                b'Date: Thu, 26 Nov 2026 09:00:00 +0000\r\n\r\nrestoreoracle')
        finally:
            archive.db.close()
        store = objects.ObjectStore(self.root)
        try:
            result = store.put_bytes(self.PAYLOAD, name='first.bin',
                                     kind='document', mime='application/octet-stream')
            self.object_id = result['object_id']
            alias = store.put_bytes(self.PAYLOAD, name='second.bin',
                                    kind='document', mime='application/octet-stream')
            self.assertEqual(alias['object_id'], self.object_id)
            self.assertTrue(alias['deduplicated'])
            self.assertEqual(result['content_hash'],
                             hashlib.sha256(self.PAYLOAD).hexdigest())
            self.rel = store.path_for(self.object_id).relative_to(self.root)
            self.ciphertext = (self.root / self.rel).read_bytes()
            self.assertNotIn(self.PAYLOAD[:32], self.ciphertext)
        finally:
            store.close()
        self.snapshot = self.base / 'snapshot'
        result = backup.backup(self.root, self.snapshot)
        self.assertTrue(result['verified'])
        self.assertTrue(result['encrypted'])
        self.assertEqual((self.snapshot / self.rel).read_bytes(), self.ciphertext)

    def test_restore_preserves_sealed_bytes_catalog_aliases_and_raw_message(self):
        self.assertTrue(backup.validate_snapshot(self.snapshot, key=self.key)['verified'])
        encryption.lock(self.root)
        restored = self.base / 'restored'
        result = backup.restore(self.snapshot, restored, key=self.key)
        self.assertTrue(result['verified'])
        self.assertTrue(result['encrypted'])
        self.assertEqual((restored / self.rel).read_bytes(), self.ciphertext)
        for name in encryption.DATABASES:
            self.assertTrue(db.is_encrypted_file(restored / name), name)
        encryption.unlock(restored, self.PASSWORD)
        try:
            store = objects.ObjectStore(restored)
            try:
                self.assertEqual(store.read_bytes(self.object_id), self.PAYLOAD)
                self.assertEqual(sorted(ref['original_name']
                                        for ref in store.references(self.object_id)),
                                 ['first.bin', 'second.bin'])
                self.assertTrue(store.verify(self.object_id)['ok'])
            finally:
                store.close()
            archive = Archive(restored)
            try:
                self.assertIn(b'restoreoracle', archive.raw_store.read(self.message))
            finally:
                archive.db.close()
            self.assertTrue(search_unified(restored, 'restoreoracle'))
        finally:
            encryption.lock(restored)

    def test_missing_blob_is_rejected_even_with_rewritten_file_manifest(self):
        broken = self.base / 'missing-object'
        shutil.copytree(self.snapshot, broken)
        (broken / self.rel).unlink()
        manifest_path = broken / backup.MANIFEST
        manifest = json.loads(manifest_path.read_text())
        manifest['files'].pop(self.rel.as_posix())
        manifest_path.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, 'Managed object missing'):
            backup.validate_snapshot(broken, key=self.key)
        target = self.base / 'must-not-publish-missing'
        with self.assertRaisesRegex(ValueError, 'Managed object missing'):
            backup.restore(broken, target, key=self.key)
        self.assertFalse(target.exists())

    def test_tampered_ciphertext_is_rejected_even_with_matching_file_hash(self):
        broken = self.base / 'tampered-object'
        shutil.copytree(self.snapshot, broken)
        blob = broken / self.rel
        altered = bytearray(blob.read_bytes())
        altered[len(altered) // 2] ^= 1
        blob.write_bytes(altered)
        manifest_path = broken / backup.MANIFEST
        manifest = json.loads(manifest_path.read_text())
        manifest['files'][self.rel.as_posix()] = backup.digest(blob)
        manifest_path.write_text(json.dumps(manifest))
        with self.assertRaises(objects_crypto.ObjectAuthenticationError):
            backup.validate_snapshot(broken, key=self.key)
        target = self.base / 'must-not-publish-tampered'
        with self.assertRaises(objects_crypto.ObjectAuthenticationError):
            backup.restore(broken, target, key=self.key)
        self.assertFalse(target.exists())
        self.assertTrue(backup.validate_snapshot(self.snapshot, key=self.key)['verified'])


if __name__ == '__main__':
    unittest.main()
