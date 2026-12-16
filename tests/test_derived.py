# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Saved derived research and deterministic chronology."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from hb_engine import derived
from hb_engine.dispatch import Archive
from hb_engine.research import Research


def message(subject, message_id, date='Tue, 14 Mar 2023 09:15:00 +0000'):
    return (f'From: a@example.invalid\r\nSubject: {subject}\r\nDate: {date}\r\n'
            f'Message-ID: <{message_id}>\r\n\r\nBody of {subject}').encode()


class DerivedFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'archive'
        archive = Archive(self.root)
        self.first = archive.ingest(message('Older', 'one@example.invalid',
                                           'Tue, 14 Mar 2023 09:15:00 +0000'))
        self.second = archive.ingest(message('Newer', 'two@example.invalid',
                                            'Wed, 15 Mar 2023 09:15:00 +0000'))
        archive.db.close()
        self.archive = Archive(self.root)
        self.research = Research(self.archive)
        self.addCleanup(self.research.close)
        self.addCleanup(self.archive.close)

    def db(self):
        return self.research.db


class SaveTests(DerivedFixture):
    def test_saved_analysis_keeps_its_provenance_and_is_marked_derived(self):
        record = derived.save(
            self.db(), 'What happened in March?', 'Two things happened.',
            model_name='llama3', provider='ollama',
            scope={'sources': ['email'], 'after': '2023-03-01'},
            sources=[{'record_id': self.first, 'type': 'email'}],
            citations=[{'record_id': self.first, 'title': 'Older'}])
        self.assertEqual(record['kind'], 'derived')
        self.assertFalse(record['is_evidence'])
        self.assertEqual(record['model_name'], 'llama3')
        self.assertEqual(record['provider'], 'ollama')
        self.assertEqual(len(record['sources']), 1)
        self.assertEqual(record['citations'][0]['title'], 'Older')
        self.assertTrue(record['generated_at'])

    def test_question_and_analysis_are_required(self):
        with self.assertRaises(derived.DerivedError):
            derived.save(self.db(), '', 'text')
        with self.assertRaises(derived.DerivedError):
            derived.save(self.db(), 'question', '   ')

    def test_unknown_fields_are_refused_rather_than_coerced(self):
        with self.assertRaises(derived.DerivedError):
            derived.save(self.db(), 'q', 'a', sources='not a list')
        with self.assertRaises(derived.DerivedError):
            derived.save(self.db(), 'q', 'a', scope={'k': object()})

    def test_listing_is_newest_first(self):
        derived.save(self.db(), 'First question', 'First analysis',
                     generated_at='2023-03-01T00:00:00+00:00')
        derived.save(self.db(), 'Second question', 'Second analysis',
                     generated_at='2023-04-01T00:00:00+00:00')
        titles = [item['question'] for item in derived.list_derived(self.db())]
        self.assertEqual(titles, ['Second question', 'First question'])


class CorrectionTests(DerivedFixture):
    def test_corrections_are_kept_beside_the_generated_text(self):
        record = derived.save(self.db(), 'q', 'The model said this.')
        corrected = derived.add_correction(self.db(), record['id'],
                                           'It was actually in April.')
        self.assertEqual(corrected['analysis'], 'The model said this.')
        self.assertIn('actually in April', corrected['corrections'])
        again = derived.add_correction(self.db(), record['id'], 'And add this.')
        self.assertIn('It was actually in April.', again['corrections'])
        self.assertIn('And add this.', again['corrections'])

    def test_deleting_removes_it(self):
        record = derived.save(self.db(), 'q', 'a')
        derived.delete(self.db(), record['id'])
        self.assertEqual(derived.list_derived(self.db()), [])
        with self.assertRaises(derived.DerivedError):
            derived.get(self.db(), record['id'])


class ExportTests(DerivedFixture):
    def test_export_states_plainly_that_it_is_not_evidence(self):
        record = derived.save(self.db(), 'What happened?', 'An analysis.',
                              model_name='llama3', provider='ollama',
                              citations=[{'record_id': self.first, 'title': 'Older'}])
        markdown = derived.export_markdown(record)
        self.assertIn('Derived research', markdown)
        self.assertIn('Not evidence', markdown)
        self.assertIn('llama3', markdown)
        self.assertIn('Older', markdown)
        self.assertIn('## Analysis', markdown)

    def test_export_includes_corrections_when_present(self):
        record = derived.save(self.db(), 'q', 'An analysis.')
        corrected = derived.add_correction(self.db(), record['id'], 'A correction.')
        markdown = derived.export_markdown(corrected)
        self.assertIn('## Corrections', markdown)
        self.assertIn('A correction.', markdown)


class ChronologyTests(DerivedFixture):
    def test_records_are_returned_in_date_order_with_identifiers(self):
        report = derived.chronology(self.root)
        self.assertEqual(report['count'], 2)
        self.assertEqual([item['title'] for item in report['records']],
                         ['Older', 'Newer'])
        self.assertEqual(report['records'][0]['record_id'], self.first)
        self.assertTrue(all(item['is_evidence'] for item in report['records']))
        self.assertIn('derived research is never part', report['note'])

    def test_date_range_filters_records(self):
        report = derived.chronology(self.root, after='2023-03-15T00:00:00+00:00')
        self.assertEqual([item['title'] for item in report['records']], ['Newer'])
        report = derived.chronology(self.root, before='2023-03-15T00:00:00+00:00')
        self.assertEqual([item['title'] for item in report['records']], ['Older'])

    def test_descending_order(self):
        report = derived.chronology(self.root, order='desc')
        self.assertEqual([item['title'] for item in report['records']],
                         ['Newer', 'Older'])

    def test_epoch_input_is_accepted(self):
        report = derived.chronology(self.root, after=1_678_000_000)
        self.assertGreaterEqual(report['count'], 1)

    def test_bad_date_is_refused(self):
        with self.assertRaises(derived.DerivedError):
            derived.chronology(self.root, after='last tuesday')

    def test_sources_can_be_restricted(self):
        report = derived.chronology(self.root, sources=('facebook',))
        self.assertEqual(report['count'], 0)


class CliTests(DerivedFixture):
    def run_cli(self, *argv):
        from hb_engine import dispatch
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = dispatch.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_cli_save_list_correct_export(self):
        analysis = Path(self.tmp.name) / 'analysis.md'
        analysis.write_text('The model said this.', encoding='utf-8')
        code, out, err = self.run_cli('--archive', str(self.root), 'derived', 'save',
                                      'What happened?', str(analysis),
                                      '--model', 'llama3', '--provider', 'ollama')
        self.assertEqual(code, 0, err)
        research_id = json.loads(out)['id']
        code, out, err = self.run_cli('--archive', str(self.root), 'derived', 'list')
        self.assertEqual(code, 0, err)
        self.assertEqual(len(json.loads(out)), 1)
        code, out, err = self.run_cli('--archive', str(self.root), 'derived', 'correct',
                                      str(research_id), 'A correction.')
        self.assertEqual(code, 0, err)
        code, out, err = self.run_cli('--archive', str(self.root), 'derived', 'export',
                                      str(research_id))
        self.assertEqual(code, 0, err)
        self.assertIn('Not evidence', out)
        self.assertIn('A correction.', out)

    def test_cli_chronology(self):
        code, out, err = self.run_cli('--archive', str(self.root), 'chronology')
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report['count'], 2)
