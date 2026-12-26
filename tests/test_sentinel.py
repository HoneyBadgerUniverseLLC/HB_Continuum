# SPDX-License-Identifier: GPL-3.0-only
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hb_engine import db, encryption, sentinel, oskeyring, objects_crypto
from hb_engine.catalog import Catalog
from hb_engine.objects import ObjectStore
from hb_engine.intelligence import Intelligence, normalize_request


def package():
    record = {'title': 'Synthetic Sentinel aquamarine lighthouse', 'summary': 'Test evidence only'}
    return {'schema_version': 1, 'origin': {'application': 'HB Sentinel', 'version': '1.3.2'},
            'generated_at': '2026-12-23T17:00:00Z', 'dossier': {'id': 1, 'name': 'Test'},
            'notes': [], 'report': 'Synthetic briefing', 'record_count': 1,
            'records': [{'kind': 'signal', 'contract': 1, 'id': 'sig:abc',
                         'record': record, 'sha256': sentinel._hash(sentinel._canonical(record))}]}


requires_encrypted_archive = unittest.skipUnless(
    db.encryption_available() and objects_crypto.available(),
    "SQLCipher and cryptography bindings are required")


class SentinelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'archive'
        self.path = Path(self.tmp.name) / 'research.json'
        self.write(package())

    def write(self, value):
        self.path.write_text(json.dumps(value), encoding='utf-8')

    def test_inspect_is_read_only_and_validates_hash(self):
        self.assertEqual(sentinel.inspect(self.path)['records'], 2)
        self.assertFalse(self.root.exists())
        v = package(); v['records'][0]['record']['title'] = 'tampered'
        self.write(v)
        with self.assertRaisesRegex(sentinel.SentinelError, 'hash mismatch'):
            sentinel.inspect(self.path)

    def test_unknown_contract_and_duplicate_identity_rejected(self):
        v = package(); v['records'][0]['contract'] = 2; self.write(v)
        with self.assertRaisesRegex(sentinel.SentinelError, 'contract'):
            sentinel.inspect(self.path)
        v = package(); v['records'].append(v['records'][0]); v['record_count'] = 2; self.write(v)
        with self.assertRaisesRegex(sentinel.SentinelError, 'Duplicate'):
            sentinel.inspect(self.path)

    def test_duplicate_json_keys_nonfinite_and_oversize(self):
        for text in ('{"schema_version":1,"schema_version":1}', '{"schema_version":NaN}'):
            self.path.write_text(text)
            with self.assertRaises(sentinel.SentinelError):
                sentinel.inspect(self.path)
        self.write(package())
        with mock.patch.object(sentinel, 'MAX_BYTES', 10):
            with self.assertRaises(sentinel.SentinelError):
                sentinel.inspect(self.path)

    def test_plaintext_and_locked_are_refused(self):
        with self.assertRaisesRegex(sentinel.SentinelError, 'encrypted'):
            sentinel.ingest(self.path, self.root)
        self.assertFalse(self.root.exists())

    @requires_encrypted_archive
    def test_encrypted_import_replay_revisions_and_search(self):
        encryption.create(self.root, 'Synthetic passphrase for test only')
        self.addCleanup(encryption.lock, self.root)
        first = sentinel.ingest(self.path, self.root)
        self.assertEqual((first['indexed'], first['preserved_objects']), (2, 1))
        second = sentinel.ingest(self.path, self.root)
        self.assertEqual((second['indexed'], second['duplicates'], second['preserved_objects']), (0, 2, 0))
        v = package(); v['records'][0]['record']['summary'] = 'New synthetic revision'
        v['records'][0]['sha256'] = sentinel._hash(sentinel._canonical(v['records'][0]['record']))
        self.write(v)
        self.assertEqual(sentinel.ingest(self.path, self.root)['indexed'], 1)
        cat = Catalog(self.root)
        try:
            self.assertEqual(len(cat.search_records('aquamarine', source_type='document')), 2)
        finally:
            cat.close()
        evidence = Intelligence(self.root).retrieve(normalize_request({'question': 'aquamarine lighthouse', 'sources': ['document']}))['evidence']
        self.assertTrue(any('HB Sentinel' in item['title'] for item in evidence))
        store = ObjectStore(self.root, codec=encryption.objects_codec(self.root))
        try:
            rows = store.db.execute('SELECT object_id,codec FROM objects').fetchall()
            self.assertEqual(len(rows), 2)
            self.assertTrue(all(store.verify(row[0])['ok'] for row in rows))
            self.assertTrue(all('aes' in row[1].lower() for row in rows))
        finally:
            store.close()

    @requires_encrypted_archive
    def test_cancel_before_import(self):
        import threading
        encryption.create(self.root, 'Synthetic passphrase for test only')
        self.addCleanup(encryption.lock, self.root)
        cancelled = threading.Event(); cancelled.set()
        self.assertEqual(sentinel.ingest(self.path, self.root, cancel_event=cancelled)['status'], 'cancelled')

    @requires_encrypted_archive
    def test_scheduler_opt_in_and_replay(self):
        from datetime import datetime, timedelta, timezone
        from hb_engine import schedule
        encryption.create(self.root, 'Synthetic passphrase for test only')
        self.addCleanup(encryption.lock, self.root)
        now = datetime.now(timezone.utc) + timedelta(minutes=2)
        self.assertFalse(sentinel.is_due(self.root, now))
        sentinel.configure(self.root, self.path, True)
        self.assertTrue(sentinel.is_due(self.root, now))
        schedule.tick(self.root, now=now)
        report = sentinel.schedule_status(self.root)
        self.assertEqual(report['state']['indexed'], 2)
        self.assertFalse(sentinel.is_due(self.root, now + timedelta(minutes=1)))
        schedule.tick(self.root, now=now + timedelta(minutes=5))
        self.assertEqual(sentinel.schedule_status(self.root)['state']['duplicates'], 2)
        sentinel.configure(self.root, None, False)
        self.assertFalse(sentinel.is_due(self.root, now + timedelta(minutes=10)))

    @requires_encrypted_archive
    def test_locked_schedule_defers_without_consent(self):
        from datetime import datetime, timedelta, timezone
        from hb_engine import schedule
        encryption.create(self.root, 'Synthetic passphrase for test only')
        sentinel.configure(self.root, self.path, True)
        encryption.lock(self.root)
        with mock.patch('hb_engine.schedule._unlock_for_scheduled_sync', return_value=False):
            schedule.tick(self.root, now=datetime.now(timezone.utc) + timedelta(minutes=2))
        self.assertIn('locked', sentinel.schedule_status(self.root)['state']['status'])
        self.assertFalse(db.session_unlocked(self.root))

    @requires_encrypted_archive
    def test_object_hash_substitution_refused_before_commit(self):
        from hb_engine.objects import UnsafeSource
        encryption.create(self.root, 'Synthetic passphrase for test only')
        self.addCleanup(encryption.lock, self.root)
        store = ObjectStore(self.root, codec=encryption.objects_codec(self.root))
        try:
            with self.assertRaises(UnsafeSource):
                store.put_path(self.path, expected_hash='0'*64)
            self.assertEqual(store.db.execute('SELECT count(*) FROM objects').fetchone()[0], 0)
        finally:
            store.close()

    @requires_encrypted_archive
    def test_ipc_preview_and_import_job(self):
        import io
        import time
        from hb_engine.ipc import IPCServer
        encryption.create(self.root, 'Synthetic passphrase for test only')
        self.addCleanup(encryption.lock, self.root)
        out = io.StringIO()
        server = IPCServer(self.root, out=out)
        def request(method, **params):
            return server.handle({'protocol_version': 1, 'request_id': 'test',
                                  'method': method, 'params': params})
        self.assertEqual(request('sentinel_preview', path=str(self.path))['result']['records'], 2)
        job = request('sentinel_import', path=str(self.path))['result']['job_id']
        deadline = time.monotonic() + 10
        while not server._jobs[job]['done'] and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(server._jobs[job]['done'])
        events = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(events[-1]['event'], 'job_complete')
        self.assertEqual(events[-1]['result']['indexed'], 2)

    def test_markdown_report_preview_and_invalid_header(self):
        p = self.path.with_suffix('.md')
        # Sentinel exports are UTF-8 on every platform, including Windows.
        for newline in ('\n', '\r\n'):
            with self.subTest(newline=repr(newline)):
                report = newline.join(('# HB Sentinel — Intelligence Report', '', 'Synthetic report'))
                p.write_bytes(report.encode('utf-8'))
                self.assertEqual(sentinel.inspect(p)['format'], 'report')
        p.write_text('# Other report', encoding='utf-8')
        with self.assertRaises(sentinel.SentinelError):
            sentinel.inspect(p)


class NonInteractiveSecretServiceTests(unittest.TestCase):
    def test_missing_default_and_locked_store_never_prompt(self):
        # Model the real SecretStorage API; no actual OS secrets read or written.
        import types
        class Missing(Exception):
            pass
        backend = mock.Mock()
        connection = mock.Mock()
        collection = mock.Mock()
        secretstorage = types.SimpleNamespace(dbus_init=lambda: connection,
            Collection=mock.Mock(side_effect=Missing),
            exceptions=types.SimpleNamespace(ItemNotFoundException=Missing))
        with mock.patch.dict('sys.modules', {'secretstorage': secretstorage}):
            self.assertIsNone(oskeyring._secret_service_load(backend, 'test', 'account'))
            secretstorage.Collection.side_effect = None
            secretstorage.Collection.return_value = collection
            collection.is_locked.return_value = True
            with self.assertRaises(oskeyring.Unavailable):
                oskeyring._secret_service_load(backend, 'test', 'account')
            collection.unlock.assert_not_called()
            collection.search_items.assert_not_called()
            collection.is_locked.return_value = False
            item = mock.Mock(); item.is_locked.return_value = False
            item.get_secret.return_value = b'synthetic'
            collection.search_items.return_value = [item]
            self.assertEqual(oskeyring._secret_service_load(backend, 'test', 'account'), 'synthetic')
            item.unlock.assert_not_called()
            item.is_locked.return_value = True
            with self.assertRaises(oskeyring.Unavailable):
                oskeyring._secret_service_load(backend, 'test', 'account')
            item.unlock.assert_not_called()
