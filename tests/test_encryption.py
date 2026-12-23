# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Encrypted archive creation, unlock, locking and protected artifacts."""
import contextlib
import io
import os
import sqlite3
import stat
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from hb_engine import backup, db, encryption, migrations
from hb_engine.ipc import IPCServer, PROTOCOL_VERSION
from hb_engine.catalog import Catalog
from hb_engine.documents import import_files as import_documents
from hb_engine.dispatch import Archive
from hb_engine.intelligence import ConversationStore
from hb_engine.research import Research
from hb_engine.unified import search_unified

PASSWORD = 'correct horse battery staple'


class EncryptedArchiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / 'encrypted'
        if not db.encryption_available():
            self.skipTest('optional sqlcipher3 binding is not installed')

    def tearDown(self):
        try:
            db.clear_session_key(self.root)
        finally:
            self.tmp.cleanup()

    def test_creation_rejects_existing_destination_and_short_password(self):
        with self.assertRaises(encryption.EncryptionError):
            encryption.create(self.root, 'short')
        self.root.mkdir()
        (self.root / 'unrelated').write_text('not an archive')
        with self.assertRaises(encryption.EncryptionError):
            encryption.create(self.root, PASSWORD)

    def test_creation_unlock_lock_and_synthetic_research(self):
        result = encryption.create(self.root, PASSWORD)
        self.assertTrue(result['encrypted'])
        self.assertTrue(result['unlocked'])
        descriptor = self.root / encryption.DESCRIPTOR_NAME
        self.assertTrue(descriptor.is_file())
        self.assertEqual(stat.S_IMODE(descriptor.stat().st_mode), 0o600)
        raw_descriptor = descriptor.read_text(encoding='utf-8')
        self.assertNotIn(PASSWORD, raw_descriptor)
        for name in encryption.DATABASES:
            path = self.root / name
            self.assertTrue(db.is_encrypted_file(path), name)
            conn = sqlite3.connect(path)
            try:
                with self.assertRaises(sqlite3.DatabaseError):
                    conn.execute('SELECT count(*) FROM sqlite_master').fetchone()
            finally:
                conn.close()

        archive = Archive(self.root)
        digest = archive.ingest(
            b'From: a@example.invalid\r\nSubject: encrypted evidence\r\n'
            b'Date: Thu, 26 Nov 2026 09:00:00 +0000\r\n\r\nsecret needle')
        raw = self.root / 'raw' / (digest + '.eml')
        self.assertFalse(raw.exists(), 'no plaintext message copy may exist')
        sealed = self.root / 'raw' / (digest + '.eml.enc')
        self.assertTrue(sealed.is_file())
        self.assertNotIn(b'secret needle', sealed.read_bytes())
        self.assertIn(b'secret needle', archive.raw_store.read(digest))
        hits = search_unified(self.root, 'needle')
        self.assertEqual(hits[0]['source'], 'email')
        catalog = Catalog(self.root)
        try:
            with catalog.db:
                catalog.add_file('doc-hash', 'document', 'note.txt',
                                 '/tmp/note.txt', 1, '2026-11-28')
                catalog.add_record(
                    'doc1', 'document', 'note.txt', 'document', None,
                    '2026-11-28T00:00:00+00:00', 'second', 'secret document evidence',
                    '{}', 'doc-hash', '2026-11-28')
        finally:
            catalog.close()
        self.assertEqual(search_unified(self.root, 'secret', sources=('document',))[0]['id'],
                         'doc1')
        external = Path(self.tmp.name) / 'external.txt'
        external.write_text('external document stays plaintext', encoding='utf-8')
        before = external.read_bytes()
        imported = import_documents([str(external)], self.root)
        self.assertEqual(imported['records_imported'], 1)
        self.assertEqual(external.read_bytes(), before)
        self.assertFalse((self.root / 'external.txt').exists())
        self.assertEqual(search_unified(self.root, 'external', sources=('document',))[0]['source'],
                         'document')
        research = Research(archive)
        try:
            research.workspace('Synthetic', 'encrypted test workspace')
        finally:
            research.close()
        conversation = ConversationStore(self.root)
        try:
            saved = conversation.create('Synthetic', 'Encrypted conversation')
            conversation.append(saved['id'], 'user', 'What is documented?')
        finally:
            conversation.close()
        self.assertEqual(migrations.apply(archive.db, 'archive')['applied'], [])
        conn = db.connect(self.root / 'archive.sqlite3')
        try:
            self.assertEqual(conn.execute('PRAGMA temp_store').fetchone()[0], 2)
            self.assertEqual(conn.execute('PRAGMA secure_delete').fetchone()[0], 1)
        finally:
            conn.close()
        archive.db.close()

        snapshot_result = backup.backup(self.root, self.root.parent / 'snapshot')
        self.assertTrue(snapshot_result['encrypted'])
        self.assertIn('not encrypted', snapshot_result['warning'])

        locked = encryption.lock(self.root)
        self.assertFalse(locked['unlocked'])
        with self.assertRaises(Exception):
            Archive(self.root)
        with self.assertRaises(encryption.EncryptionError):
            encryption.unlock(self.root, 'wrong password')
        unlocked = encryption.unlock(self.root, PASSWORD)
        self.assertTrue(unlocked['unlocked'])
        self.assertEqual(search_unified(self.root, 'needle')[0]['source'], 'email')
        conversation = ConversationStore(self.root)
        try:
            self.assertEqual(conversation.list('Synthetic')[0]['turns'], 1)
        finally:
            conversation.close()
        self.assertTrue(encryption.lock(self.root)['unlocked'] is False)

    def test_cli_creation_and_password_prompt_unlock(self):
        from hb_engine import dispatch as dispatch_module
        output = io.StringIO()
        with mock.patch('getpass.getpass', side_effect=[PASSWORD, PASSWORD]), \
             contextlib.redirect_stdout(output):
            self.assertEqual(dispatch_module.main(
                ['--archive', str(self.root), 'init-encrypted']), 0)
        self.assertTrue((self.root / 'archive.sqlite3').is_file())
        encryption.lock(self.root)
        with mock.patch('getpass.getpass', side_effect=[PASSWORD]), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(dispatch_module.main(
                ['--archive', str(self.root), 'search', 'needle']), 0)
        encryption.lock(self.root)
        error = io.StringIO()
        with mock.patch('getpass.getpass', side_effect=['wrong password']), \
             contextlib.redirect_stdout(io.StringIO()), \
             contextlib.redirect_stderr(error):
            self.assertEqual(dispatch_module.main(
                ['--archive', str(self.root), 'search', 'needle']), 1)
        self.assertIn('incorrect password', error.getvalue())

    def test_encrypted_backup_and_restore_keep_databases_encrypted(self):
        encryption.create(self.root, PASSWORD)
        archive = Archive(self.root)
        archive.ingest(b'From: a@example.invalid\r\nSubject: backup evidence\r\n'
                       b'Date: Thu, 26 Nov 2026 09:00:00 +0000\r\n\r\nbackupneedle')
        archive.db.close()
        snapshot = Path(self.tmp.name) / 'snapshot'
        result = backup.backup(self.root, snapshot)
        self.assertTrue(result['encrypted'])
        self.assertTrue(result['verified'])
        self.assertIn('not encrypted', result['warning'])
        self.assertTrue((snapshot / encryption.DESCRIPTOR_NAME).is_file())
        for name in encryption.DATABASES:
            self.assertTrue(db.is_encrypted_file(snapshot / name), name)
        with self.assertRaisesRegex(ValueError, 'unlocked'):
            backup.validate_snapshot(snapshot)
        key = db.session_key(self.root)
        self.assertTrue(backup.validate_snapshot(snapshot, key=key)['verified'])
        with self.assertRaises(Exception):
            backup.validate_snapshot(snapshot, key=os.urandom(db.KEY_BYTES))
        restored = Path(self.tmp.name) / 'restored'
        encryption.lock(self.root)
        with self.assertRaises(ValueError):
            backup.backup(self.root, Path(self.tmp.name) / 'locked-backup')
        encryption.unlock(self.root, PASSWORD)
        with self.assertRaises(Exception):
            backup.restore(snapshot, Path(self.tmp.name) / 'wrong-key-restore',
                           key=os.urandom(db.KEY_BYTES))
        restored_result = backup.restore(snapshot, restored, key=key)
        self.assertTrue(restored_result['encrypted'])
        for name in encryption.DATABASES:
            self.assertTrue(db.is_encrypted_file(restored / name), name)
        encryption.unlock(restored, PASSWORD)
        self.assertTrue(search_unified(restored, 'backupneedle'))
        encryption.lock(restored)
        encryption.lock(self.root)

    def test_interrupted_encrypted_backup_leaves_no_snapshot(self):
        encryption.create(self.root, PASSWORD)
        archive = Archive(self.root)
        archive.ingest(b'From: a@example.invalid\r\nSubject: interrupted backup\r\n'
                       b'Date: Thu, 26 Nov 2026 09:00:00 +0000\r\n\r\ninterruptneedle')
        archive.db.close()
        snapshot = Path(self.tmp.name) / 'interrupted'
        with mock.patch.object(backup, 'copydb', side_effect=OSError('synthetic interruption')):
            with self.assertRaises(OSError):
                backup.backup(self.root, snapshot)
        self.assertFalse(snapshot.exists())
        self.assertFalse(list(snapshot.parent.glob('.hb-backup-*')))

    def test_ipc_unlock_and_explicit_lock(self):
        encryption.create(self.root, PASSWORD)
        encryption.lock(self.root)
        server = IPCServer(self.root, out=io.StringIO())
        def request(method, **params):
            return server.handle({'protocol_version': PROTOCOL_VERSION,
                                  'request_id': '1', 'method': method,
                                  'params': params})
        self.assertEqual(request('encryption_status')['result']['encrypted'], True)
        self.assertEqual(request('encryption_status')['result']['unlocked'], False)
        self.assertIn('error', request('stats'))
        self.assertEqual(request('encryption_unlock', password='wrong')
                         ['error']['code'], 'UNLOCK_FAILED')
        self.assertTrue(request('encryption_unlock', password=PASSWORD)
                        ['result']['unlocked'])
        self.assertEqual(request('encryption_status')['result']['unlocked'], True)
        self.assertIn('archive', request('stats')['result'])
        self.assertEqual(request('encryption_lock')['result']['unlocked'], False)
        self.assertEqual(request('encryption_status')['result']['unlocked'], False)

    def test_database_copy_and_journal_do_not_expose_plaintext(self):
        encryption.create(self.root, PASSWORD)
        copy = Path(self.tmp.name) / 'copy.sqlite3'
        copy.write_bytes((self.root / 'archive.sqlite3').read_bytes())
        conn = sqlite3.connect(copy)
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute('SELECT count(*) FROM sqlite_master').fetchone()
        finally:
            conn.close()
        conn = db.connect(self.root / 'archive.sqlite3')
        try:
            conn.execute('CREATE TABLE journal_probe(body TEXT)')
            marker = 'JOURNALPLAINTEXTMARKER'
            conn.execute('BEGIN')
            conn.execute('INSERT INTO journal_probe VALUES (?)', (marker,))
            journals = list(self.root.glob('*journal*'))
            self.assertTrue(journals)
            for journal in journals:
                self.assertNotIn(marker.encode('utf-8'), journal.read_bytes())
            conn.rollback()
        finally:
            conn.close()


if __name__ == '__main__':
    unittest.main()


class PasswordRotationTests(unittest.TestCase):
    """Password changes rekey the databases and rewrap the content key."""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        from pathlib import Path
        self.root = Path(self.tmp.name) / 'archive'
        self.old = 'first long passphrase'
        self.new = 'second long passphrase'

    def _sqlcipher(self):
        from hb_engine import db
        return db.encryption_available()

    def _create(self):
        if not self._sqlcipher():
            self.skipTest('sqlcipher3 is not installed')
        from hb_engine import encryption
        encryption.create(self.root, self.old)
        encryption.lock(self.root)

    def test_rotation_swaps_the_password_and_keeps_the_content_key(self):
        self._create()
        from hb_engine import encryption
        encryption.unlock(self.root, self.old)
        try:
            before = encryption.content_key(self.root)
        finally:
            encryption.lock(self.root)
        encryption.unlock(self.root, self.old)
        encryption.lock(self.root)
        status = encryption.change_password(self.root, self.old, self.new)
        try:
            self.assertTrue(status['encrypted'])
            self.assertTrue(status['content_key_available'])
            self.assertEqual(encryption.content_key(self.root), before)
        finally:
            encryption.lock(self.root)
        with self.assertRaises(encryption.EncryptionError):
            encryption.unlock(self.root, self.old)
        encryption.unlock(self.root, self.new)
        try:
            self.assertEqual(encryption.content_key(self.root), before)
        finally:
            encryption.lock(self.root)

    def test_preserved_objects_survive_a_password_change(self):
        self._create()
        import os
        from hb_engine import encryption, objects
        encryption.unlock(self.root, self.old)
        try:
            store = objects.ObjectStore(self.root)
            try:
                payload = b'sealed before the rotation'
                result = store.put_bytes(payload, name='note.txt', kind='document')
                object_id = result['object_id']
            finally:
                store.close()
            encryption.lock(self.root)
            encryption.change_password(self.root, self.old, self.new)
            encryption.lock(self.root)
            encryption.unlock(self.root, self.new)
            store = objects.ObjectStore(self.root)
            try:
                self.assertEqual(store.read_bytes(object_id), payload)
            finally:
                store.close()
        finally:
            encryption.lock(self.root)

    def test_descriptor_write_failure_rolls_back_all_keys(self):
        self._create()
        from hb_engine import encryption
        before = encryption.descriptor_path(self.root).read_bytes()
        with mock.patch.object(encryption, '_rewrite_descriptor', side_effect=OSError('disk full')):
            with self.assertRaisesRegex(encryption.EncryptionError, 'rollback verified'):
                encryption.change_password(self.root, self.old, self.new)
        self.assertEqual(encryption.descriptor_path(self.root).read_bytes(), before)
        encryption.unlock(self.root, self.old)
        encryption.lock(self.root)
        with self.assertRaises(encryption.EncryptionError):
            encryption.unlock(self.root, self.new)

    def test_descriptor_post_replace_error_keeps_matching_new_keys(self):
        self._create()
        from hb_engine import encryption
        original = encryption._rewrite_descriptor
        def replace_then_fail(root, descriptor):
            original(root, descriptor)
            raise OSError('directory sync failure')
        with mock.patch.object(encryption, '_rewrite_descriptor', side_effect=replace_then_fail):
            with self.assertRaisesRegex(encryption.EncryptionError, 'new password opens all databases'):
                encryption.change_password(self.root, self.old, self.new)
        encryption.unlock(self.root, self.new)
        encryption.lock(self.root)
        with self.assertRaises(encryption.EncryptionError):
            encryption.unlock(self.root, self.old)

    def test_rekey_call_raising_after_change_is_rolled_back(self):
        self._create()
        from hb_engine import encryption
        original = encryption._rekey_database
        calls = 0
        def rekey_then_fail(path, old_key, new_key):
            nonlocal calls
            calls += 1
            original(path, old_key, new_key)
            if calls == 1:
                raise OSError('after first rekey')
        with mock.patch.object(encryption, '_rekey_database', side_effect=rekey_then_fail):
            with self.assertRaisesRegex(encryption.EncryptionError, 'rollback verified'):
                encryption.change_password(self.root, self.old, self.new)
        encryption.unlock(self.root, self.old)
        encryption.lock(self.root)

    def test_rollback_failure_is_reported_without_false_success(self):
        self._create()
        from hb_engine import encryption
        original = encryption._rekey_database
        calls = 0
        def fail_second_and_rollback(path, old_key, new_key):
            nonlocal calls
            calls += 1
            if calls > 1:
                raise OSError('simulated rekey and rollback failure')
            original(path, old_key, new_key)
        with mock.patch.object(encryption, '_rekey_database', side_effect=fail_second_and_rollback):
            with self.assertRaisesRegex(encryption.EncryptionError, 'rollback could not be verified'):
                encryption.change_password(self.root, self.old, self.new)
        self.assertFalse(encryption.status(self.root)['unlocked'])

    def _kill_rotation(self, boundary):
        import subprocess
        import sys
        script = """
import os, sys
from hb_engine import encryption
root, old, new, boundary = sys.argv[1:]
if boundary == 'database':
    original = encryption._rekey_database
    def interrupt(*args):
        original(*args)
        os._exit(77)
    encryption._rekey_database = interrupt
elif boundary == 'descriptor':
    original = encryption._rewrite_descriptor
    def interrupt(*args):
        original(*args)
        os._exit(77)
    encryption._rewrite_descriptor = interrupt
encryption.change_password(root, old, new)
"""
        result = subprocess.run([sys.executable, '-c', script, str(self.root),
                                 self.old, self.new, boundary], timeout=30,
                                capture_output=True)
        self.assertEqual(result.returncode, 77, result.stderr.decode(errors='replace'))
        self.assertTrue((self.root / encryption.ROTATION_PENDING).is_dir())

    def test_hard_exit_after_first_database_recovers_old_password(self):
        self._create()
        encryption.unlock(self.root, self.old)
        archive = Archive(self.root)
        digest = archive.ingest(b'From: a@example.invalid\r\nSubject: crash evidence\r\n\r\nrecoveryneedle')
        archive.db.close()
        encryption.lock(self.root)
        self._kill_rotation('database')
        with self.assertRaises(encryption.EncryptionError):
            encryption.unlock(self.root, self.new)
        self.assertTrue((self.root / encryption.ROTATION_PENDING).is_dir())
        encryption.unlock(self.root, self.old)
        archive = Archive(self.root)
        try:
            self.assertIn(b'recoveryneedle', archive.raw_store.read(digest))
        finally:
            archive.db.close()
        encryption.lock(self.root)
        self.assertFalse((self.root / encryption.ROTATION_PENDING).exists())
        with self.assertRaises(encryption.EncryptionError):
            encryption.unlock(self.root, self.new)

    def test_hard_exit_after_descriptor_publication_keeps_new_password(self):
        self._create()
        self._kill_rotation('descriptor')
        with self.assertRaises(encryption.EncryptionError):
            encryption.unlock(self.root, self.old)
        encryption.unlock(self.root, self.new)
        encryption.lock(self.root)
        self.assertFalse((self.root / encryption.ROTATION_PENDING).exists())

    def test_snapshot_disk_full_leaves_old_archive_untouched(self):
        import errno
        self._create()
        with mock.patch.object(backup, 'copydb', side_effect=OSError(errno.ENOSPC, 'synthetic full disk')):
            with self.assertRaises(OSError):
                encryption.change_password(self.root, self.old, self.new)
        encryption.unlock(self.root, self.old)
        encryption.lock(self.root)
        self.assertFalse((self.root / encryption.ROTATION_PENDING).exists())

    def test_corrupt_snapshot_refuses_recovery_and_preserves_checkpoint(self):
        self._create()
        self._kill_rotation('database')
        pending = self.root / encryption.ROTATION_PENDING
        snapshot = pending / 'archive.sqlite3'
        with snapshot.open('ab') as handle:
            handle.write(b'synthetic corruption')
        with self.assertRaisesRegex(encryption.EncryptionError, 'invalid rotation recovery snapshot'):
            encryption.unlock(self.root, self.old)
        self.assertTrue(pending.is_dir())
        self.assertFalse(encryption.status(self.root)['unlocked'])

    def test_wrong_old_password_changes_nothing(self):
        self._create()
        from hb_engine import encryption
        with self.assertRaises(encryption.EncryptionError):
            encryption.change_password(self.root, 'not the password', self.new)
        encryption.unlock(self.root, self.old)
        encryption.lock(self.root)

    def test_short_new_password_is_refused(self):
        self._create()
        from hb_engine import encryption
        with self.assertRaises(encryption.EncryptionError):
            encryption.change_password(self.root, self.old, 'short')
        encryption.unlock(self.root, self.old)
        encryption.lock(self.root)

    def test_reusing_the_same_password_is_refused(self):
        self._create()
        from hb_engine import encryption
        with self.assertRaises(encryption.EncryptionError):
            encryption.change_password(self.root, self.old, self.old)
