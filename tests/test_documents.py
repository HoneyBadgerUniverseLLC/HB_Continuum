# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
import json, tempfile, unittest
from unittest import mock
from pathlib import Path

from hb_engine.dispatch import Archive
from hb_engine.documents import preview, import_files
from hb_engine.intelligence import Intelligence
from hb_engine.unified import search_unified
from hb_engine.advanced_search import search_advanced


class DocumentImportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.archive = Archive(self.root)
        self.sources = self.root / 'documents'
        self.sources.mkdir()
        (self.sources / 'notes.txt').write_text(
            'The cobalt project began with a handwritten note.', encoding='utf-8')
        (self.sources / 'brief.md').write_text(
            '# Cobalt brief\n\nThe cobalt brief records the first supplier meeting.',
            encoding='utf-8')
        (self.sources / 'ledger.csv').write_text(
            'date,item,amount\n2020-01-01,cobalt sample,50\n', encoding='utf-8')
        (self.sources / 'metadata.json').write_text(
            json.dumps({'project': 'cobalt', 'stage': 'prototype'}), encoding='utf-8')
        (self.sources / 'broken.json').write_text('{not json', encoding='utf-8')
        (self.sources / 'unsupported.bin').write_bytes(b'\x00\x01')
        (self.sources / 'fake.pdf').write_bytes(b'not a real pdf')

    def tearDown(self):
        self.archive.db.close()
        self.tmp.cleanup()

    def test_preview_reports_supported_and_optional_extractors(self):
        with mock.patch('hb_engine.documents.extractor_name',
                        side_effect=lambda extension: None if extension == '.pdf' else 'builtin'):
            result = preview([str(self.sources)])
        self.assertEqual(result['files_discovered'], 7)
        self.assertGreaterEqual(result['unsupported_files'], 1)
        self.assertTrue(any('fake.pdf' in warning for warning in result['extractor_warnings']))
        pdf = next(item for item in result['files'] if item['label'] == 'fake.pdf')
        self.assertFalse(pdf['supported'])
        self.assertIsNone(pdf['extractor'])
        labels = {item['label'] for item in result['files']}
        self.assertIn('notes.txt', labels)
        self.assertIn('unsupported.bin', labels)

    def test_import_indexes_text_markdown_csv_and_json(self):
        result = import_files([str(self.sources)], self.root)
        self.assertEqual(result['records_imported'], 4)
        self.assertGreater(result['characters_indexed'], 0)
        self.assertEqual(result['extraction_failures'], 2)  # invalid JSON and fake PDF
        self.assertEqual(result['files_skipped'], 0)
        hits = search_unified(self.root, 'cobalt', sources=('document',))
        self.assertGreaterEqual(len(hits), 4)
        self.assertEqual({item['source'] for item in hits}, {'document'})
        advanced = search_advanced(
            self.root, {'type': 'rule', 'kind': 'text', 'value': 'supplier'},
            sources=('facebook',))
        self.assertTrue(any(item['source'] == 'document' for item in advanced['items']))

    def test_real_pdf_import_and_search_with_patched_dependency(self):
        # A generated benign PDF avoids distributing any external document.
        import importlib.metadata
        try:
            import pypdf
        except ImportError:
            self.skipTest('optional pypdf not installed')
        from pypdf.generic import (DecodedStreamObject,
                                   DictionaryObject, NameObject)
        self.assertEqual(importlib.metadata.version('pypdf'), '7.2.0')
        writer = pypdf.PdfWriter()
        page = writer.add_blank_page(width=612, height=792)
        font = DictionaryObject({NameObject('/Type'): NameObject('/Font'),
                                 NameObject('/Subtype'): NameObject('/Type1'),
                                 NameObject('/BaseFont'): NameObject('/Helvetica')})
        page[NameObject('/Resources')] = DictionaryObject({
            NameObject('/Font'): DictionaryObject({NameObject('/F1'): font})})
        stream = DecodedStreamObject()
        stream.set_data(b'BT /F1 12 Tf 72 720 Td (Continuum cobalt PDF fixture) Tj ET')
        page[NameObject('/Contents')] = writer._add_object(stream)
        source = self.sources / 'generated.pdf'
        with source.open('wb') as handle:
            writer.write(handle)
        result = import_files([str(source)], self.root)
        self.assertEqual(result['records_imported'], 1)
        self.assertEqual(result['extraction_failures'], 0)
        hits = search_unified(self.root, 'cobalt', sources=('document',))
        self.assertTrue(any('generated.pdf' in str(item) for item in hits))

    def test_pdf_worker_timeout_and_invalid_output_fail_closed(self):
        import subprocess
        from unittest import mock
        from hb_engine import documents
        if documents.extractor_name('.pdf') is None:
            self.skipTest('optional pypdf not installed')
        with mock.patch('subprocess.run', side_effect=subprocess.TimeoutExpired('pdf', 1)):
            with self.assertRaisesRegex(documents.DocumentError, 'TimeoutExpired'):
                documents.extract_bytes('.pdf', b'synthetic input')
        fake = subprocess.CompletedProcess([], 0, stdout=b'{"text":"test","pages":[{"page":0}]}')
        with mock.patch('subprocess.run', return_value=fake):
            with self.assertRaisesRegex(documents.DocumentError, 'invalid response'):
                documents.extract_bytes('.pdf', b'synthetic input')

    def test_pdf_worker_preserves_truncation_flag(self):
        import subprocess
        import json
        from unittest import mock
        from hb_engine import documents
        if documents.extractor_name('.pdf') is None:
            self.skipTest('optional pypdf not installed')
        response = subprocess.CompletedProcess([], 0, stdout=json.dumps(
            {'text': 'x' * 11, 'pages': []}).encode())
        with mock.patch.object(documents, 'MAX_TEXT_CHARS', 10), mock.patch(
                'subprocess.run', return_value=response):
            result = documents.extract_bytes('.pdf', b'synthetic input')
        self.assertTrue(result['truncated'])
        self.assertEqual(len(result['text']), 10)

    def test_reimport_skips_unchanged_and_preserves_revisions(self):
        first = import_files([str(self.sources / 'notes.txt')], self.root)
        self.assertEqual(first['records_imported'], 1)
        second = import_files([str(self.sources / 'notes.txt')], self.root)
        self.assertEqual(second['files_skipped'], 1)
        self.assertEqual(second['records_imported'], 0)
        (self.sources / 'notes.txt').write_text(
            'The cobalt project was renamed after the second review.', encoding='utf-8')
        third = import_files([str(self.sources / 'notes.txt')], self.root)
        self.assertEqual(third['records_imported'], 1)
        rows = self.archive.db.execute(
            'SELECT 1 FROM messages').fetchall()
        self.assertEqual(rows, [])
        from hb_engine.catalog import Catalog
        catalog = Catalog(self.root)
        try:
            revisions = catalog.db.execute(
                'SELECT body,revision_key,revision_index FROM records '
                "WHERE source_type='document' ORDER BY revision_index").fetchall()
        finally:
            catalog.close()
        self.assertEqual([row[2] for row in revisions], [1, 2])
        self.assertEqual(len({row[1] for row in revisions}), 1)
        self.assertIn('renamed', revisions[-1][0])

    def test_live_optional_pdf_text_and_page_reference(self):
        import io
        try:
            from pypdf import PdfWriter
            from pypdf.generic import (
                DictionaryObject, NameObject, DecodedStreamObject)
        except ImportError:
            self.skipTest("optional pypdf is not installed")
        from hb_engine.documents import _extract_pdf

        # Create a tiny synthetic text-layer PDF, without external fixtures.
        writer = PdfWriter()
        page = writer.add_blank_page(width=200, height=200)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({
                NameObject("/F1"): DictionaryObject({
                    NameObject("/Type"): NameObject("/Font"),
                    NameObject("/Subtype"): NameObject("/Type1"),
                    NameObject("/BaseFont"): NameObject("/Helvetica"),
                }),
            }),
        })
        stream = DecodedStreamObject()
        stream.set_data(b"BT /F1 12 Tf 20 100 Td (Continuum PDF regression) Tj ET")
        page[NameObject("/Contents")] = stream
        output = io.BytesIO()
        writer.write(output)
        text, pages, extractor = _extract_pdf(output.getvalue())
        self.assertIn("Continuum PDF regression", text)
        self.assertEqual(extractor, "pypdf")
        self.assertEqual([reference["page"] for reference in pages], [1])

    def test_import_history_is_recorded(self):
        import_files([str(self.sources / 'notes.txt')], self.root)
        runs = self.archive.import_history()
        self.assertTrue(runs)
        self.assertEqual(runs[0][1], 'document')
        self.assertEqual(runs[0][8], 1)  # records_new

    def test_documents_participate_in_grounded_retrieval(self):
        import_files([str(self.sources / 'notes.txt')], self.root)
        result = Intelligence(self.root, prefs={'ai_model': 'fake'}).retrieve({
            'question': 'cobalt project handwritten note',
            'sources': ['document'],
        })
        self.assertTrue(result['evidence'])
        evidence = result['evidence'][0]
        self.assertEqual(evidence['source'], 'document')
        self.assertTrue(evidence['source_location'].startswith('catalog.sqlite3#records/'))

    def test_import_closes_catalog_if_archive_cannot_open(self):
        with mock.patch('hb_engine.catalog.Catalog') as catalog_cls, \
             mock.patch('hb_engine.dispatch.Archive', side_effect=OSError('locked')):
            catalog_cls.return_value = mock.Mock()
            with self.assertRaises(OSError):
                import_files([], self.root)
            catalog_cls.return_value.close.assert_called_once()

    def test_missing_paths_and_unsupported_are_reported(self):
        result = import_files([str(self.sources / 'missing.txt')], self.root)
        self.assertTrue(result['warnings'])
        self.assertEqual(result['records_imported'], 0)


if __name__ == '__main__':
    unittest.main()


class OcrTests(unittest.TestCase):
    """OCR is opt-in and only shells out to tools that are actually present."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'archive'

    def test_capability_report_names_both_tools(self):
        from hb_engine.dispatch import capabilities
        report = capabilities()
        for name in ('tesseract', 'pdftoppm'):
            self.assertIn(name, report['optional_dependencies'])
        self.assertIn('ocr', report)

    def test_ocr_is_disabled_by_default(self):
        from hb_engine.preferences import DEFAULTS, validate
        self.assertFalse(DEFAULTS['ocr_enabled'])
        self.assertFalse(validate({'ocr_enabled': False})['ocr_enabled'])
        with self.assertRaises(ValueError):
            validate({'ocr_enabled': 'yes'})

    def test_extraction_without_text_and_without_ocr_is_an_error(self):
        from hb_engine.documents import DocumentError, extract_bytes
        with self.assertRaises(DocumentError):
            extract_bytes('.pdf', b'not really a pdf')

    def test_ocr_path_reports_missing_binaries_instead_of_failing_silently(self):
        from hb_engine.documents import ExtractionUnavailable, _ocr_image
        with self.assertRaises(ExtractionUnavailable):
            _ocr_image(b'image-bytes', '.png', {'tesseract': None})

    def test_ocr_extraction_is_tagged_in_metadata(self):
        from hb_engine import documents
        from unittest import mock
        with mock.patch.object(documents, '_ocr_image', return_value='recognised text'):
            extracted = documents.extract_bytes('.png', b'image-bytes', ocr=True,
                                                tools={'tesseract': 'tesseract'})
        self.assertEqual(extracted['extractor'], 'ocr')
        self.assertIn('recognised text', extracted['text'])


    def test_ocr_pipe_bounds_output_and_time(self):
        import sys
        import time
        from hb_engine.documents import _run_ocr_pipe, DocumentError
        echo = [sys.executable, '-c', 'import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())']
        self.assertEqual(_run_ocr_pipe(echo, b'fixture', time.monotonic() + 5, 20), b'fixture')
        with self.assertRaises(DocumentError):
            _run_ocr_pipe(echo, b'x' * 100000, time.monotonic() + 5, 10)
        with self.assertRaisesRegex(DocumentError, 'time limit'):
            _run_ocr_pipe([sys.executable, '-c', 'import time; time.sleep(10)'],
                          b'', time.monotonic() + 0.2, 20)

    def test_ocr_pdf_streams_pages_under_one_deadline(self):
        from hb_engine import documents
        from unittest import mock
        png = b'\x89PNG\r\n\x1a\n' + b'fixture'
        with mock.patch.object(documents, '_run_ocr_pipe', side_effect=[
                png, b'page one', png, b'page two']) as run:
            text, pages = documents._ocr_pdf(b'fixture', {
                'pdftoppm': 'pdftoppm', 'tesseract': 'tesseract'}, 2)
        self.assertEqual(text, 'page one\n\npage two')
        self.assertEqual([p['page'] for p in pages], [1, 2])
        calls = [c.args for c in run.call_args_list]
        self.assertEqual(calls[0][0][-1], '-')
        self.assertEqual(calls[1][0][1:3], ['stdin', 'stdout'])
        self.assertEqual(calls[0][1], b'fixture')
        self.assertEqual(calls[1][1], png)
        self.assertEqual(len({c[2] for c in calls}), 1)

    def test_real_image_ocr_stdin_blank_fixture(self):
        import shutil
        from hb_engine import documents
        tool = shutil.which('tesseract')
        if not tool:
            self.skipTest('local tesseract not installed')
        image = b'P5\n100 100\n255\n' + bytes([255]) * 10000
        self.assertFalse(documents._ocr_image(image, '.pgm', {'tesseract': tool}).strip())


    def test_blank_pdf_worker_page_count_drives_ocr(self):
        import io
        from unittest import mock
        from hb_engine import documents
        try:
            import pypdf
        except ImportError:
            self.skipTest('optional pypdf not installed')
        writer = pypdf.PdfWriter()
        for _ in range(2):
            writer.add_blank_page(width=100, height=100)
        stream = io.BytesIO()
        writer.write(stream)
        raw = stream.getvalue()
        with mock.patch.object(documents, '_ocr_pdf', return_value=('OCR fixture', [])) as run:
            result = documents.extract_bytes('.pdf', raw, ocr=True, tools={'fake': True})
        run.assert_called_once_with(raw, {'fake': True}, 2)
        self.assertEqual(result['extractor'], 'ocr')
        self.assertEqual(result['text'], 'OCR fixture')
