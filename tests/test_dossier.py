# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
import hashlib
import tempfile
import unittest
from pathlib import Path

from hb_engine import dossier
from hb_engine.dispatch import Archive
from hb_engine.research import Research


def message(day, subject, body='Body text'):
    return (f'From: sender@example.invalid\r\nSubject: {subject}\r\n'
            f'Date: {day:02d} Mar 2023 09:15:00 +0000\r\n'
            f'Message-ID: <m{day}@example.invalid>\r\n\r\n{body}').encode()


class DossierTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'archive'
        self.a = Archive(self.root)
        self.r = Research(self.a)

    def tearDown(self):
        self.r.close()
        self.a.db.close()

    def test_items_keep_their_curator_order(self):
        card = dossier.create(self.r.db, 'Ledger', summary='Summary')
        second = self.a.ingest(message(2, 'Second'))
        first = self.a.ingest(message(1, 'First'))
        dossier.add_item(self.r.db, card['id'], 'email', second)
        dossier.add_item(self.r.db, card['id'], 'email', first)
        stored = dossier.items(self.r.db, card['id'])
        self.assertEqual([item['record_id'] for item in stored], [second, first])
        self.assertEqual([item['position'] for item in stored], [1, 2])

    def test_chronology_orders_by_source_date_not_insertion(self):
        card = dossier.create(self.r.db, 'Ledger')
        second = self.a.ingest(message(2, 'Second'))
        first = self.a.ingest(message(1, 'First'))
        dossier.add_item(self.r.db, card['id'], 'email', second)
        dossier.add_item(self.r.db, card['id'], 'email', first)
        ordered = dossier.chronology(self.r.db, card['id'], self.root)
        self.assertEqual([item['title'] for item in ordered['items']], ['First', 'Second'])

    def test_undated_pins_trail_the_dated_ones(self):
        card = dossier.create(self.r.db, 'Ledger')
        dated = self.a.ingest(message(1, 'Dated'))
        undated = self.a.ingest(b'From: a@example.invalid\r\nSubject: Undated\r\n\r\nBody')
        dossier.add_item(self.r.db, card['id'], 'email', undated)
        dossier.add_item(self.r.db, card['id'], 'email', dated)
        ordered = dossier.chronology(self.r.db, card['id'], self.root)
        self.assertEqual([item['title'] for item in ordered['items']], ['Dated', 'Undated'])

    def test_notes_stay_out_of_the_source_records(self):
        card = dossier.create(self.r.db, 'Ledger')
        digest = self.a.ingest(message(1, 'First', body='Immutable body'))
        before = (self.root / 'raw' / f'{digest}.eml').read_bytes()
        dossier.add_item(self.r.db, card['id'], 'email', digest,
                         quote='Quoted line', note='Draft narrative', tags='money, ledger')
        dossier.set_summary(self.r.db, card['id'], 'Executive summary text')
        after = (self.root / 'raw' / f'{digest}.eml').read_bytes()
        self.assertEqual(before, after)
        self.assertEqual(hashlib.sha256(after).hexdigest(), digest)
        self.assertEqual(self.a.db.execute('SELECT body FROM messages WHERE hash=?',
                                           (digest,)).fetchone()[0], 'Immutable body')

    def test_duplicate_pins_and_unknown_sources_are_rejected(self):
        card = dossier.create(self.r.db, 'Ledger')
        digest = self.a.ingest(message(1, 'First'))
        dossier.add_item(self.r.db, card['id'], 'email', digest)
        with self.assertRaises(ValueError):
            dossier.add_item(self.r.db, card['id'], 'email', digest)
        with self.assertRaises(ValueError):
            dossier.add_item(self.r.db, card['id'], 'telegram', digest)
        with self.assertRaises(ValueError):
            dossier.add_item(self.r.db, card['id'], 'email', '   ')

    def test_move_and_remove_renumber(self):
        card = dossier.create(self.r.db, 'Ledger')
        one = dossier.add_item(self.r.db, card['id'], 'email',
                               self.a.ingest(message(1, 'One')))
        two = dossier.add_item(self.r.db, card['id'], 'email',
                               self.a.ingest(message(2, 'Two')))
        three = dossier.add_item(self.r.db, card['id'], 'email',
                               self.a.ingest(message(3, 'Three')))
        moved = dossier.move_item(self.r.db, three['id'], 1)
        self.assertEqual([item['id'] for item in moved], [three['id'], one['id'], two['id']])
        dossier.remove_item(self.r.db, one['id'])
        remaining = dossier.items(self.r.db, card['id'])
        self.assertEqual([item['position'] for item in remaining], [1, 2])

    def test_bad_names_and_text_are_rejected(self):
        with self.assertRaises(ValueError):
            dossier.create(self.r.db, '   ')
        with self.assertRaises(ValueError):
            dossier.create(self.r.db, 'x' * 201)
        card = dossier.create(self.r.db, 'Ledger')
        with self.assertRaises(ValueError):
            dossier.set_summary(self.r.db, card['id'], 42)
        with self.assertRaises(ValueError):
            dossier.get(self.r.db, 4321)


class DossierExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'archive'
        self.a = Archive(self.root)
        self.r = Research(self.a)
        self.card = dossier.create(self.r.db, 'Ledger binder')
        self.out = Path(self.tmp.name) / 'binder'

    def tearDown(self):
        self.r.close()
        self.a.db.close()

    def test_export_writes_html_sources_and_manifest(self):
        payload = '<script>alert(1)</script> Bullion receipt'
        digest = self.a.ingest(message(1, 'Invoice', body=payload))
        dossier.add_item(self.r.db, self.card['id'], 'email', digest,
                         quote='<img src=x onerror=alert(1)>', note='Note & detail',
                         tags='ledger')
        dossier.set_summary(self.r.db, self.card['id'], 'Summary <b>bold</b>')
        report = dossier.export(self.r.db, self.card['id'], self.root, self.out)
        self.assertEqual(report['items'], 1)
        html_text = (self.out / 'index.html').read_text(encoding='utf-8')
        self.assertNotIn('<script>alert(1)</script>', html_text)
        self.assertNotIn('<img src=x', html_text)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', html_text)
        self.assertIn('&lt;b&gt;bold&lt;/b&gt;', html_text)
        self.assertIn('&amp; detail', html_text)
        self.assertNotIn('http://', html_text)
        self.assertNotIn('<script', html_text.lower())
        source = self.out / report['files'][1]
        self.assertTrue(source.is_file())
        self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), digest)
        manifest = (self.out / 'MANIFEST.sha256').read_text(encoding='utf-8')
        self.assertIn('  index.html', manifest)
        self.assertIn(source.name, manifest)

    def test_manifest_verifies_and_detects_tampering(self):
        digest = self.a.ingest(message(1, 'Invoice'))
        dossier.add_item(self.r.db, self.card['id'], 'email', digest)
        report = dossier.export(self.r.db, self.card['id'], self.root, self.out)
        verified = dossier.verify_manifest(self.out)
        self.assertTrue(verified['verified'])
        self.assertEqual(sorted(verified['files']), sorted(report['files']))
        target = self.out / report['files'][1]
        target.write_bytes(b'tampered')
        with self.assertRaises(ValueError):
            dossier.verify_manifest(self.out)

    def test_export_refuses_a_non_empty_destination(self):
        self.out.mkdir()
        (self.out / 'keep.txt').write_text('existing', encoding='utf-8')
        with self.assertRaises(ValueError):
            dossier.export(self.r.db, self.card['id'], self.root, self.out)
        self.assertEqual((self.out / 'keep.txt').read_text(encoding='utf-8'), 'existing')

    def test_missing_raw_file_is_reported_not_invented(self):
        digest = self.a.ingest(message(1, 'Invoice'))
        (self.root / 'raw' / f'{digest}.eml').unlink()
        dossier.add_item(self.r.db, self.card['id'], 'email', digest)
        report = dossier.export(self.r.db, self.card['id'], self.root, self.out)
        self.assertEqual(report['files'], ['index.html'])
        self.assertEqual(report['skipped_sources'][0]['item_id'], 1)

    def test_cli_creates_adds_and_exports(self):
        from types import SimpleNamespace
        from unittest import mock
        from hb_engine import dispatch as dispatch_module
        digest = self.a.ingest(message(1, 'Invoice'))
        self.r.close()
        self.a.db.close()
        fake = Archive(self.root)
        self.addCleanup(lambda: fake.db.close())
        fake = SimpleNamespace(root=fake.root, db=fake.db)
        with mock.patch.object(dispatch_module, 'Archive', lambda root: fake):
            self.assertEqual(dispatch_module.main(
                ['--archive', str(self.root), 'dossier', 'create', 'CLI binder']), 0)
            self.assertEqual(dispatch_module.main(
                ['--archive', str(self.root), 'dossier', 'add', '1', digest,
                 '--quote', 'quoted', '--note', 'noted']), 0)
            self.assertEqual(dispatch_module.main(
                ['--archive', str(self.root), 'dossier', 'export', '1',
                 '--out', str(self.out)]), 0)
        self.assertTrue((self.out / 'index.html').is_file())
        self.assertEqual(dispatch_module.main(
            ['--archive', str(self.root), 'dossier', 'export', '1',
             '--out', str(self.out)]), 1)
        self.a = Archive(self.root)
        self.r = Research(self.a)


if __name__ == '__main__':
    unittest.main()
