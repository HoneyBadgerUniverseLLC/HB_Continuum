# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe
"""Read-only inspection and consolidation planning for several archives."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hb_engine import consolidate
from hb_engine.dispatch import Archive
from hb_engine.research import Research


def message(subject, message_id, body='Body text'):
    return (f'From: a@example.invalid\r\nSubject: {subject}\r\n'
            f'Date: Tue, 14 Mar 2023 09:15:00 +0000\r\n'
            f'Message-ID: <{message_id}>\r\n\r\n{body}').encode()


class ArchiveBuilder(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def build(self, name, messages, documents=0, dossier_name=None):
        root = self.base / name
        archive = Archive(root)
        try:
            for subject, message_id in messages:
                archive.ingest(message(subject, message_id))
            if documents:
                source = self.base / f'{name}-docs'
                source.mkdir(exist_ok=True)
                for index in range(documents):
                    (source / f'doc{index}.txt').write_text(
                        f'{name} document {index}', encoding='utf-8')
                from hb_engine.documents import import_files
                import_files([str(source)], root)
            if dossier_name:
                research = Research(archive)
                try:
                    from hb_engine import dossier
                    dossier.create(research.db, dossier_name)
                finally:
                    research.close()
        finally:
            archive.db.close()
        return root


class InspectTests(ArchiveBuilder):
    def test_inspect_reports_counts_and_schema(self):
        root = self.build('one', [('Alpha', 'a@e.invalid'), ('Beta', 'b@e.invalid')],
                          documents=1, dossier_name='Ledger')
        report = consolidate.inspect_source(root)
        self.assertTrue(report['readable'])
        self.assertEqual(report['messages'], 2)
        self.assertEqual(report['raw_files'], 2)
        self.assertEqual(report['dossiers'], 1)
        self.assertGreaterEqual(report['objects'], 3)
        self.assertGreater(report['object_bytes'], 0)
        self.assertIsNotNone(report['schema']['archive'])
        self.assertFalse(report['encrypted'])

    def test_inspect_reports_a_missing_message_copy(self):
        root = self.build('one', [('Alpha', 'a@e.invalid')])
        for path in (root / 'raw').glob('*.eml'):
            path.unlink()
        report = consolidate.inspect_source(root)
        self.assertEqual(report['missing_raw'], 1)
        self.assertTrue(any('no message copies' in problem
                            for problem in report['problems']))

    def test_inspect_rejects_something_that_is_not_an_archive(self):
        empty = self.base / 'empty'
        empty.mkdir()
        report = consolidate.inspect_source(empty)
        self.assertFalse(report['readable'])
        self.assertIn('not an HB Continuum archive', report['problems'][0])

    def test_encrypted_source_without_a_password_is_reported_locked(self):
        from hb_engine import db, encryption
        if not db.encryption_available():
            self.skipTest('sqlcipher3 is not installed')
        root = self.base / 'encrypted'
        encryption.create(root, 'a long enough passphrase')
        try:
            archive = Archive(root)
            try:
                archive.ingest(message('Sealed', 's@e.invalid'))
            finally:
                archive.db.close()
        finally:
            encryption.lock(root)
        report = consolidate.inspect_source(root)
        self.assertTrue(report['encrypted'])
        self.assertTrue(report['locked'])
        self.assertFalse(report['readable'])
        unlocked = consolidate.inspect_source(root, 'a long enough passphrase')
        self.assertTrue(unlocked['readable'])
        self.assertEqual(unlocked['messages'], 1)

    def test_inspect_never_writes_to_the_source(self):
        root = self.build('one', [('Alpha', 'a@e.invalid')])
        before = {path: path.stat().st_mtime_ns
                  for path in root.rglob('*') if path.is_file()}
        consolidate.inspect_source(root)
        after = {path: path.stat().st_mtime_ns
                 for path in root.rglob('*') if path.is_file()}
        self.assertEqual(before, after)


class PreviewTests(ArchiveBuilder):
    def test_preview_counts_unique_messages_and_duplicates(self):
        first = self.build('a', [('Shared', 'shared@e.invalid'), ('Only A', 'a@e.invalid')])
        second = self.build('b', [('Shared', 'shared@e.invalid'), ('Only B', 'b@e.invalid')])
        plan = consolidate.preview([first, second], self.base / 'merged')
        self.assertEqual(plan['messages']['copied'], 4)
        self.assertEqual(plan['messages']['unique'], 3)
        self.assertEqual(plan['messages']['duplicates'], 1)
        self.assertFalse(plan['destructive'])
        self.assertIsNone(plan['sufficient'])

    def test_preview_deduplicates_preserved_objects_across_sources(self):
        first = self.build('a', [('Alpha', 'a@e.invalid')], documents=1)
        second = self.build('b', [('Beta', 'b@e.invalid')], documents=1)
        for root in (first, second):
            source = self.base / f'{root.name}-shared'
            source.mkdir(exist_ok=True)
            (source / 'same.txt').write_text('identical document', encoding='utf-8')
            from hb_engine.documents import import_files
            import_files([str(source)], root)
        plan = consolidate.preview([first, second])
        self.assertGreater(plan['objects']['copied'], plan['objects']['unique'])
        self.assertEqual(plan['objects']['duplicates'],
                         plan['objects']['copied'] - plan['objects']['unique'])
        self.assertGreater(plan['estimated_bytes'], 0)

    def test_preview_reports_name_collisions_without_resolving_them(self):
        first = self.build('a', [('Alpha', 'a@e.invalid')], dossier_name='Ledger')
        second = self.build('b', [('Beta', 'b@e.invalid')], dossier_name='Ledger')
        plan = consolidate.preview([first, second])
        self.assertIn('dossiers', plan['collisions'])
        names = [collision['name'] for collision in plan['collisions']['dossiers']]
        self.assertTrue(any('Ledger' in name for name in names))
        self.assertTrue(any('never merged silently' in warning
                            for warning in plan['warnings']))

    def test_preview_refuses_a_destination_inside_a_source(self):
        root = self.build('a', [('Alpha', 'a@e.invalid')])
        with self.assertRaises(consolidate.ConsolidationError):
            consolidate.preview([root], root / 'nested')
        with self.assertRaises(consolidate.ConsolidationError):
            consolidate.preview([root], self.base)

    def test_preview_reports_insufficient_space(self):
        root = self.build('a', [('Alpha', 'a@e.invalid')], documents=1)
        plan = consolidate.preview([root], self.base / 'merged', free_bytes=1)
        self.assertFalse(plan['sufficient'])

    def test_preview_fails_when_nothing_is_readable(self):
        empty = self.base / 'empty'
        empty.mkdir()
        with self.assertRaises(consolidate.ConsolidationError):
            consolidate.preview([empty])

    def test_preview_creates_nothing(self):
        root = self.build('a', [('Alpha', 'a@e.invalid')])
        destination = self.base / 'merged'
        consolidate.preview([root], destination)
        self.assertFalse(destination.exists())


class CliTests(ArchiveBuilder):
    def test_cli_inspect_and_preview(self):
        from hb_engine import dispatch as dispatch_module
        root = self.build('a', [('Alpha', 'a@e.invalid')])
        with mock.patch('builtins.print') as printed:
            self.assertEqual(dispatch_module.main(
                ['--archive', str(root), 'consolidate', 'inspect', str(root)]), 0)
            self.assertEqual(dispatch_module.main(
                ['--archive', str(root), 'consolidate', 'preview', str(root),
                 '--out', str(self.base / 'merged')]), 0)
        payloads = [json.loads(call.args[0]) for call in printed.call_args_list
                    if call.args and isinstance(call.args[0], str)]
        self.assertTrue(any('totals' in payload for payload in payloads))
        self.assertTrue(any('estimated_bytes' in payload for payload in payloads))

    def test_cli_reports_an_unreadable_source(self):
        from hb_engine import dispatch as dispatch_module
        empty = self.base / 'empty'
        empty.mkdir()
        with mock.patch('builtins.print'):
            self.assertEqual(dispatch_module.main(
                ['--archive', str(empty), 'consolidate', 'preview', str(empty)]), 1)


if __name__ == '__main__':
    unittest.main()
