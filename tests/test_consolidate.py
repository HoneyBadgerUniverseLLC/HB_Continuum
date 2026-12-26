# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Read-only inspection and consolidation planning for several archives."""
import contextlib
import io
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

    def test_inspect_equal_count_substituted_message_fails(self):
        root = self.build('one', [('Alpha', 'a@e.invalid'), ('Beta', 'b@e.invalid')])
        other = self.build('other', [('Gamma', 'c@e.invalid')])
        next((root / 'raw').glob('*.eml')).unlink()
        source = next((other / 'raw').glob('*.eml'))
        (root / 'raw' / source.name).write_bytes(source.read_bytes())
        report = consolidate.inspect_source(root)
        self.assertEqual(report['raw_files'], report['messages'])
        self.assertEqual(report['missing_raw'], 1)
        self.assertEqual(report['unexpected_raw'], 1)
        destination = self.base / 'merged'
        with self.assertRaisesRegex(consolidate.ConsolidationError, 'sources are not ready'):
            consolidate.execute([root], destination, approve=lambda plan: True)
        self.assertFalse(destination.exists())

    def test_inspect_missing_raw_directory_is_read_only(self):
        root = self.build('one', [('Alpha', 'a@e.invalid')])
        for path in (root / 'raw').iterdir():
            path.unlink()
        (root / 'raw').rmdir()
        report = consolidate.inspect_source(root)
        self.assertEqual(report['missing_raw'], 1)
        self.assertFalse((root / 'raw').exists())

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


def research_material(root, dossier_name='Ledger', journal_title='First note'):
    """Add a journal entry, a collection and a dossier to an archive."""
    from hb_engine import dossier as dossier_module
    archive = Archive(root)
    research = Research(archive)
    try:
        entry_id = research.journal_create(journal_title, 'Body of the note')['id']
        collection_id = research.collection_create('General', 'Evidence')['id']
        first = archive.db.execute('SELECT hash FROM messages LIMIT 1').fetchone()
        if first is not None:
            research.collection_add(collection_id, 'email', first[0], note='seen')
        dossier_id = dossier_module.create(research.db, dossier_name)['id']
        dossier_module.add_item(research.db, dossier_id, 'journal', str(entry_id),
                                quote='Body of the note', note='investigator note')
        return {'entry_id': entry_id, 'collection_id': collection_id,
                'dossier_id': dossier_id}
    finally:
        research.close()
        archive.db.close()


class ExecuteTests(ArchiveBuilder):
    def approve(self, plan):
        self.approved = plan
        return True

    def test_execute_merges_sources_and_deduplicates_messages(self):
        first = self.build('a', [('Shared', 'shared@e.invalid'), ('Only A', 'a@e.invalid')])
        second = self.build('b', [('Shared', 'shared@e.invalid'), ('Only B', 'b@e.invalid')])
        destination = self.base / 'merged'
        report = consolidate.execute([first, second], destination, approve=self.approve)
        self.assertTrue(report['ok'], report['problems'])
        self.assertEqual(report['status'], 'complete')
        self.assertEqual(report['coverage']['messages'], 3)
        self.assertEqual(report['coverage']['message_index'], 3)
        self.assertIsNotNone(self.approved)
        again = consolidate.inspect_source(destination)
        self.assertEqual(again['messages'], 3)
        self.assertEqual(again['problems'], [])
        # identical bytes are stored once even though two sources carried them
        self.assertLessEqual(again['objects'], report['objects']['objects'])

    def test_execute_finds_merged_content_by_search(self):
        first = self.build('a', [('Unique Alpha', 'a@e.invalid')])
        second = self.build('b', [('Unique Bravo', 'b@e.invalid')])
        destination = self.base / 'merged'
        consolidate.execute([first, second], destination, approve=self.approve)
        from hb_engine import unified
        hits = unified.search_unified(destination, 'Unique')
        self.assertEqual(len(hits), 2)

    def test_execute_requires_approval_and_writes_nothing_when_declined(self):
        first = self.build('a', [('Alpha', 'a@e.invalid')])
        destination = self.base / 'merged'
        with self.assertRaises(consolidate.ConsolidationError):
            consolidate.execute([first], destination)
        with self.assertRaises(consolidate.ConsolidationError):
            consolidate.execute([first], destination, approve=lambda plan: False)
        self.assertFalse(destination.exists())

    def test_execute_refuses_a_destination_that_holds_another_archive(self):
        first = self.build('a', [('Alpha', 'a@e.invalid')])
        other = self.build('b', [('Beta', 'b@e.invalid')])
        with self.assertRaises(consolidate.ConsolidationError):
            consolidate.execute([first], other, approve=self.approve)
        with self.assertRaises(consolidate.ConsolidationError):
            consolidate.execute([first], first / 'nested', approve=self.approve)

    def test_execute_refuses_a_non_empty_directory(self):
        first = self.build('a', [('Alpha', 'a@e.invalid')])
        destination = self.base / 'busy'
        destination.mkdir()
        (destination / 'notes.txt').write_text('mine', encoding='utf-8')
        with self.assertRaises(consolidate.ConsolidationError):
            consolidate.execute([first], destination, approve=self.approve)

    def test_execute_never_writes_to_the_sources(self):
        first = self.build('a', [('Alpha', 'a@e.invalid')], documents=1)
        before = {path: path.stat().st_mtime_ns
                  for path in first.rglob('*') if path.is_file()}
        consolidate.execute([first], self.base / 'merged', approve=self.approve)
        after = {path: path.stat().st_mtime_ns
                 for path in first.rglob('*') if path.is_file()}
        self.assertEqual(before, after)

    def test_execute_carries_research_material_and_remaps_ids(self):
        first = self.build('a', [('Alpha', 'a@e.invalid')])
        research_material(first, dossier_name='Ledger', journal_title='Only note')
        destination = self.base / 'merged'
        report = consolidate.execute([first], destination, approve=self.approve)
        self.assertTrue(report['ok'], report['problems'])
        archive = Archive(destination)
        research = Research(archive)
        try:
            entries = research.journal_list()
            self.assertEqual([entry['title'] for entry in entries], ['Only note'])
            from hb_engine import dossier as dossier_module
            dossiers = dossier_module.list_dossiers(research.db)
            self.assertEqual([item['name'] for item in dossiers], ['Ledger'])
            items = dossier_module.items(research.db, dossiers[0]['id'])
            self.assertEqual(len(items), 1)
            # the journal reference must point at the copy that exists here
            self.assertEqual(str(items[0]['record_id']), str(entries[0]['id']))
        finally:
            research.close()
            archive.close()

    def test_execute_keeps_same_named_dossiers_apart(self):
        first = self.build('a', [('Alpha', 'a@e.invalid')])
        second = self.build('b', [('Beta', 'b@e.invalid')])
        research_material(first, dossier_name='Ledger', journal_title='Note A')
        research_material(second, dossier_name='Ledger', journal_title='Note B')
        destination = self.base / 'merged'
        report = consolidate.execute([first, second], destination, approve=self.approve)
        self.assertTrue(report['ok'], report['problems'])
        from hb_engine import dossier as dossier_module
        archive = Archive(destination)
        research = Research(archive)
        try:
            names = [item['name'] for item in dossier_module.list_dossiers(research.db)]
            self.assertEqual(len(names), 2, names)
            self.assertIn('Ledger', names)
            self.assertTrue(any(name != 'Ledger' for name in names))
            entries = [entry['title'] for entry in research.journal_list()]
            self.assertEqual(sorted(entries), ['Note A', 'Note B'])
        finally:
            research.close()
            archive.close()

    def test_execute_resumes_an_interrupted_migration_without_duplicating(self):
        first = self.build('a', [('Alpha', 'a@e.invalid'), ('Bravo', 'b@e.invalid')])
        second = self.build('b', [('Charlie', 'c@e.invalid')])
        destination = self.base / 'merged'
        calls = []

        def progress(stage, source, counts):
            calls.append(stage)
            if stage == 'catalog':
                raise RuntimeError('interrupted on purpose')

        with self.assertRaises(RuntimeError):
            consolidate.execute([first, second], destination, approve=self.approve,
                                progress=progress)
        self.assertIn('catalog', calls)
        report = consolidate.execute([first, second], destination, approve=self.approve)
        self.assertTrue(report['ok'], report['problems'])
        self.assertTrue(report['resumed'])
        self.assertEqual(report['coverage']['messages'], 3)

    def test_validate_missing_required_database_fails(self):
        first = self.build('a', [('Alpha', 'a@e.invalid')])
        destination = self.base / 'merged'
        consolidate.execute([first], destination, approve=self.approve)
        (destination / 'research.sqlite3').unlink()
        report = consolidate.validate(destination, self.approved)
        self.assertFalse(report['ok'])
        self.assertTrue(any('research.sqlite3' in msg for msg in report['problems']))
        self.assertFalse((destination / 'research.sqlite3').exists())

    def test_validate_corrupt_raw_message_fails(self):
        first = self.build('a', [('Alpha', 'a@e.invalid')])
        destination = self.base / 'merged'
        consolidate.execute([first], destination, approve=self.approve)
        raw = next((destination / 'raw').glob('*.eml'))
        raw.write_bytes(b'synthetic corruption')
        report = consolidate.validate(destination, self.approved)
        self.assertFalse(report['ok'])
        self.assertTrue(any('failed verification' in msg for msg in report['problems']))

    def test_validate_equal_count_wrong_identity_fails(self):
        first = self.build('a', [('Alpha', 'a@e.invalid')])
        other = self.build('b', [('Bravo', 'b@e.invalid')])
        destination = self.base / 'merged'
        consolidate.execute([first], destination, approve=self.approve)
        wrong_plan = consolidate.preview([other], destination)
        report = consolidate.validate(destination, wrong_plan)
        self.assertFalse(report['ok'])
        self.assertIn('message identities differ from approved plan', report['problems'])

    def test_resume_changed_source_content_refused(self):
        first = self.build('a', [('Alpha', 'a@e.invalid')])
        destination = self.base / 'merged'
        def interrupt(*args):
            raise RuntimeError('synthetic interruption')
        with self.assertRaises(RuntimeError):
            consolidate.execute([first], destination, approve=self.approve, progress=interrupt)
        archive = Archive(first)
        try:
            archive.ingest(message('Bravo', 'b@e.invalid'))
        finally:
            archive.db.close()
        with self.assertRaisesRegex(consolidate.ConsolidationError, 'plan changed'):
            consolidate.execute([first], destination, approve=self.approve)

    def test_resume_same_message_count_modified_source_metadata_refused(self):
        first = self.build('a', [('Alpha', 'a@e.invalid')])
        destination = self.base / 'merged'
        def interrupt(*args):
            raise RuntimeError('synthetic interruption')
        with self.assertRaises(RuntimeError):
            consolidate.execute([first], destination, approve=self.approve, progress=interrupt)
        # Change research metadata without changing message or object counts.
        research_material(first)
        with self.assertRaisesRegex(consolidate.ConsolidationError, 'plan changed'):
            consolidate.execute([first], destination, approve=self.approve)

    def test_source_change_during_approval_refused(self):
        first = self.build('a', [('Alpha', 'a@e.invalid')])
        destination = self.base / 'merged'
        def modify_source(plan):
            research_material(first)
            return True
        with self.assertRaisesRegex(consolidate.ConsolidationError, 'source revision changed'):
            consolidate.execute([first], destination, approve=modify_source)
        self.assertFalse(destination.exists())

    def test_resume_completed_destination_refused(self):
        first = self.build('a', [('Alpha', 'a@e.invalid')])
        destination = self.base / 'merged'
        consolidate.execute([first], destination, approve=self.approve)
        with self.assertRaisesRegex(consolidate.ConsolidationError, 'completed consolidation'):
            consolidate.execute([first], destination, approve=self.approve)

    def test_cancel_after_messages_does_not_copy_later_stages_and_resumes(self):
        import threading
        source = self.build('a', [('Alpha', 'a@e.invalid')], documents=1)
        destination = self.base / 'merged'
        stop = threading.Event()
        stages = []
        def progress(stage, source, counts):
            stages.append(stage)
            stop.set()
        result = consolidate.execute([source], destination, approve=self.approve,
                                     progress=progress, cancel_event=stop)
        self.assertEqual(result['status'], 'cancelled')
        self.assertEqual(stages, ['messages'])
        self.assertEqual(len(result['completed']), 1)
        resumed = consolidate.execute([source], destination, approve=self.approve)
        self.assertTrue(resumed['ok'], resumed['problems'])
        self.assertEqual(resumed['coverage']['messages'], 1)

    def test_execute_records_that_the_destination_is_not_active(self):
        first = self.build('a', [('Alpha', 'a@e.invalid')])
        report = consolidate.execute([first], self.base / 'merged', approve=self.approve)
        self.assertIn('NOT the active archive', report['next_step'])
        self.assertFalse(report['encrypted'])

    def test_execute_into_an_encrypted_destination(self):
        from hb_engine import db, encryption
        from hb_engine import objects_crypto
        if not db.encryption_available() or not objects_crypto.available():
            self.skipTest('sqlcipher3 and cryptography are required')
        first = self.build('a', [('Secret Alpha', 'a@e.invalid')], documents=1)
        destination = self.base / 'sealed'
        report = consolidate.execute([first], destination, approve=self.approve,
                                     encrypt=True, password='a long enough passphrase')
        self.assertTrue(report['ok'], report['problems'])
        self.assertTrue(report['encrypted'])
        encryption.lock(destination)
        locked = consolidate.inspect_source(destination)
        self.assertTrue(locked['locked'])
        self.assertFalse(locked['readable'])
        self.assertTrue(consolidate.inspect_source(
            destination, 'a long enough passphrase')['readable'])
        for path in destination.rglob('*'):
            if path.is_file() and path.suffix in ('.sqlite3', '.eml', '.txt'):
                self.assertNotIn(b'Secret Alpha', path.read_bytes(), path)

    def test_execute_rejects_a_locked_source(self):
        from hb_engine import db, encryption
        if not db.encryption_available():
            self.skipTest('sqlcipher3 is not installed')
        root = self.base / 'sealed-source'
        encryption.create(root, 'a long enough passphrase')
        try:
            archive = Archive(root)
            try:
                archive.ingest(message('Locked', 'l@e.invalid'))
            finally:
                archive.db.close()
        finally:
            encryption.lock(root)
        with self.assertRaises(consolidate.ConsolidationError):
            consolidate.execute([root], self.base / 'merged', approve=self.approve)

    def test_execute_refuses_a_destination_without_room(self):
        first = self.build('a', [('Alpha', 'a@e.invalid')])
        destination = self.base / 'merged'
        with self.assertRaises(consolidate.ConsolidationError):
            consolidate.execute([first], destination, approve=self.approve,
                                free_bytes=1)
        self.assertFalse(destination.exists())

    def test_execute_writes_no_plaintext_metadata_files(self):
        first = self.build('a', [('Alpha', 'a@e.invalid')])
        destination = self.base / 'merged'
        consolidate.execute([first], destination, approve=self.approve)
        stray = [path.name for path in destination.glob('*.json')]
        self.assertEqual(stray, [])


class ExecuteCliTests(ArchiveBuilder):
    def run_cli(self, *argv):
        from hb_engine import dispatch
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = dispatch.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_cli_execute_builds_a_new_archive(self):
        first = self.build('a', [('Alpha', 'a@e.invalid')])
        destination = self.base / 'merged'
        code, out, err = self.run_cli('consolidate', 'execute', str(first),
                                      '--out', str(destination), '--yes')
        self.assertEqual(code, 0, err)
        self.assertIn('messages', out)
        self.assertTrue((destination / 'archive.sqlite3').is_file())
        self.assertIn('messages a', err)

    def test_cli_execute_without_approval_writes_nothing(self):
        first = self.build('a', [('Alpha', 'a@e.invalid')])
        destination = self.base / 'merged'
        with mock.patch('builtins.input', return_value='n'):
            code, _, err = self.run_cli('consolidate', 'execute', str(first),
                                        '--out', str(destination))
        self.assertEqual(code, 1)
        self.assertIn('not approved', err)
        self.assertFalse(destination.exists())
