# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Managed object repository: preservation, deduplication and integrity."""
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path

from hb_engine import objects
from hb_engine.objects_crypto import available as crypto_available


def make_archive(tmp):
    root = Path(tmp) / 'archive'
    root.mkdir(parents=True)
    return root


class ObjectStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = make_archive(self.tmp.name)
        self.sources = self.base / 'sources'
        self.sources.mkdir()
        self.store = objects.ObjectStore(self.root)

    def tearDown(self):
        self.store.close()

    def source(self, name, data):
        path = self.sources / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    # ---------------------------------------------------------- preservation
    def test_put_path_stores_an_exact_copy(self):
        payload = b'Bullion receipt, scanned\n'
        path = self.source('receipt.txt', payload)
        result = self.store.put_path(path, kind='document', origin='documents')
        self.assertFalse(result['deduplicated'])
        self.assertEqual(result['size'], len(payload))
        self.assertEqual(result['content_hash'], hashlib.sha256(payload).hexdigest())
        self.assertEqual(self.store.read_bytes(result['object_id']), payload)
        self.assertEqual(path.read_bytes(), payload, 'the source must not be altered')

    def test_identical_files_are_stored_once_and_both_associations_kept(self):
        payload = b'duplicate bytes' * 100
        first = self.store.put_path(self.source('a.txt', payload), kind='document')
        second = self.store.put_path(self.source('b.txt', payload), kind='document')
        self.assertTrue(second['deduplicated'])
        self.assertEqual(first['object_id'], second['object_id'])
        self.assertEqual(self.store.db.execute(
            'SELECT count(*) FROM objects').fetchone()[0], 1)
        names = sorted(item['original_name'] for item in
                       self.store.references(first['object_id']))
        self.assertEqual(names, ['a.txt', 'b.txt'])
        self.assertEqual(self.store.status()['objects'], 1)
        self.assertEqual(self.store.status()['associations'], 2)

    def test_put_bytes_preserves_in_memory_content(self):
        result = self.store.put_bytes(b'attachment payload', name='note.txt',
                                      kind='attachment', mime='text/plain')
        self.assertEqual(self.store.read_bytes(result['object_id']), b'attachment payload')
        self.assertEqual(result['mime'], 'text/plain')

    def test_original_metadata_and_provenance_are_recorded(self):
        path = self.source('history/export.json', b'{"a": 1}')
        result = self.store.put_path(
            path, kind='export', origin='facebook', source_type='facebook',
            record_id='rec-1', metadata={'account': 'alice', 'folder': 'INBOX'})
        stored = self.store.references(result['object_id'])[0]
        self.assertEqual(stored['original_name'], 'export.json')
        self.assertEqual(stored['original_path'], str(path))
        self.assertEqual(stored['kind'], 'export')
        self.assertEqual(stored['origin'], 'facebook')
        self.assertEqual(stored['record_id'], 'rec-1')
        row = self.store.db.execute(
            'SELECT metadata_json FROM object_sources WHERE id=?',
            (stored['id'],)).fetchone()
        self.assertEqual(json.loads(row[0])['account'], 'alice')

    def test_object_ids_are_archive_relative_and_not_the_source_path(self):
        path = self.source('deep/nested/dir/file.bin', b'x' * 32)
        result = self.store.put_path(path)
        self.assertNotIn('deep', result['object_id'])
        self.assertNotIn(str(self.sources), self.store.path_for(result['object_id']).as_posix())
        self.assertEqual(len(result['object_id']), 64)

    def test_moving_the_archive_preserves_every_reference(self):
        payload = b'portable object'
        result = self.store.put_path(self.source('portable.txt', payload))
        self.store.close()
        moved = self.base / 'moved-archive'
        os.replace(self.root, moved)
        store = objects.ObjectStore(moved)
        try:
            self.assertEqual(store.read_bytes(result['object_id']), payload)
            self.assertTrue(store.verify(result['object_id'])['ok'])
        finally:
            store.close()
        self.sources.joinpath('portable.txt').unlink()
        store = objects.ObjectStore(moved)
        try:
            self.assertEqual(store.read_bytes(result['object_id']), payload)
        finally:
            store.close()
        self.store = objects.ObjectStore(self.root)

    # ------------------------------------------------------------- streaming
    def test_large_file_streams_in_bounded_chunks(self):
        payload = os.urandom(3 * 1024 * 1024 + 17)
        path = self.source('large.bin', payload)
        sizes = []
        result = self.store.put_path(
            path, kind='media', chunk_size=64 * 1024,
            progress=lambda written: sizes.append(written))
        self.assertEqual(result['size'], len(payload))
        self.assertGreater(len(sizes), 10)
        self.assertLessEqual(max(sizes), len(payload))
        digest = hashlib.sha256()
        with self.store.open(result['object_id']) as handle:
            while True:
                chunk = handle.read(4096)
                if not chunk:
                    break
                digest.update(chunk)
        self.assertEqual(digest.hexdigest(), result['content_hash'])

    def test_cancelled_ingestion_leaves_nothing_behind(self):
        path = self.source('cancel.bin', os.urandom(2 * 1024 * 1024))

        class CancelAfter:
            def __init__(self):
                self.calls = 0

            def is_set(self):
                self.calls += 1
                return self.calls > 1

        with self.assertRaises(objects.ObjectError):
            self.store.put_path(path, chunk_size=64 * 1024,
                                cancel_event=CancelAfter())
        self.assertEqual(self.store.db.execute(
            'SELECT count(*) FROM objects').fetchone()[0], 0)
        self.assertEqual(list(self.store.staging.iterdir()), [])

    def test_interrupted_write_is_recovered(self):
        leftover = self.store.staging / '.part-deadbeef'
        leftover.write_bytes(b'half written')
        report = self.store.recover()
        self.assertIn(str(leftover), report['staging_removed'])
        self.assertFalse(leftover.exists())
        dry = self.store.recover(dry_run=True)
        self.assertEqual(dry['staging_removed'], [])

    def test_size_and_space_limits_are_enforced(self):
        path = self.source('big.bin', b'x' * 200)
        with self.assertRaises(objects.ObjectError):
            self.store.put_path(path, max_bytes=100)
        result = self.store.put_path(path)
        self.assertGreater(result['size'], 0)

    # ----------------------------------------------------------------- safety
    def test_symlinks_are_refused(self):
        target = self.source('real.txt', b'content')
        link = self.sources / 'link.txt'
        link.symlink_to(target)
        with self.assertRaises(objects.UnsafeSource):
            self.store.put_path(link)

    def test_the_managed_store_cannot_preserve_itself(self):
        stored = self.store.put_path(self.source('self.txt', b'content'))
        blob = self.store.path_for(stored['object_id'])
        with self.assertRaises(objects.UnsafeSource):
            self.store.put_path(blob)

    def test_archive_databases_are_never_preserved_as_objects(self):
        database = self.root / 'catalog.sqlite3'
        self.assertTrue(database.is_file())
        with self.assertRaises(objects.UnsafeSource):
            self.store.put_path(database)

    def test_a_file_kept_inside_the_archive_folder_can_still_be_preserved(self):
        inside = self.root / 'imports'
        inside.mkdir()
        document = inside / 'note.txt'
        document.write_bytes(b'kept inside the archive folder')
        result = self.store.put_path(document)
        self.assertEqual(self.store.read_bytes(result['object_id']),
                         b'kept inside the archive folder')

    def test_traversal_names_are_refused(self):
        path = self.source('plain.txt', b'content')
        with self.assertRaises(objects.UnsafeSource):
            self.store.put_path(path, name='../../escape.txt')

    def test_directories_and_devices_are_refused(self):
        directory = self.sources / 'folder'
        directory.mkdir()
        with self.assertRaises(objects.UnsafeSource):
            self.store.put_path(directory)

    def test_unknown_kind_is_refused(self):
        with self.assertRaises(objects.ObjectError):
            self.store.put_path(self.source('k.txt', b'k'), kind='nonsense')

    # ------------------------------------------------------------- integrity
    def test_verify_detects_a_corrupted_object(self):
        result = self.store.put_path(self.source('c.txt', b'original content'))
        self.assertTrue(self.store.verify(result['object_id'])['ok'])
        blob = self.store.path_for(result['object_id'])
        data = bytearray(blob.read_bytes())
        data[-1] ^= 0xFF
        blob.write_bytes(bytes(data))
        check = self.store.verify(result['object_id'])
        self.assertFalse(check['ok'])
        self.assertIn(check['reason'], ('mismatch', 'unauthenticated'))

    def test_verify_detects_a_missing_object(self):
        result = self.store.put_path(self.source('m.txt', b'content'))
        self.store.path_for(result['object_id']).unlink()
        check = self.store.verify(result['object_id'])
        self.assertFalse(check['ok'])
        self.assertEqual(check['reason'], 'missing')

    def test_audit_reports_missing_corrupt_and_orphaned(self):
        good = self.store.put_path(self.source('good.txt', b'good'))
        corrupt = self.store.put_path(self.source('bad.txt', b'bad'))
        missing = self.store.put_path(self.source('gone.txt', b'gone'))
        blob = self.store.path_for(corrupt['object_id'])
        data = bytearray(blob.read_bytes())
        data[0] ^= 0xFF
        blob.write_bytes(bytes(data))
        self.store.path_for(missing['object_id']).unlink()
        orphan_dir = self.store.objects / 'ff' / 'ee'
        orphan_dir.mkdir(parents=True)
        (orphan_dir / ('f' * 64)).write_bytes(b'unreferenced')
        report = self.store.audit()
        self.assertEqual([item['object_id'] for item in report['missing']],
                         [missing['object_id']])
        self.assertEqual([item['object_id'] for item in report['corrupt']],
                         [corrupt['object_id']])
        self.assertEqual(len(report['orphaned']), 1)
        self.assertTrue(self.store.verify(good['object_id'])['ok'])

    def test_audit_and_verify_are_read_only(self):
        result = self.store.put_path(self.source('ro.txt', b'read only'))
        before = self.store.db.execute(
            'SELECT last_verified_at FROM objects WHERE object_id=?',
            (result['object_id'],)).fetchone()[0]
        self.store.verify(result['object_id'])
        self.store.audit()
        after = self.store.db.execute(
            'SELECT last_verified_at FROM objects WHERE object_id=?',
            (result['object_id'],)).fetchone()[0]
        self.assertEqual(before, after)

    def test_prune_orphans_requires_an_explicit_request(self):
        orphan_dir = self.store.objects / 'aa' / 'bb'
        orphan_dir.mkdir(parents=True)
        orphan = orphan_dir / ('a' * 64)
        orphan.write_bytes(b'orphan')
        self.store.recover()
        self.assertTrue(orphan.exists())
        report = self.store.recover(prune_orphans=True)
        self.assertIn(str(orphan), report['orphans_removed'])
        self.assertFalse(orphan.exists())

    # ------------------------------------------------------------- estimates
    def test_estimate_counts_files_bytes_and_duplicates(self):
        folder = self.sources / 'batch'
        folder.mkdir()
        (folder / 'one.txt').write_bytes(b'a' * 100)
        (folder / 'two.txt').write_bytes(b'a' * 100)
        (folder / 'three.txt').write_bytes(b'b' * 50)
        estimate = self.store.estimate([folder])
        self.assertEqual(estimate['files'], 3)
        self.assertEqual(estimate['bytes'], 250)
        self.assertEqual(estimate['duplicates'], 1)
        self.assertEqual(estimate['duplicate_bytes'], 100)
        self.assertEqual(estimate['additional_bytes'], 150)
        self.assertTrue(estimate['sufficient'])
        self.assertIn('free_bytes', estimate)

    def test_estimate_flags_already_preserved_content(self):
        payload = b'already here'
        self.store.put_path(self.source('here.txt', payload))
        estimate = self.store.estimate([self.source('again.txt', payload)])
        self.assertEqual(estimate['duplicates'], 1)
        self.assertEqual(estimate['additional_bytes'], 0)

    def test_estimate_reports_unreadable_paths(self):
        estimate = self.store.estimate([self.sources / 'absent'])
        self.assertEqual(estimate['files'], 0)
        self.assertTrue(estimate['problems'])

    # -------------------------------------------------------------- retrieval
    def test_export_round_trips_and_verifies(self):
        payload = b'export me'
        result = self.store.put_path(self.source('export.txt', payload))
        destination = self.base / 'restored.txt'
        report = self.store.export(result['object_id'], destination)
        self.assertEqual(destination.read_bytes(), payload)
        self.assertEqual(report['content_hash'], result['content_hash'])

    def test_unknown_object_id_is_rejected(self):
        with self.assertRaises(objects.ObjectNotFound):
            self.store.get('0' * 64)
        with self.assertRaises(objects.ObjectNotFound):
            self.store.get('not-a-hash')

    def test_storage_mode_vocabulary_is_explicit(self):
        self.assertEqual(objects.STORAGE_MODES, ('Reference', 'Preserve'))
        from hb_engine.preferences import DEFAULTS
        self.assertEqual(DEFAULTS['storage_mode'], 'Preserve')


@unittest.skipUnless(crypto_available(), 'cryptography is not installed')
class SealedObjectStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = make_archive(self.tmp.name)
        self.key = os.urandom(32)
        self.store = objects.ObjectStore(self.root,
                                         codec=objects.SealedCodec(self.key))
        self.sources = self.base / 'sources'
        self.sources.mkdir()

    def tearDown(self):
        self.store.close()

    def test_ciphertext_differs_from_plaintext_and_preserves_bytes(self):
        payload = b'confidential ledger entry'
        path = self.sources / 'ledger.txt'
        path.write_bytes(payload)
        result = self.store.put_path(path, kind='document')
        blob = self.store.path_for(result['object_id']).read_bytes()
        self.assertNotIn(payload, blob)
        self.assertNotIn(b'ledger', blob)
        self.assertEqual(self.store.read_bytes(result['object_id']), payload)

    def test_identical_plaintext_encrypts_differently_per_object(self):
        payload = b'same plaintext'
        (self.sources / 'x').write_bytes(payload)
        first = self.store.put_path(self.sources / 'x', allow_inside=True)
        self.store.db.execute('DELETE FROM objects')
        self.store.db.commit()
        self.store.path_for(first['object_id']).unlink()
        second = self.store.put_path(self.sources / 'x', allow_inside=True)
        first_blob = objects.SealedCodec(self.key)
        del first_blob
        self.assertNotEqual(first['object_id'], second['object_id'])
        self.assertEqual(self.store.read_bytes(second['object_id']), payload)

    def test_tampered_ciphertext_fails_closed(self):
        (self.sources / 'y').write_bytes(b'protected bytes')
        result = self.store.put_path(self.sources / 'y', allow_inside=True)
        blob = self.store.path_for(result['object_id'])
        data = bytearray(blob.read_bytes())
        data[-5] ^= 0x01
        blob.write_bytes(bytes(data))
        with self.assertRaises(Exception):
            self.store.read_bytes(result['object_id'])
        self.assertFalse(self.store.verify(result['object_id'])['ok'])

    def test_reading_with_the_wrong_key_fails_closed(self):
        (self.sources / 'z').write_bytes(b'protected')
        result = self.store.put_path(self.sources / 'z', allow_inside=True)
        wrong = objects.SealedCodec(os.urandom(32))
        with self.assertRaises(Exception):
            wrong.read(self.store.path_for(result['object_id']),
                       result['object_id']).read()

    def test_plaintext_archive_uses_the_copy_codec(self):
        plain = self.base / 'plain-archive'
        (plain / 'objects').mkdir(parents=True)
        self.assertEqual(objects.codec_for(plain, None).name, objects.PLAIN_CODEC)

    def test_locked_encrypted_archive_refuses_to_open_objects(self):
        descriptor = self.root / '.hb-encryption.json'
        descriptor.write_text(json.dumps({'version': 2}), encoding='utf-8')
        with self.assertRaises(objects.ObjectLocked):
            objects.codec_for(self.root, None)
        with self.assertRaises(objects.ObjectLocked):
            objects.ObjectStore(self.root)


if __name__ == '__main__':
    unittest.main()


class PreserveModeDocumentTests(unittest.TestCase):
    """Preserve mode copies originals before indexing; Reference mode does not."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / 'archive'
        self.root.mkdir()
        self.sources = self.base / 'sources'
        self.sources.mkdir()

    def import_one(self, text):
        from hb_engine.documents import import_files
        path = self.sources / 'note.txt'
        path.write_text(text, encoding='utf-8')
        return path, import_files([str(self.sources)], self.root)

    def test_preserve_mode_copies_the_original_before_indexing(self):
        path, result = self.import_one('preserved evidence')
        self.assertTrue(result['preserve'])
        self.assertEqual(result['records_imported'], 1)
        self.assertEqual(result['objects_preserved'], 1)
        self.assertEqual(path.read_text(encoding='utf-8'), 'preserved evidence')
        store = objects.ObjectStore(self.root)
        try:
            status = store.status()
            self.assertEqual(status['objects'], 1)
            record = store.db.execute(
                'SELECT record_id FROM object_sources').fetchone()
            self.assertEqual(record[0], result and store.db.execute(
                'SELECT record_id FROM records').fetchone()[0])
            object_id = store.db.execute('SELECT object_id FROM objects').fetchone()[0]
            self.assertEqual(store.read_bytes(object_id), b'preserved evidence')
        finally:
            store.close()

    def test_preserved_content_survives_losing_the_source_file(self):
        path, result = self.import_one('survives deletion')
        self.assertEqual(result['objects_preserved'], 1)
        path.unlink()
        store = objects.ObjectStore(self.root)
        try:
            object_id = store.db.execute('SELECT object_id FROM objects').fetchone()[0]
            self.assertEqual(store.read_bytes(object_id), b'survives deletion')
        finally:
            store.close()

    def test_reference_mode_keeps_only_the_external_path(self):
        from hb_engine.preferences import load, save
        prefs = load(self.root)
        prefs['storage_mode'] = 'Reference'
        save(self.root, prefs)
        path, result = self.import_one('indexed only')
        self.assertFalse(result['preserve'])
        self.assertEqual(result['records_imported'], 1)
        self.assertEqual(result['objects_preserved'], 0)
        store = objects.ObjectStore(self.root)
        try:
            self.assertEqual(store.status()['objects'], 0)
        finally:
            store.close()

    def test_reimporting_the_same_document_deduplicates_the_object(self):
        from hb_engine.documents import import_files
        path = self.sources / 'repeat.txt'
        path.write_text('same bytes', encoding='utf-8')
        import_files([str(path)], self.root)
        second = import_files([str(path)], self.root)
        self.assertEqual(second['files_skipped'], 1)
        self.assertEqual(second['objects_preserved'], 0)
        store = objects.ObjectStore(self.root)
        try:
            self.assertEqual(store.status()['objects'], 1)
            self.assertEqual(store.status()['associations'], 1)
        finally:
            store.close()


def message_with_attachment(subject, attachment, filename='note.txt',
                            message_id='m@example.invalid'):
    from email.message import EmailMessage
    message = EmailMessage()
    message['Subject'] = subject
    message['From'] = 'alice@example.invalid'
    message['Date'] = 'Tue, 14 Mar 2023 09:15:00 +0000'
    message['Message-ID'] = f'<{message_id}>'
    message.set_content('Body text')
    message.add_attachment(attachment, maintype='application', subtype='octet-stream',
                           filename=filename)
    return message.as_bytes()


class EmailPreservationTests(unittest.TestCase):
    """Preserve mode keeps complete messages and attachments as objects."""

    def setUp(self):
        from hb_engine.dispatch import Archive
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / 'archive'
        self.archive = Archive(self.root)

    def tearDown(self):
        self.archive.db.close()

    def store(self):
        return objects.ObjectStore(self.root)

    def test_complete_message_and_attachment_are_preserved(self):
        raw = message_with_attachment('Invoice', b'attachment payload', 'invoice.pdf')
        digest = self.archive.ingest(raw)
        store = self.store()
        try:
            rows = store.db.execute(
                'SELECT s.kind, s.original_name, b.object_id, b.size '
                'FROM object_sources s JOIN objects b ON b.object_id=s.object_id '
                'WHERE s.record_id=? ORDER BY s.kind', (digest,)).fetchall()
            kinds = {row[0] for row in rows}
            self.assertEqual(kinds, {'attachment', 'email'})
            message_row = next(row for row in rows if row[0] == 'email')
            self.assertEqual(message_row[1], f'{digest}.eml')
            self.assertEqual(message_row[3], len(raw))
            self.assertEqual(store.read_bytes(message_row[2]), raw)
            attachment_row = next(row for row in rows if row[0] == 'attachment')
            self.assertEqual(attachment_row[1], 'invoice.pdf')
            self.assertEqual(store.read_bytes(attachment_row[2]), b'attachment payload')
        finally:
            store.close()

    def test_attachment_shared_by_two_messages_is_stored_once(self):
        payload = b'shared attachment bytes'
        first = self.archive.ingest(message_with_attachment('One', payload, 'a.bin',
                                                            'm1@example.invalid'))
        second = self.archive.ingest(message_with_attachment('Two', payload, 'b.bin',
                                                             'm2@example.invalid'))
        store = self.store()
        try:
            shared = store.db.execute(
                "SELECT count(*), count(DISTINCT object_id) FROM object_sources "
                "WHERE kind='attachment' AND record_id IN (?,?)",
                (first, second)).fetchone()
            self.assertEqual(shared[0], 2)
            self.assertEqual(shared[1], 1)
            from hb_engine import preserve
            listed = preserve.attachments_for(self.root, first)
            self.assertEqual([item['filename'] for item in listed], ['a.bin'])
            self.assertEqual(store.read_bytes(listed[0]['object_id']), payload)
        finally:
            store.close()

    def test_reference_mode_preserves_nothing(self):
        from hb_engine.preferences import load, save
        prefs = load(self.root)
        prefs['storage_mode'] = 'Reference'
        save(self.root, prefs)
        self.archive.ingest(message_with_attachment('Reference', b'bytes'))
        store = self.store()
        try:
            self.assertEqual(store.status()['objects'], 0)
        finally:
            store.close()

    def test_account_and_folder_provenance_are_recorded(self):
        self.archive.ingest(message_with_attachment('Provenance', b'x'),
                            origin=('alice@example.invalid', 'INBOX', '1234', '9'))
        store = self.store()
        try:
            metadata = store.db.execute(
                "SELECT metadata_json FROM object_sources WHERE kind='email'"
            ).fetchone()[0]
            recorded = json.loads(metadata)
            self.assertEqual(recorded['account'], 'alice@example.invalid')
            self.assertEqual(recorded['folder'], 'INBOX')
            self.assertEqual(recorded['uid'], '9')
        finally:
            store.close()

    def test_preservation_failure_does_not_lose_the_message(self):
        from unittest import mock
        with mock.patch('hb_engine.preserve.preserve_message_in_archive',
                        side_effect=RuntimeError('store unavailable')):
            digest = self.archive.ingest(message_with_attachment('Still here', b'x'))
        self.assertEqual(len(digest), 64)
        self.assertEqual(self.archive.db.execute(
            'SELECT count(*) FROM messages').fetchone()[0], 1)
        self.assertTrue(self.archive.preserve_warnings)
        self.assertIn('store unavailable', self.archive.preserve_warnings[-1]['errors'][0])

    def test_raw_store_and_preserved_object_are_independent_copies(self):
        raw = message_with_attachment('Both copies', b'payload')
        digest = self.archive.ingest(raw)
        raw_file = self.root / 'raw' / f'{digest}.eml'
        self.assertTrue(raw_file.is_file())
        raw_file.unlink()
        store = self.store()
        try:
            object_id = store.db.execute(
                "SELECT object_id FROM object_sources WHERE kind='email' AND record_id=?",
                (digest,)).fetchone()[0]
            self.assertEqual(store.read_bytes(object_id), raw)
        finally:
            store.close()

    def test_cli_lists_preserved_attachments(self):
        from types import SimpleNamespace
        from unittest import mock
        from hb_engine import dispatch as dispatch_module
        digest = self.archive.ingest(message_with_attachment('CLI', b'cli bytes',
                                                             'cli.bin'))
        fake = SimpleNamespace(root=self.root, db=self.archive.db)
        with mock.patch.object(dispatch_module, 'Archive', lambda root: fake):
            self.assertEqual(dispatch_module.main(
                ['--archive', str(self.root), 'objects', 'attachments', digest]), 0)


class SocialExportPreservationTests(unittest.TestCase):
    """Whole export trees are preserved, including files nothing indexes."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / 'archive'
        self.root.mkdir()
        self.export = self.base / 'facebook-export'
        (self.export / 'posts').mkdir(parents=True)
        (self.export / 'media').mkdir(parents=True)
        (self.export / 'posts' / 'your_posts.json').write_text(json.dumps({
            'your_posts': [{'timestamp': 1700000000,
                            'data': [{'post': 'Bought bullion'}]}]}))
        (self.export / 'media' / 'photo.jpg').write_bytes(b'\xff\xd8\xff frozen photo')
        (self.export / 'manifest.bin').write_bytes(b'opaque archival bytes')

    def test_export_tree_is_preserved_including_unindexed_files(self):
        from hb_engine.facebook import import_files
        from hb_engine import preserve
        result = import_files([str(self.export)], self.root)
        self.assertTrue(result['preserve'])
        self.assertEqual(result['records_imported'], 1)
        self.assertGreaterEqual(result['objects_preserved'], 3)
        self.assertEqual(result['objects_failed'], 0)
        store = objects.ObjectStore(self.root)
        try:
            kinds = {row[0] for row in store.db.execute(
                'SELECT DISTINCT kind FROM object_sources')}
            self.assertEqual(kinds, {'export', 'media', 'other'})
            coverage = preserve.coverage(self.root)
            self.assertGreater(coverage['objects'], 0)
            self.assertGreaterEqual(coverage['preserved_only_associations'], 2)
        finally:
            store.close()

    def test_preserved_media_survives_deleting_the_export(self):
        import shutil
        from hb_engine.facebook import import_files
        import_files([str(self.export)], self.root)
        shutil.rmtree(self.export)
        store = objects.ObjectStore(self.root)
        try:
            object_id = store.db.execute(
                "SELECT object_id FROM object_sources WHERE original_name='photo.jpg'"
            ).fetchone()[0]
            self.assertEqual(store.read_bytes(object_id), b'\xff\xd8\xff frozen photo')
        finally:
            store.close()

    def test_reference_mode_preserves_no_export_files(self):
        from hb_engine.facebook import import_files
        from hb_engine.preferences import load, save
        prefs = load(self.root)
        prefs['storage_mode'] = 'Reference'
        save(self.root, prefs)
        result = import_files([str(self.export)], self.root)
        self.assertFalse(result['preserve'])
        self.assertEqual(result['objects_preserved'], 0)
        store = objects.ObjectStore(self.root)
        try:
            self.assertEqual(store.status()['objects'], 0)
        finally:
            store.close()

    def test_coverage_reports_preserved_versus_indexed(self):
        from hb_engine import preserve
        store = objects.ObjectStore(self.root)
        try:
            indexed = self.export / 'posts' / 'your_posts.json'
            store.put_path(indexed, kind='export', record_id='rec-1',
                           source_type='facebook')
            store.put_path(self.export / 'media' / 'photo.jpg', kind='media')
        finally:
            store.close()
        coverage = preserve.coverage(self.root)
        self.assertEqual(coverage['indexed_associations'], 1)
        self.assertEqual(coverage['preserved_only_associations'], 1)

    def test_hidden_files_and_symlinks_are_not_swept_up(self):
        (self.export / '.hidden.json').write_text('{}')
        (self.export / 'link.json').symlink_to(self.export / 'posts' / 'your_posts.json')
        from hb_engine import preserve
        store = objects.ObjectStore(self.root)
        try:
            report = preserve.preserve_tree(store, [self.export], origin='facebook')
        finally:
            store.close()
        names = report['files']
        self.assertEqual(names, 3)
        self.assertTrue(any('symbolic links' in problem
                            for problem in report['problems']))
