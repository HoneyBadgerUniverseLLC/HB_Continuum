# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from hb_engine import importers
from hb_engine.dispatch import Archive

ICS = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Example//EN
BEGIN:VEVENT
UID:event-1@example.invalid
SUMMARY:Quarterly review
DTSTART:20240301T090000Z
DTEND:20240301T100000Z
LOCATION:Room 4
DESCRIPTION:Line one\\nLine two
ORGANIZER;CN=Alice Example:mailto:alice@example.invalid
ATTENDEE;CN=Bob:mailto:bob@example.invalid
END:VEVENT
BEGIN:VEVENT
UID:event-2@example.invalid
SUMMARY:All day planning
DTSTART;VALUE=DATE:20240305
END:VEVENT
END:VCALENDAR
"""

VCF = """BEGIN:VCARD
VERSION:3.0
FN:Alice Example
N:Example;Alice;;;
EMAIL;TYPE=INTERNET:alice@example.invalid
TEL:+15550100
END:VCARD
BEGIN:VCARD
VERSION:3.0
FN:Broken Card
EMAIL:not-an-address
END:VCARD
"""

CSV_LOG = """timestamp,text,title,actor,kind,tags
2024-03-01T09:00:00Z,Woke up early,Routine,me,note,daily
2024-03-02T22:30:00Z,Read a chapter,Reading,me,note,books
"""


class ImporterFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / 'archive'
        self.a = Archive(self.root)

    def tearDown(self):
        self.a.db.close()

    def write(self, name, text):
        path = self.base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
        return path

    def digest(self, path):
        return hashlib.sha256(path.read_bytes()).hexdigest()


class IcsImporterTests(ImporterFixture):
    def test_detects_and_previews_without_writing(self):
        path = self.write('calendar.ics', ICS)
        before = self.digest(path)
        importer = importers.IcsCalendarImporter()
        self.assertTrue(importer.detect(path))
        preview = importer.preview(path)
        self.assertEqual(preview.records, 2)
        self.assertTrue(preview.supported)
        self.assertEqual(self.digest(path), before)
        self.assertFalse((self.root / 'catalog.sqlite3').exists())

    def test_ingest_stores_events_with_dates_and_organizer(self):
        path = self.write('calendar.ics', ICS)
        digest = self.digest(path)
        before = path.read_bytes()
        report = importers.IcsCalendarImporter().ingest(
            path, importers.ArchiveContext(self.root))
        self.assertEqual(report.imported, 2)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.digest(path), digest)
        from hb_engine.catalog import Catalog
        catalog = Catalog(self.root)
        try:
            rows = catalog.db.execute(
                'SELECT source_key, record_kind, actor, occurred_at '
                "FROM records WHERE source_type='calendar' ORDER BY occurred_at").fetchall()
        finally:
            catalog.close()
        self.assertEqual(rows[0][0], 'Quarterly review')
        self.assertEqual(rows[0][1], 'event')
        self.assertEqual(rows[0][2], 'Alice Example')
        self.assertEqual(rows[0][3], '2024-03-01T09:00:00+00:00')
        self.assertEqual(rows[1][3], '2024-03-05')

    def test_reimport_is_idempotent(self):
        path = self.write('calendar.ics', ICS)
        importer = importers.IcsCalendarImporter()
        ctx = importers.ArchiveContext(self.root)
        first = importer.ingest(path, ctx)
        second = importer.ingest(path, ctx)
        self.assertEqual(first.imported, 2)
        self.assertEqual(second.imported, 0)
        self.assertEqual(second.duplicates, 2)

    def test_malformed_calendar_is_reported_not_ingested(self):
        path = self.write('broken.ics', 'BEGIN:VCALENDAR\nBEGIN:VEVENT\nSUMMARY:No end\n')
        importer = importers.IcsCalendarImporter()
        preview = importer.preview(path)
        self.assertEqual(preview.records, 0)
        self.assertFalse(preview.supported)

    def test_unreadable_date_is_reported(self):
        broken = ICS.replace('DTSTART:20240301T090000Z', 'DTSTART:not-a-date')
        path = self.write('partial.ics', broken)
        preview = importers.IcsCalendarImporter().preview(path)
        self.assertTrue(any('DTSTART' in warning for warning in preview.warnings))


class VcfImporterTests(ImporterFixture):
    def test_contacts_seed_verified_aliases(self):
        path = self.write('contacts.vcf', VCF)
        importer = importers.VcfContactsImporter()
        self.assertTrue(importer.detect(path))
        report = importer.ingest(path, importers.ArchiveContext(self.root))
        self.assertEqual(report.imported, 2)
        rows = self.a.db.execute(
            'SELECT alias_value, alias_type, confidence FROM entity_aliases '
            'ORDER BY alias_value').fetchall()
        self.assertIn(('alice@example.invalid', 'email', 'verified'), rows)
        self.assertIn(('Alice Example', 'name', 'verified'), rows)
        self.assertIn(('+15550100', 'phone', 'verified'), rows)
        self.assertTrue(any(warning and 'malformed email' in warning
                            for warning in report.warnings))

    def test_reimport_does_not_duplicate_entities(self):
        path = self.write('contacts.vcf', VCF)
        importer = importers.VcfContactsImporter()
        ctx = importers.ArchiveContext(self.root)
        importer.ingest(path, ctx)
        importer.ingest(path, ctx)
        self.assertEqual(self.a.db.execute('SELECT count(*) FROM entities').fetchone()[0], 2)
        self.assertEqual(
            self.a.db.execute('SELECT count(*) FROM entity_aliases').fetchone()[0], 5)

    def test_verifying_an_existing_alias_upgrades_confidence(self):
        self.a.db.execute('INSERT INTO entities(canonical_name,entity_type,created_at) '
                          "VALUES('A Example','person','2024-01-01')")
        self.a.db.execute('INSERT INTO entity_aliases(entity_id,alias_value,alias_type,'
                          "confidence) VALUES(1,'alice@example.invalid','email','heuristic')")
        self.a.db.commit()
        path = self.write('contacts.vcf', VCF)
        importers.VcfContactsImporter().ingest(path, importers.ArchiveContext(self.root))
        row = self.a.db.execute(
            "SELECT confidence FROM entity_aliases WHERE alias_value='alice@example.invalid'"
        ).fetchone()
        self.assertEqual(row[0], 'verified')

    def test_input_file_is_never_modified(self):
        path = self.write('contacts.vcf', VCF)
        before = path.read_bytes()
        importers.VcfContactsImporter().ingest(path, importers.ArchiveContext(self.root))
        self.assertEqual(path.read_bytes(), before)


class StructuredLogImporterTests(ImporterFixture):
    def test_csv_log_imports_with_field_mapping(self):
        path = self.write('log.csv', CSV_LOG)
        importer = importers.StructuredLogImporter()
        self.assertTrue(importer.detect(path))
        preview = importer.preview(path)
        self.assertEqual(preview.records, 2)
        self.assertEqual(preview.detail['mapping'][str(path)]['timestamp'], 'timestamp')
        report = importer.ingest(path, importers.ArchiveContext(self.root))
        self.assertEqual(report.imported, 2)
        from hb_engine.catalog import Catalog
        catalog = Catalog(self.root)
        try:
            rows = catalog.db.execute(
                "SELECT source_key, body, actor FROM records WHERE source_type='log' "
                'ORDER BY occurred_at').fetchall()
        finally:
            catalog.close()
        self.assertEqual(rows[0][0], 'Routine')
        self.assertIn('Woke up early', rows[0][1])
        self.assertEqual(rows[0][2], 'me')

    def test_jsonl_log_honours_a_mapping_header(self):
        payload = '\n'.join([
            json.dumps({'_mapping': {'timestamp': 'when', 'text': 'what'}}),
            json.dumps({'when': '2024-04-01T10:00:00Z', 'what': 'Mapped note',
                        'extra': 'kept'}),
        ]) + '\n'
        path = self.write('notes.jsonl', payload)
        importer = importers.StructuredLogImporter()
        self.assertTrue(importer.detect(path))
        report = importer.ingest(path, importers.ArchiveContext(self.root))
        self.assertEqual(report.imported, 1)
        from hb_engine.catalog import Catalog
        catalog = Catalog(self.root)
        try:
            body, original = catalog.db.execute(
                "SELECT body, original_json FROM records WHERE source_type='log'").fetchone()
        finally:
            catalog.close()
        self.assertIn('Mapped note', body)
        self.assertIn('kept', original)

    def test_malformed_rows_are_skipped_with_warnings(self):
        payload = '\n'.join([
            json.dumps({'timestamp': '2024-04-01T10:00:00Z', 'text': 'Good row'}),
            'not json at all',
            json.dumps({'timestamp': 'whenever', 'text': 'Bad stamp'}),
        ]) + '\n'
        path = self.write('mixed.jsonl', payload)
        importer = importers.StructuredLogImporter()
        report = importer.ingest(path, importers.ArchiveContext(self.root))
        self.assertEqual(report.imported, 1)
        self.assertEqual(report.skipped, 1)
        self.assertTrue(report.warnings)

    def test_reimport_is_idempotent_and_inputs_are_untouched(self):
        path = self.write('log.csv', CSV_LOG)
        before = path.read_bytes()
        importer = importers.StructuredLogImporter()
        ctx = importers.ArchiveContext(self.root)
        importer.ingest(path, ctx)
        second = importer.ingest(path, ctx)
        self.assertEqual(second.imported, 0)
        self.assertEqual(second.duplicates, 2)
        self.assertEqual(path.read_bytes(), before)


class AutoImportTests(ImporterFixture):
    def test_dry_run_previews_without_ingesting(self):
        folder = self.base / 'takeout'
        folder.mkdir()
        (folder / 'calendar.ics').write_text(ICS, encoding='utf-8')
        (folder / 'contacts.vcf').write_text(VCF, encoding='utf-8')
        result = importers.auto_import(folder, importers.ArchiveContext(self.root),
                                       dry_run=True)
        self.assertEqual(sorted(result['detected']), ['ics', 'vcf'])
        self.assertEqual(result['reports'], [])
        self.assertFalse((self.root / 'catalog.sqlite3').exists())

    def test_ingest_runs_every_detected_importer(self):
        folder = self.base / 'takeout'
        folder.mkdir()
        (folder / 'calendar.ics').write_text(ICS, encoding='utf-8')
        (folder / 'log.csv').write_text(CSV_LOG, encoding='utf-8')
        result = importers.auto_import(folder, importers.ArchiveContext(self.root))
        self.assertEqual(sorted(result['detected']), ['ics', 'log'])
        totals = {report['importer']: report['imported'] for report in result['reports']}
        self.assertEqual(totals, {'ics': 2, 'log': 2})

    def test_unknown_folder_detects_nothing(self):
        folder = self.base / 'empty'
        folder.mkdir()
        result = importers.auto_import(folder, importers.ArchiveContext(self.root))
        self.assertEqual(result['detected'], [])
        self.assertEqual(result['previews'], [])

    def test_cli_import_auto_preview_and_ingest(self):
        from types import SimpleNamespace
        from unittest import mock
        from hb_engine import dispatch as dispatch_module
        path = self.write('calendar.ics', ICS)
        fake = SimpleNamespace(root=self.root, db=self.a.db)
        with mock.patch.object(dispatch_module, 'Archive', lambda root: fake):
            self.assertEqual(dispatch_module.main(
                ['--archive', str(self.root), 'import-auto', str(path), '--preview']), 0)
            self.assertEqual(dispatch_module.main(
                ['--archive', str(self.root), 'import-auto', str(path)]), 0)
            self.assertEqual(dispatch_module.main(
                ['--archive', str(self.root), 'import-auto', str(path), '--only', 'vcf']), 0)


if __name__ == '__main__':
    unittest.main()
