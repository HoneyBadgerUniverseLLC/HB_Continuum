# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Thematic scan: a topic's matches, bucketed by year."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from hb_engine import themes
from hb_engine.dispatch import Archive


def message(subject, message_id, date):
    return (f'From: a@example.invalid\r\nSubject: {subject}\r\nDate: {date}\r\n'
            f'Message-ID: <{message_id}>\r\n\r\nBody of {subject}').encode()


class ThemeFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'archive'
        archive = Archive(self.root)
        for subject, message_id, date in (
                ('Project launch', 'one@e', 'Tue, 14 Mar 2023 09:15:00 +0000'),
                ('Project pause', 'two@e', 'Tue, 14 Mar 2024 09:15:00 +0000'),
                ('Project revival', 'three@e', 'Tue, 14 Mar 2024 10:15:00 +0000'),
                ('Unrelated garden note', 'four@e', 'Tue, 14 Mar 2025 09:15:00 +0000')):
            archive.ingest(message(subject, message_id, date))
        archive.db.close()


class ScanTests(ThemeFixture):
    def test_scan_groups_matches_by_year(self):
        report = themes.scan(self.root, 'project')
        self.assertEqual(report['total_matches'], 3)
        self.assertEqual(report['by_year'],
                         [{'year': 2023, 'count': 1}, {'year': 2024, 'count': 2}])
        self.assertEqual(report['earliest_year'], 2023)
        self.assertEqual(report['latest_year'], 2024)
        self.assertEqual(report['undated'], 0)
        self.assertFalse(report['bounded'])

    def test_records_carry_identifiers_for_citation(self):
        report = themes.scan(self.root, 'project')
        self.assertEqual(len(report['records']), 3)
        self.assertTrue(all(item['id'] and item['source'] for item in report['records']))
        self.assertIn('never included', report['note'])

    def test_an_empty_topic_is_refused(self):
        with self.assertRaises(themes.ThemeError):
            themes.scan(self.root, '   ')

    def test_no_matches_is_an_empty_scan_not_an_error(self):
        report = themes.scan(self.root, 'garden')
        self.assertEqual(report['total_matches'], 1)
        report = themes.scan(self.root, 'quasar')
        self.assertEqual(report['total_matches'], 0)
        self.assertEqual(report['by_year'], [])
        self.assertEqual(report['records'], [])

    def test_a_date_range_narrows_the_scan(self):
        report = themes.scan(self.root, 'project', after='2024-01-01')
        self.assertEqual(report['total_matches'], 2)
        self.assertEqual(report['by_year'], [{'year': 2024, 'count': 2}])

    def test_sources_can_be_restricted(self):
        report = themes.scan(self.root, 'project', sources=('facebook',))
        self.assertEqual(report['total_matches'], 0)

    def test_the_scan_is_bounded(self):
        report = themes.scan(self.root, 'project', limit=1)
        self.assertEqual(report['retrieved'], 1)
        self.assertTrue(report['bounded'])

    def test_undated_records_are_counted_separately(self):
        archive = Archive(self.root)
        raw = (b'From: b@example.invalid\r\nSubject: Project undated\r\n\r\n'
               b'no date here, just the word project')
        archive.ingest(raw)
        archive.db.close()
        report = themes.scan(self.root, 'project')
        self.assertGreaterEqual(report['undated'], 1)


class CliTests(ThemeFixture):
    def run_cli(self, *argv):
        from hb_engine import dispatch
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = dispatch.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_cli_scan(self):
        code, out, err = self.run_cli('--archive', str(self.root), 'themes',
                                      'scan', 'project')
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report['total_matches'], 3)
        self.assertEqual([bucket['year'] for bucket in report['by_year']],
                         [2023, 2024])

    def test_cli_rejects_an_empty_query(self):
        code, _, err = self.run_cli('--archive', str(self.root), 'themes', 'scan', '')
        self.assertEqual(code, 1)
        self.assertIn('non-empty', err)
