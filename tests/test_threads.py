# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
import tempfile
import unittest
from pathlib import Path

from hb_engine import threads
from hb_engine.dispatch import Archive


def message(subject, message_id, references='', reply_to='', sender='a@example.invalid',
            date='Tue, 14 Mar 2023 09:15:00 +0000', recipient=''):
    headers = [f'From: {sender}', f'Subject: {subject}', f'Date: {date}',
               f'Message-ID: <{message_id}>']
    if recipient:
        headers.append(f'To: {recipient}')
    if references:
        headers.append(f'References: {references}')
    if reply_to:
        headers.append(f'In-Reply-To: <{reply_to}>')
    return ('\r\n'.join(headers) + '\r\n\r\nBody').encode()


class ThreadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.a = Archive(Path(self.tmp.name) / 'archive')

    def tearDown(self):
        self.a.db.close()

    def test_normalise_strips_reply_and_forward_prefixes(self):
        self.assertEqual(threads.normalise_subject('Re: Fwd:  Hello   World'),
                         'hello world')
        self.assertEqual(threads.normalise_subject('AW: Termin'), 'termin')

    def test_references_build_a_parent_child_link(self):
        first = self.a.ingest(message('Invoice', 'm1@example.invalid'))
        second = self.a.ingest(message('Re: Invoice', 'm2@example.invalid',
                                       reply_to='m1@example.invalid'))
        built = threads.build(self.a.db)
        self.assertEqual(built['nodes'][second]['parent'], first)
        self.assertEqual(built['nodes'][second]['link_type'], 'rfc_header')
        self.assertIn(second, built['nodes'][first]['children'])

    def test_references_header_is_used_when_reply_to_is_absent(self):
        first = self.a.ingest(message('Invoice', 'm1@example.invalid'))
        second = self.a.ingest(message('Re: Invoice', 'm2@example.invalid',
                                       references='<m1@example.invalid>'))
        built = threads.build(self.a.db)
        self.assertEqual(built['nodes'][second]['parent'], first)

    def test_missing_parent_becomes_a_placeholder(self):
        orphan = self.a.ingest(message('Re: Lost thread', 'm9@example.invalid',
                                       reply_to='gone@example.invalid'))
        built = threads.build(self.a.db)
        parent = built['nodes'][orphan]['parent']
        self.assertTrue(parent.startswith(threads.PLACEHOLDER_PREFIX))
        self.assertTrue(built['nodes'][parent]['placeholder'])
        self.assertEqual(built['nodes'][parent]['subject'], '(missing message)')

    def test_out_of_order_ingestion_still_links_correctly(self):
        reply = self.a.ingest(message('Re: Order', 'm2@example.invalid',
                                      reply_to='m1@example.invalid'))
        original = self.a.ingest(message('Order', 'm1@example.invalid'))
        built = threads.build(self.a.db)
        self.assertEqual(built['nodes'][reply]['parent'], original)

    def test_subject_fallback_groups_without_headers(self):
        a = self.a.ingest(message('Budget review', 'a@example.invalid'))
        b = self.a.ingest(message('Re: Budget review', 'b@example.invalid',
                                  sender='a@example.invalid'))
        built = threads.build(self.a.db)
        self.assertEqual(built['nodes'][b]['link_type'], 'subject_heuristic')
        self.assertEqual(built['nodes'][b]['parent'], a)

    def test_subject_fallback_respects_the_window(self):
        a = self.a.ingest(message('Old topic', 'a@example.invalid',
                                  date='Tue, 14 Mar 2019 09:15:00 +0000'))
        b = self.a.ingest(message('Re: Old topic', 'b@example.invalid',
                                  date='Tue, 14 Mar 2023 09:15:00 +0000'))
        built = threads.build(self.a.db, window_days=30)
        self.assertIsNone(built['nodes'][b]['parent'])

    def test_subject_fallback_links_correspondents_from_raw_headers(self):
        first = self.a.ingest(message('Budget review', 'a@example.invalid',
                                      sender='alice@example.invalid',
                                      recipient='bob@example.invalid'))
        second = self.a.ingest(message('Re: Budget review', 'b@example.invalid',
                                       sender='bob@example.invalid',
                                       recipient='alice@example.invalid'))
        built = threads.build(self.a.db, raw_reader=self.a.raw_store.read_if_present)
        self.assertEqual(built['nodes'][second]['link_type'], 'subject_heuristic')
        self.assertEqual(built['nodes'][second]['parent'], first)

    def test_subject_fallback_needs_a_shared_participant(self):
        self.a.ingest(message('Budget review', 'a@example.invalid',
                              sender='alice@example.invalid',
                              recipient='bob@example.invalid'))
        second = self.a.ingest(message('Re: Budget review', 'b@example.invalid',
                                       sender='carol@example.invalid',
                                       recipient='dave@example.invalid'))
        built = threads.build(self.a.db, raw_reader=self.a.raw_store.read_if_present)
        self.assertIsNone(built['nodes'][second]['parent'])

    def test_header_links_win_over_subject_fallback(self):
        original = self.a.ingest(message('Topic', 'm1@example.invalid'))
        unrelated = self.a.ingest(message('Re: Topic', 'm2@example.invalid'))
        reply = self.a.ingest(message('Re: Topic', 'm3@example.invalid',
                                      reply_to='m2@example.invalid'))
        built = threads.build(self.a.db)
        self.assertEqual(built['nodes'][reply]['parent'], unrelated)
        self.assertEqual(built['nodes'][reply]['link_type'], 'rfc_header')
        self.assertNotEqual(original, built['nodes'][reply]['parent'])

    def test_tree_returns_the_root_and_rendered_text(self):
        first = self.a.ingest(message('Invoice', 'm1@example.invalid'))
        second = self.a.ingest(message('Re: Invoice', 'm2@example.invalid',
                                       reply_to='m1@example.invalid'))
        data = threads.tree(self.a.db, second)
        self.assertEqual(data['root'], first)
        self.assertEqual(data['node']['children'][0]['hash'], second)
        text = threads.render_text(data)
        self.assertIn('[root]', text)
        self.assertIn('[rfc]', text)

    def test_unknown_record_is_rejected(self):
        with self.assertRaises(ValueError):
            threads.tree(self.a.db, '0' * 64)

    def test_cli_prints_a_tree(self):
        from hb_engine import dispatch as dispatch_module
        from unittest import mock
        first = self.a.ingest(message('Invoice', 'm1@example.invalid'))
        self.assertEqual(threads.tree(self.a.db, first)['root'], first)
        with mock.patch.object(dispatch_module, 'Archive', lambda root: self.a):
            self.assertEqual(dispatch_module.main(
                ['--archive', str(self.a.root), 'thread', first, '--json']), 0)

    def test_context_includes_nearby_records_from_the_same_people(self):
        import json
        from hb_engine.facebook import import_files
        first = self.a.ingest(message('Invoice', 'm1@example.invalid',
                                      sender='alice@example.invalid'))
        self.a.ingest(message('Re: Invoice', 'm2@example.invalid',
                              reply_to='m1@example.invalid',
                              sender='bob@example.invalid'))
        chat = self.a.root.parent / 'messages/inbox/Invoice/message_1.json'
        chat.parent.mkdir(parents=True)
        chat.write_text(json.dumps({'title': 'Invoice', 'messages': [
            {'sender_name': 'alice@example.invalid', 'timestamp_ms': 1678785400000,
             'content': 'Invoice paid in full'}]}))
        import_files([str(chat.parent.parent.parent)], self.a.root)
        data = threads.context(self.a.db, self.a.root, first)
        self.assertEqual(data['participants'],
                         ['alice@example.invalid', 'bob@example.invalid'])
        self.assertEqual(data['thread']['root'], first)
        self.assertTrue(data['related'])
        self.assertEqual(data['related'][0]['source'], 'facebook')

    def test_context_reports_an_empty_window_for_an_undated_thread(self):
        digest = self.a.ingest(message('Undated', 'm1@example.invalid',
                                       date='not a date'))
        data = threads.context(self.a.db, self.a.root, digest)
        self.assertIsNone(data['window']['after'])
        self.assertEqual(data['related'], [])


class ThreadIngestTests(unittest.TestCase):
    def test_references_are_stored_at_ingest(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            a = Archive(Path(tmp) / 'archive')
            try:
                digest = a.ingest(message('Re: x', 'm2@example.invalid',
                                          references='<m1@example.invalid>'))
                row = a.db.execute('SELECT references_text FROM messages WHERE hash=?',
                                   (digest,)).fetchone()
                self.assertEqual(row[0], '<m1@example.invalid>')
            finally:
                a.db.close()
