# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""One survey-and-import entry point for mixed inputs."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from hb_engine import intake
from hb_engine.dispatch import Archive


def message(subject, message_id, body='Body'):
    return (f'From: a@example.invalid\r\nSubject: {subject}\r\n'
            f'Date: Tue, 14 Mar 2023 09:15:00 +0000\r\n'
            f'Message-ID: <{message_id}>\r\n\r\n{body}').encode()


class IntakeFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / 'archive'
        self.mail = self.base / 'mail'
        self.mail.mkdir()
        self.export = self.base / 'export'
        (self.export / 'your_activity_across_facebook' / 'posts').mkdir(parents=True)
        (self.export / 'documents').mkdir()

    def write_emails(self, names=('first', 'second')):
        for index, name in enumerate(names):
            (self.mail / f'{name}.eml').write_bytes(
                message(name.title(), f'{name}@example.invalid'))

    def write_facebook(self, posts=2):
        (self.export / 'your_activity_across_facebook' / 'posts' /
         'your_posts_1.json').write_text(json.dumps([
            {'timestamp': 1700000000 + index,
             'data': [{'post': f'Authored status {index}'}]} for index in range(posts)]))
        (self.export / 'friends.json').write_text(json.dumps(['Ann', 'Bob']))

    def write_documents(self):
        (self.export / 'documents' / 'note.txt').write_text('a plain text document')
        (self.export / 'documents' / 'scan.xyz').write_bytes(b'\x00\x01binary payload')


class SurveyTests(IntakeFixture):
    def test_survey_classifies_every_group_without_writing(self):
        self.write_emails()
        self.write_facebook()
        self.write_documents()
        report = intake.survey([str(self.mail), str(self.export)], self.root)
        self.assertEqual(report['files_discovered'], 6)
        self.assertEqual(report['groups']['email'], 2)
        self.assertEqual(report['groups']['facebook'], 2)
        self.assertEqual(report['groups']['documents'], 2)
        self.assertGreater(report['source_bytes'], 0)
        self.assertFalse(self.root.exists(), 'surveying must not create the archive')

    def test_survey_separates_preservation_from_index_coverage(self):
        self.write_facebook()
        self.write_documents()
        report = intake.survey([str(self.export)], self.root)
        self.assertEqual(report['storage_mode'], 'Preserve')
        self.assertTrue(report['preservation']['would_preserve_every_discovered_file'])
        # friends.json is preserved with the export but cannot be indexed
        self.assertEqual(report['index_coverage']['facebook']['licensed_to_index'], 2)
        self.assertGreaterEqual(report['index_coverage']['facebook']['not_indexable'], 2)
        self.assertEqual(report['index_coverage']['documents']['supported_files'], 1)
        self.assertEqual(report['index_coverage']['documents']['unsupported_files'], 1)

    def test_survey_estimates_storage_and_room(self):
        self.write_emails()
        report = intake.survey([str(self.mail)], self.root)
        estimate = report['preservation']['estimate']
        self.assertEqual(estimate['files'], 2)
        self.assertEqual(report['estimated_additional_bytes'], estimate['additional_bytes'])
        self.assertIsNotNone(report['free_bytes'])
        self.assertTrue(report['sufficient'])

    def test_reference_mode_promises_no_additional_storage(self):
        self.write_emails()
        report = intake.survey([str(self.mail)], self.root, storage_mode='Reference')
        self.assertEqual(report['estimated_additional_bytes'], 0)
        self.assertFalse(report['preservation']['would_preserve_every_discovered_file'])

    def test_unsupported_formats_are_named_with_a_reason(self):
        (self.base / 'export.zip').write_bytes(b'PK\x03\x04')
        report = intake.survey([str(self.base / 'export.zip')], self.root)
        self.assertEqual(report['unsupported_count'], 1)
        self.assertIn('extract', report['unsupported'][0]['reason'])

    def test_a_missing_input_is_reported_not_ignored(self):
        report = intake.survey([str(self.base / 'nowhere')], self.root)
        self.assertEqual(report['files_discovered'], 0)
        self.assertTrue(any('not found' in problem for problem in report['problems']))

    def test_symlinks_are_refused(self):
        self.write_emails(names=('one',))
        link = self.base / 'link.eml'
        link.symlink_to(self.mail / 'one.eml')
        report = intake.survey([str(link)], self.root)
        self.assertEqual(report['files_discovered'], 0)
        self.assertTrue(any('symbolic link' in problem for problem in report['problems']))

    def test_empty_input_is_refused(self):
        with self.assertRaises(intake.IntakeError):
            intake.survey([], self.root)


class RunTests(IntakeFixture):
    def test_run_imports_every_group_and_reports_separate_counts(self):
        self.write_emails()
        self.write_facebook()
        self.write_documents()
        report = intake.run([str(self.mail), str(self.export)], self.root)
        self.assertEqual(report['status'], 'ok')
        totals = report['totals']
        self.assertEqual(totals['files'], 6)
        self.assertEqual(totals['indexed_records'], 5)
        self.assertGreaterEqual(totals['preserved_objects'], 5)
        self.assertGreaterEqual(totals['unsupported'], 1)
        archive = Archive(self.root)
        try:
            self.assertEqual(
                archive.db.execute('SELECT count(*) FROM messages').fetchone()[0], 2)
        finally:
            archive.db.close()

    def test_every_discovered_file_is_preserved_even_when_unindexable(self):
        self.write_documents()
        report = intake.run([str(self.export / 'documents')], self.root)
        self.assertEqual(report['totals']['files'], 2)
        self.assertEqual(report['totals']['unsupported'], 1)
        from hb_engine import preserve
        coverage = preserve.coverage(self.root)
        self.assertEqual(coverage['objects'], 2)
        self.assertGreaterEqual(coverage['preserved_only_associations'], 1)

    def test_second_run_reports_duplicates_instead_of_reimporting(self):
        self.write_emails()
        intake.run([str(self.mail)], self.root)
        again = intake.run([str(self.mail)], self.root)
        self.assertEqual(again['totals']['indexed_records'], 0)
        self.assertEqual(again['totals']['duplicates'], 2)

    def test_cancellation_keeps_what_was_imported(self):
        self.write_emails(names=('one', 'two', 'three'))

        class Stop:
            def __init__(self):
                self.calls = 0

            def is_set(self):
                self.calls += 1
                return self.calls > 1

        report = intake.run([str(self.mail)], self.root, cancel_event=Stop())
        self.assertEqual(report['status'], 'cancelled')
        archive = Archive(self.root)
        try:
            imported = archive.db.execute('SELECT count(*) FROM messages').fetchone()[0]
        finally:
            archive.db.close()
        self.assertGreaterEqual(imported, 1)
        self.assertLessEqual(imported, 2)

    def test_document_importer_cancellation_propagates(self):
        from unittest.mock import patch
        from hb_engine import documents
        self.write_documents()
        original = documents.import_files

        def cancelled(*args, **kwargs):
            result = original(*args, **kwargs)
            result['cancelled'] = True
            return result

        with patch.object(documents, 'import_files', side_effect=cancelled):
            report = intake.run([str(self.export / 'documents')], self.root)
        self.assertTrue(report['cancelled'])
        self.assertEqual(report['status'], 'cancelled')

    def test_document_import_errors_need_attention(self):
        from unittest.mock import patch
        from hb_engine import documents
        self.write_documents()
        original = documents.import_files

        def incomplete(*args, **kwargs):
            result = original(*args, **kwargs)
            result['errors'].append({'error': 'synthetic import failure'})
            return result

        with patch.object(documents, 'import_files', side_effect=incomplete):
            report = intake.run([str(self.export / 'documents')], self.root)
        self.assertEqual(report['status'], 'needs_attention')
        self.assertTrue(report['totals']['errors'])

    def test_run_never_touches_the_source_files(self):
        self.write_emails()
        before = {path: path.stat().st_mtime_ns
                  for path in self.base.rglob('*') if path.is_file()}
        intake.run([str(self.mail)], self.root)
        after = {path: path.stat().st_mtime_ns
                 for path in self.base.rglob('*') if path.is_file()}
        for path, stamp in before.items():
            self.assertEqual(stamp, after[path], path)


class CliTests(IntakeFixture):
    def run_cli(self, *argv):
        from hb_engine import dispatch
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = dispatch.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_cli_survey_writes_nothing(self):
        self.write_emails()
        code, out, err = self.run_cli('--archive', str(self.root), 'intake',
                                      'survey', str(self.mail))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)['groups']['email'], 2)
        self.assertFalse(self.root.exists())

    def test_cli_run_imports(self):
        self.write_emails()
        code, out, err = self.run_cli('--archive', str(self.root), 'intake',
                                      'run', str(self.mail))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)['totals']['indexed_records'], 2)


class IpcTests(IntakeFixture):
    def request(self, method, **params):
        from hb_engine.ipc import PROTOCOL_VERSION
        return {'protocol_version': PROTOCOL_VERSION, 'request_id': '1',
                'method': method, 'params': params}

    def server(self):
        from hb_engine.ipc import IPCServer
        return IPCServer(self.root, out=io.StringIO())

    def test_survey_over_ipc_writes_nothing(self):
        self.write_emails()
        response = self.server().handle(self.request('intake_survey',
                                                     paths=[str(self.mail)]))
        self.assertNotIn('error', response, response)
        self.assertEqual(response['result']['groups']['email'], 2)
        self.assertFalse(self.root.exists())

    def test_survey_rejects_bad_parameters(self):
        server = self.server()
        self.assertEqual(
            server.handle(self.request('intake_survey'))['error']['code'],
            'INVALID_PARAMS')
        self.assertEqual(
            server.handle(self.request('intake_survey', paths=[str(self.mail)],
                                       mode='Guess'))['error']['code'],
            'INVALID_PARAMS')

    def test_run_reports_totals(self):
        import time
        self.write_emails()
        server = self.server()
        response = server.handle(self.request('intake_run', paths=[str(self.mail)]))
        self.assertNotIn('error', response, response)
        self.assertTrue(response['result']['job_id'])
        text = ''
        for _ in range(200):
            text = server.out.getvalue()
            if '"job_complete"' in text:
                break
            time.sleep(0.05)
        events = [json.loads(line) for line in text.splitlines() if line.strip()]
        complete = [event for event in events if event.get('event') == 'job_complete']
        self.assertTrue(complete, 'the import job did not report completion')
        totals = complete[-1]['result']['totals']
        self.assertEqual(totals['indexed_records'], 2)
        self.assertEqual(totals['files'], 2)

    def test_run_imports_mbox_messages_separately(self):
        import time
        mbox = self.base / 'two messages.mbox'
        mbox.write_bytes(
            b'From mailbox@example.invalid Mon Jan  1 00:00:00 2024\r\n'
            + message('First', 'm1', 'one')
            + b'\r\n'
            + b'From mailbox@example.invalid Mon Jan  1 00:00:01 2024\r\n'
            + message('Second', 'm2', 'two')
            + b'\r\n')
        server = self.server()
        response = server.handle(self.request('intake_run', paths=[str(mbox)]))
        self.assertNotIn('error', response, response)
        text = ''
        for _ in range(200):
            text = server.out.getvalue()
            if '"job_complete"' in text:
                break
            time.sleep(0.05)
        events = [json.loads(line) for line in text.splitlines() if line.strip()]
        complete = [event for event in events if event.get('event') == 'job_complete']
        self.assertTrue(complete, 'the mbox import job did not report completion')
        totals = complete[-1]['result']['totals']
        self.assertEqual(totals['indexed_records'], 2)
        archive = Archive(self.root)
        try:
            self.assertEqual(
                archive.db.execute('SELECT count(*) FROM messages').fetchone()[0], 2)
        finally:
            archive.db.close()

    def test_run_preserves_comma_and_unicode_paths(self):
        import time
        from hb_engine.catalog import Catalog
        directory = self.base / 'café, comma'
        directory.mkdir()
        (directory / 'note, one.txt').write_text('unicode and comma path')
        server = self.server()
        response = server.handle(self.request('intake_run', paths=[str(directory)]))
        self.assertNotIn('error', response, response)
        text = ''
        for _ in range(200):
            text = server.out.getvalue()
            if '"job_complete"' in text:
                break
            time.sleep(0.05)
        events = [json.loads(line) for line in text.splitlines() if line.strip()]
        complete = [event for event in events if event.get('event') == 'job_complete']
        self.assertTrue(complete, 'the import job did not report completion')
        self.assertEqual(complete[-1]['result']['totals']['indexed_records'], 1)
        catalog = Catalog(self.root)
        try:
            self.assertEqual(catalog.stats()['records'], 1)
        finally:
            catalog.close()
