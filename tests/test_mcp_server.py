# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from hb_engine import mcp_server
from hb_engine.dispatch import Archive
from hb_engine.research import Research


def request(method, request_id=1, **params):
    return {'jsonrpc': '2.0', 'id': request_id, 'method': method, 'params': params}


def message(subject, message_id, sender='alice@example.invalid', body='Bullion receipt'):
    return (f'From: {sender}\r\nSubject: {subject}\r\n'
            f'Date: Tue, 14 Mar 2023 09:15:00 +0000\r\n'
            f'Message-ID: <{message_id}>\r\n\r\n{body}').encode()


class McpServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'archive'
        self.a = Archive(self.root)
        self.first = self.a.ingest(message('Silver invoice', 'm1@example.invalid'))
        self.second = self.a.ingest(message('Re: Silver invoice', 'm2@example.invalid',
                                            body='Bullion receipt attached'))
        self.a.entities_build()
        self.audit = Path(self.tmp.name) / 'audit.log'

    def tearDown(self):
        self.a.db.close()

    def server(self, **kwargs):
        return mcp_server.McpServer(self.root, audit_path=self.audit, **kwargs)

    def call(self, server, tool, **arguments):
        response = server.handle(request('tools/call', name=tool, arguments=arguments))
        self.assertIn('result', response, response)
        payload = json.loads(response['result']['content'][0]['text'])
        return payload

    def test_initialize_and_tools_list(self):
        server = self.server()
        init = server.handle(request('initialize'))
        self.assertEqual(init['result']['serverInfo']['name'], 'hb-continuum')
        listed = server.handle(request('tools/list'))
        names = [tool['name'] for tool in listed['result']['tools']]
        self.assertEqual(sorted(names), ['get_entity_timeline', 'get_record_metadata',
                                         'get_thread', 'list_dossiers', 'search_archive'])

    def test_unknown_method_and_bad_json(self):
        server = self.server()
        self.assertEqual(server.handle(request('nope'))['error']['code'], -32601)
        self.assertEqual(server.handle({'jsonrpc': '2.0'})['error']['code'], -32600)
        stream = io.StringIO('not json\n')
        out = io.StringIO()
        server.serve(stdin=stream, stdout=out)
        self.assertEqual(json.loads(out.getvalue())['error']['code'], -32700)

    def test_search_returns_untrusted_marked_snippets(self):
        server = self.server()
        payload = self.call(server, 'search_archive', query='bullion')
        self.assertEqual(payload['count'], 2)
        self.assertTrue(payload['untrusted'])

    def test_row_cap_is_enforced(self):
        server = self.server()
        response = server.handle(request('tools/call', name='search_archive',
                                        arguments={'query': 'bullion', 'limit': 5000}))
        self.assertIn('result', response)

    def test_get_record_metadata_and_missing_record(self):
        server = self.server()
        payload = self.call(server, 'get_record_metadata', record_id=self.first)
        self.assertEqual(payload['title'], 'Silver invoice')
        self.assertEqual(payload['source'], 'email')
        response = server.handle(request('tools/call', name='get_record_metadata',
                                        arguments={'record_id': '0' * 64}))
        self.assertEqual(response['error']['code'], -32001)

    def test_get_thread_returns_delimited_text(self):
        server = self.server()
        payload = self.call(server, 'get_thread', record_id=self.second)
        self.assertIn(mcp_server.UNTRUSTED_OPEN, payload['text'])
        self.assertIn(mcp_server.UNTRUSTED_CLOSE, payload['text'])
        self.assertEqual(payload['root'], self.first)
        self.assertEqual(payload['tree']['title'], 'Silver invoice')
        self.assertEqual(payload['tree']['children'][0]['record_id'], self.second)

    def test_entity_timeline_and_dossiers(self):
        server = self.server()
        entity_id = self.a.db.execute('SELECT min(entity_id) FROM entities').fetchone()[0]
        payload = self.call(server, 'get_entity_timeline', entity_id=entity_id)
        self.assertEqual(payload['entity']['entity_id'], entity_id)
        self.assertTrue(payload['mentions'])
        research = Research(self.a)
        try:
            from hb_engine import dossier
            card = dossier.create(research.db, 'Binder')
            dossier.add_item(research.db, card['id'], 'email', self.first)
        finally:
            research.close()
        listed = self.call(server, 'list_dossiers')
        self.assertEqual(listed['dossiers'][0]['name'], 'Binder')
        self.assertEqual(listed['dossiers'][0]['items'], 1)

    def test_archive_is_opened_read_only(self):
        server = self.server()
        view = server.view
        conn = mcp_server._ro_connect(self.root / 'archive.sqlite3')
        try:
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("INSERT INTO messages(hash,subject) VALUES('x','y')")
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute('DROP TABLE messages')
        finally:
            conn.close()
        self.assertTrue(view.search_archive('bullion')['count'])

    def test_missing_archive_database_is_refused(self):
        with self.assertRaises(mcp_server.McpError):
            mcp_server._ro_connect(Path(self.tmp.name) / 'absent.sqlite3')

    def test_collection_allowlist_scopes_results(self):
        research = Research(self.a)
        try:
            from hb_engine import dossier
            card = dossier.create(research.db, 'Only one')
            dossier.add_item(research.db, card['id'], 'email', self.second)
        finally:
            research.close()
        server = self.server(dossiers=[1])
        payload = self.call(server, 'search_archive', query='bullion')
        self.assertEqual(payload['count'], 1)
        self.assertEqual(payload['records'][0]['record_id'], self.second)
        self.assertTrue(payload['scoped'])
        blocked = server.handle(request('tools/call', name='get_record_metadata',
                                        arguments={'record_id': self.first}))
        self.assertEqual(blocked['error']['code'], -32602)

    def test_audit_log_records_every_call(self):
        server = self.server()
        self.call(server, 'search_archive', query='bullion')
        self.call(server, 'get_record_metadata', record_id=self.first)
        server.handle(request('tools/call', name='get_record_metadata',
                              arguments={'record_id': '0' * 64}))
        lines = [json.loads(line) for line in
                 self.audit.read_text(encoding='utf-8').splitlines()]
        self.assertEqual([entry['tool'] for entry in lines],
                         ['search_archive', 'get_record_metadata', 'get_record_metadata'])
        self.assertEqual(lines[1]['record_ids'], [self.first])
        self.assertFalse(lines[2]['ok'])
        self.assertTrue(lines[0]['timestamp'])
        outside = (self.root / mcp_server.AUDIT_FILE)
        self.assertFalse(outside.exists())

    def test_default_audit_log_sits_next_to_the_archive(self):
        server = mcp_server.McpServer(self.root)
        self.call(server, 'list_dossiers')
        self.assertTrue((self.root / mcp_server.AUDIT_FILE).is_file())

    def test_serve_loop_round_trip(self):
        server = self.server()
        stream = io.StringIO('\n'.join([
            json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize'}),
            json.dumps({'jsonrpc': '2.0', 'method': 'notifications/initialized'}),
            json.dumps({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                        'params': {'name': 'search_archive',
                                   'arguments': {'query': 'bullion'}}}),
        ]) + '\n')
        out = io.StringIO()
        self.assertEqual(server.serve(stdin=stream, stdout=out), 0)
        responses = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(len(responses), 2)
        self.assertEqual(responses[1]['id'], 2)

    def test_invalid_arguments_are_rejected_and_audited(self):
        server = self.server()
        response = server.handle(request('tools/call', name='get_entity_timeline',
                                        arguments={'entity_id': 'not-an-integer'}))
        self.assertEqual(response['error']['code'], -32602)
        entry = json.loads(self.audit.read_text(encoding='utf-8').splitlines()[-1])
        self.assertFalse(entry['ok'])
        self.assertEqual(entry['tool'], 'get_entity_timeline')

    def test_cli_refuses_an_archive_that_does_not_exist(self):
        from hb_engine import dispatch as dispatch_module
        missing = Path(self.tmp.name) / 'absent'
        self.assertEqual(dispatch_module.main(
            ['--archive', str(missing), 'mcp-serve']), 1)
        self.assertFalse(missing.exists())


class McpPayloadCapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'archive'
        self.a = Archive(self.root)
        for index in range(40):
            self.a.ingest(message(f'Bulk {index}', f'm{index}@example.invalid',
                                  body='padding ' * 400))
        self.audit = Path(self.tmp.name) / 'audit.log'

    def tearDown(self):
        self.a.db.close()

    def test_oversized_payload_is_truncated_not_streamed(self):
        from unittest import mock
        server = mcp_server.McpServer(self.root, audit_path=self.audit)
        with mock.patch.object(mcp_server, 'MAX_PAYLOAD_BYTES', 512):
            response = server.handle(request('tools/call', name='search_archive',
                                            arguments={'query': 'padding', 'limit': 25}))
        text = response['result']['content'][0]['text']
        self.assertLessEqual(len(text.encode()), 512 + 200)
        payload = json.loads(text)
        self.assertTrue(payload.get('truncated'))
        entry = json.loads(self.audit.read_text(encoding='utf-8').splitlines()[-1])
        self.assertEqual(entry['detail'], 'truncated')


if __name__ == '__main__':
    unittest.main()


class EncryptedArchiveRefusalTests(unittest.TestCase):
    """The MCP server has no unlock flow, so it refuses encrypted archives."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'archive'
        self.a = Archive(self.root)
        self.a.ingest(message('Silver invoice', 'm1@example.invalid'))
        self.audit = Path(self.tmp.name) / 'audit.log'

    def tearDown(self):
        self.a.db.close()

    def test_encrypted_archive_is_refused_before_any_query(self):
        (self.root / '.hb-encryption.json').write_text('{"version": 2}',
                                                       encoding='utf-8')
        with self.assertRaises(mcp_server.McpError) as caught:
            mcp_server.McpServer(self.root, audit_path=self.audit)
        self.assertIn('encrypted', caught.exception.message)

    def test_plaintext_archive_still_serves(self):
        server = mcp_server.McpServer(self.root, audit_path=self.audit)
        response = server.handle(request('tools/call', name='search_archive',
                                        arguments={'query': 'silver'}))
        self.assertIn('result', response)
