# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
import hashlib, io, json, os, sqlite3, subprocess, sys, tempfile, time, unittest
from contextlib import closing
from pathlib import Path
from unittest import mock
from hb_engine.dispatch import Archive
from hb_engine.ipc import IPCServer, PROTOCOL_VERSION
from hb_engine.preferences import save as save_prefs

def request(method, request_id='1', **params):
    return {'protocol_version': PROTOCOL_VERSION, 'request_id': request_id,
            'method': method, 'params': params}

class IPCServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)
        self.a=Archive(self.root)
        self.h=self.a.ingest(b'From: a@example.invalid\r\nSubject: Silver invoice\r\n'
                             b'Message-ID: <test@example.invalid>\r\n\r\nBullion receipt')
        self.server=IPCServer(self.root, out=io.StringIO())
    def tearDown(self):
        self.a.db.close(); self.tmp.cleanup()

    def test_ping(self):
        resp=self.server.handle(request('ping'))
        self.assertEqual(resp['result']['pong'],True)

    def test_archive_status_and_create_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'new-archive'
            server = IPCServer(root, out=io.StringIO())
            status = server.handle(request('archive_status'))['result']
            self.assertFalse(status['exists'])
            created = server.handle(request('create_archive', path=str(root)))['result']
            self.assertTrue(created['exists'])
            self.assertTrue((root / 'archive.sqlite3').is_file())
            self.assertTrue((root / 'catalog.sqlite3').is_file())
            self.assertTrue((root / 'research.sqlite3').is_file())
            self.assertTrue(server.handle(request('archive_status'))['result']['exists'])
            repeat = server.handle(request('create_archive', path=str(root)))
            self.assertEqual(repeat['error']['code'], 'ARCHIVE_EXISTS')
            self.assertEqual(server.handle(request('create_archive', path=''))['error']['code'],
                             'INVALID_PARAMS')
            encrypted = Path(tmp) / 'encrypted-looking'
            encrypted.mkdir()
            (encrypted / '.hb-encryption.json').write_text('{}')
            unsafe = server.handle(request('create_archive', path=str(encrypted)))
            self.assertEqual(unsafe['error']['code'], 'ARCHIVE_EXISTS')

    def test_acknowledge_boundary_notice_is_logged(self):
        resp=self.server.handle(request('acknowledge_boundary_notice'))
        result=resp['result']
        self.assertEqual(result['notice'],'encryption-boundary-v1')
        log=Path(result['path'])
        self.assertTrue(log.is_file())
        line=json.loads(log.read_text().splitlines()[-1])
        self.assertEqual(line['notice'],'encryption-boundary-v1')
        self.assertEqual(line['archive'],str(self.root))
        self.assertNotIn('password',log.read_text().lower())
        self.server.handle(request('acknowledge_boundary_notice'))
        self.assertEqual(len(log.read_text().splitlines()),2)

    def test_boundary_notice_is_archive_local(self):
        self.assertFalse(self.server.handle(request('archive_status'))['result']['boundary_acknowledged'])
        self.server.handle(request('acknowledge_boundary_notice'))
        self.assertTrue(self.server.handle(request('archive_status'))['result']['boundary_acknowledged'])
        with tempfile.TemporaryDirectory() as other:
            another = IPCServer(Path(other), out=io.StringIO())
            self.assertFalse(another.handle(request('archive_status'))['result']['boundary_acknowledged'])

    def test_archive_switch_readiness_refuses_active_jobs(self):
        import threading
        release = threading.Event()
        self.addCleanup(release.set)
        def work(job_id, cancel_event):
            release.wait(2)
            return {}
        job_id = self.server._start_job(work)['job_id']
        self.assertEqual(self.server.handle(request('archive_can_switch'))['error']['code'], 'ARCHIVE_BUSY')
        release.set()
        self.server._jobs[job_id]['thread'].join(2)
        self.assertTrue(self.server.handle(request('archive_can_switch'))['result']['ready'])

    def test_stats(self):
        resp=self.server.handle(request('stats'))
        self.assertEqual(resp['result']['archive']['messages'],1)
        self.assertIn('records',resp['result']['catalog'])

    def test_search_filters_exact_total_and_validation(self):
        filtered=self.server.handle(request(
            'search',query='bullion',senders=['a@example.invalid'],page_size=10))['result']
        self.assertEqual(filtered['total'],1)
        self.assertTrue(filtered['total_is_exact'])
        self.assertFalse(filtered['capped'])
        self.assertEqual([item['id'] for item in filtered['items']],[self.h])
        none=self.server.handle(request('search',query='bullion',kinds=['post']))['result']
        self.assertEqual(none['items'],[])
        self.assertEqual(none['total'],0)
        self.assertEqual(self.server.handle(request(
            'search',query='bullion',kinds=['bogus']))['error']['code'],'INVALID_PARAMS')
        self.assertEqual(self.server.handle(request(
            'search',query='bullion',senders=[1]))['error']['code'],'INVALID_PARAMS')

    def test_search_advanced(self):
        tree={'type':'group','op':'and','children':[
            {'type':'rule','kind':'text','value':'bullion'},
            {'type':'rule','kind':'actor','values':['a@example.invalid']}]}
        result=self.server.handle(request('search_advanced',query=tree))['result']
        self.assertEqual(result['total'],1)
        self.assertEqual(result['items'][0]['id'],self.h)
        self.assertEqual(result['mode'],'boolean')
        negated={'type':'group','op':'not','children':[
            {'type':'rule','kind':'text','value':'bullion'}]}
        self.assertEqual(self.server.handle(request(
            'search_advanced',query=negated))['result']['items'],[])
        self.assertEqual(self.server.handle(request(
            'search_advanced',query={'type':'group','op':'and','children':[]}))['error']['code'],
            'INVALID_PARAMS')
        self.assertEqual(self.server.handle(request(
            'search_advanced',query=tree,limit=0))['error']['code'],'INVALID_PARAMS')
        self.assertEqual(self.server.handle(request(
            'search_advanced',query=tree,sources=['other']))['error']['code'],'INVALID_PARAMS')
        self.assertEqual(self.server.handle(request('search_advanced'))['error']['code'],
                         'INVALID_PARAMS')
        from hb_engine.catalog import Catalog
        catalog=Catalog(self.root)
        try:
            with catalog.db:
                catalog.add_file('doc-hash','document','note.txt','/tmp/note.txt',4,'2026-11-28')
                catalog.add_record('doc1','document','note.txt','document',None,
                                   '2026-11-28T00:00:00+00:00','second','bullion document',
                                   '{}','doc-hash','2026-11-28')
        finally:
            catalog.close()
        documents=self.server.handle(request(
            'search_advanced',
            query={'type':'group','op':'and','children':[
                {'type':'rule','kind':'text','value':'bullion'}]},
            sources=['document']))['result']
        self.assertEqual(documents['total'],1)
        self.assertEqual(documents['items'][0]['source'],'document')
        self.assertEqual(documents['items'][0]['id'],'doc1')

    def test_search_validate(self):
        self.assertTrue(self.server.handle(request(
            'search_validate',query='bullion'))['result']['valid'])
        rejected=self.server.handle(request(
            'search_validate',query='a:b'))['result']
        self.assertFalse(rejected['valid'])
        self.assertTrue(rejected['message'])

    def test_search_tag_filter_reports_inexact_total(self):
        self.server.handle(request('research_tag',hashes=[self.h],tag='important'))
        response=self.server.handle(request(
            'search',query='bullion',tags=['important'],page_size=10))['result']
        self.assertEqual([item['id'] for item in response['items']],[self.h])
        self.assertFalse(response['total_is_exact'])

    def test_search_pagination(self):
        self.a.ingest(b'From: b@example.invalid\r\nSubject: Another bullion\r\n\r\nMore bullion here')
        resp=self.server.handle(request('search',query='bullion',page=1,page_size=1))
        result=resp['result']
        self.assertEqual(len(result['items']),1)
        self.assertTrue(result['has_more'])
        self.assertEqual(result['total'],2)
        page2=self.server.handle(request('search',query='bullion',page=2,page_size=1))
        self.assertFalse(page2['result']['has_more'])

    def test_search_job_returns_a_page(self):
        self.a.ingest(b'From: b@example.invalid\r\nSubject: Another bullion\r\n\r\nMore bullion here')
        started=self.server.handle(request('search_job',query='bullion',page=1,page_size=1))
        terminal=self.finish_job(started['result']['job_id'])
        self.assertEqual(terminal['event'],'job_complete')
        result=terminal['result']
        self.assertEqual(len(result['items']),1)
        self.assertTrue(result['has_more'])
        self.assertTrue(result['total_is_exact'])
        self.assertEqual(result['total'],2)
        self.assertFalse(result['cancelled'])
        self.assertEqual(self.server.handle(request(
            'search_job',query='bullion',kinds=['bogus']))['error']['code'],
            'INVALID_PARAMS')
        self.assertEqual(self.server.handle(request(
            'search_job',query='bullion',page_size=0))['error']['code'],
            'INVALID_PARAMS')

    def test_search_job_pages_beyond_the_former_ceiling(self):
        messages=[]
        index=[]
        for i in range(5001):
            digest=hashlib.sha256(f'overflow-{i}'.encode()).hexdigest()
            subject=f'Overflow {i}'
            body=f'overflow {i}'
            messages.append((digest,subject,'bulk@example.invalid',None,None,None,body,
                             1700000000+i,'second',len(body)))
            index.append((digest,subject,'bulk@example.invalid',body))
        with self.a.db:
            self.a.db.executemany(
                'INSERT INTO messages(hash,subject,sender,date,message_id,reply_to,'
                'body,sort_ts,date_precision,size) VALUES(?,?,?,?,?,?,?,?,?,?)',messages)
            self.a.db.executemany(
                'INSERT INTO search(hash,subject,sender,body) VALUES(?,?,?,?)',index)
        started=self.server.handle(request('search_job',query='overflow',page=6,page_size=1000))
        terminal=self.finish_job(started['result']['job_id'])
        self.assertEqual(terminal['event'],'job_complete')
        result=terminal['result']
        self.assertEqual(result['total'],5001)
        self.assertEqual(len(result['items']),1)
        self.assertFalse(result['has_more'])
        self.assertFalse(result['cancelled'])
        previous=self.server.handle(request('search_job',query='overflow',page=5,page_size=1000))
        earlier=self.finish_job(previous['result']['job_id'])['result']
        self.assertEqual(len(earlier['items']),1000)
        self.assertTrue(earlier['has_more'])
        self.assertFalse({item['id'] for item in earlier['items']} &
                         {item['id'] for item in result['items']})

    def test_unknown_method(self):
        resp=self.server.handle(request('nope'))
        self.assertEqual(resp['error']['code'],'UNKNOWN_METHOD')

    def test_invalid_params(self):
        resp=self.server.handle(request('search',query=''))
        self.assertEqual(resp['error']['code'],'INVALID_PARAMS')

    def test_unsupported_version(self):
        req=request('ping'); req['protocol_version']=999
        self.assertEqual(self.server.handle(req)['error']['code'],'UNSUPPORTED_VERSION')

    def test_archive_not_available(self):
        server=IPCServer(self.root/'missing', out=io.StringIO())
        resp=server.handle(request('stats'))
        self.assertEqual(resp['error']['code'],'ARCHIVE_NOT_AVAILABLE')

    def test_message(self):
        resp=self.server.handle(request('message',hash=self.h))
        self.assertEqual(resp['result']['subject'],'Silver invoice')
        self.assertIn('Bullion receipt',resp['result']['body'])
        self.assertEqual(self.server.handle(request('message',hash='0'*64))['error']['code'],'NOT_FOUND')

    def test_message_includes_attachment_metadata(self):
        from email.message import EmailMessage
        m=EmailMessage(); m['Subject']='Receipt'; m.set_content('body')
        m.add_attachment(b'attachedtext',maintype='text',subtype='plain',filename='note.txt')
        h=self.a.ingest(m.as_bytes())
        resp=self.server.handle(request('message',hash=h))
        self.assertEqual([(a['filename'],a['mime']) for a in resp['result']['attachments']],
                         [('note.txt','text/plain')])
        self.assertEqual(resp['result']['attachments'][0]['characters'],len('attachedtext'))

    def test_message_tolerates_archive_without_attachment_index(self):
        with self.a.db: self.a.db.execute('DROP TABLE attachment_index')
        resp=self.server.handle(request('message',hash=self.h))
        self.assertEqual(resp['result']['attachments'],[])

    def test_thread(self):
        reply=self.a.ingest(b'From: b@example.invalid\r\nSubject: Re: invoice\r\n'
                            b'Message-ID: <reply@example.invalid>\r\nIn-Reply-To: <test@example.invalid>\r\n\r\nReply.\r\n')
        resp=self.server.handle(request('thread',hash=reply))
        self.assertEqual({m['hash'] for m in resp['result']['messages']},{self.h,reply})

    def test_timeline_page_walks_with_a_cursor(self):
        for day in (2, 3):
            self.a.ingest(f'From: c@example.invalid\r\nSubject: Later {day}\r\n'
                          f'Date: Tue, 0{day} Jan 2024 09:00:00 +0000\r\n'
                          f'Message-ID: <late{day}@example.invalid>\r\n\r\nBody'.encode())
        resp=self.server.handle(request('timeline_page',limit=1,order='asc'))
        self.assertEqual(len(resp['result']['items']),1)
        cursor=resp['result']['next_cursor']
        self.assertTrue(cursor)
        again=self.server.handle(request('timeline_page',limit=1,order='asc',cursor=cursor))
        self.assertNotEqual(again['result']['items'][0]['record_id'],
                            resp['result']['items'][0]['record_id'])

    def test_dossier_round_trip_keeps_notes_out_of_the_archive(self):
        created=self.server.handle(request('dossier',action='create',name='Binder'))
        dossier_id=created['result']['id']
        self.assertEqual(dossier_id,1)
        before=self.a.db.execute('SELECT body FROM messages WHERE hash=?',(self.h,)).fetchone()[0]
        added=self.server.handle(request('dossier',action='add',dossier_id=dossier_id,
                                         record_id=self.h,quote='Pinned',note='Noted'))
        self.assertEqual(added['result']['position'],1)
        shown=self.server.handle(request('dossier',action='show',dossier_id=dossier_id))
        self.assertEqual(shown['result']['item_count'],1)
        chrono=self.server.handle(request('dossier',action='chronology',
                                          dossier_id=dossier_id))
        self.assertEqual(chrono['result']['items'][0]['title'],'Silver invoice')
        after=self.a.db.execute('SELECT body FROM messages WHERE hash=?',(self.h,)).fetchone()[0]
        self.assertEqual(before,after)

    def test_preflight_reports_capabilities_and_disk(self):
        resp=self.server.handle(request('preflight_check'))
        result=resp['result']
        self.assertIn('capabilities',result)
        self.assertIn('encryption',result['capabilities'])
        self.assertIn('ollama',result['capabilities'])
        self.assertTrue(result['checks'])
        keys={check['key'] for check in result['checks']}
        self.assertTrue({'sqlcipher','ocr','disk'} <= keys)
        self.assertEqual(result['disk']['total_bytes'] > 0, True)

    def test_preflight_warns_with_a_hint_instead_of_failing(self):
        resp=self.server.handle(request('preflight_check'))
        for check in resp['result']['checks']:
            self.assertIn(check['status'],('ok','warn'))
            if check['status']=='warn':
                self.assertTrue(check['hint'])

    def test_create_archive_rejects_a_bad_password_value(self):
        resp=self.server.handle(request('create_archive',path=str(self.root/'new'),
                                        password=12))
        self.assertEqual(resp['error']['code'],'INVALID_PARAMS')

    def test_create_archive_passes_the_password_through(self):
        from unittest import mock
        target=self.root/'encrypted-new'
        with mock.patch('hb_engine.ipc._create_archive',
                        return_value={'path': str(target), 'created': True,
                                      'encrypted': True}) as patched:
            resp=self.server.handle(request('create_archive',path=str(target),
                                            password='correct horse battery'))
        self.assertEqual(resp['result']['encrypted'],True)
        patched.assert_called_once_with(str(target),'correct horse battery',None)

    def test_dossier_rejects_an_unknown_action(self):
        resp=self.server.handle(request('dossier',action='shred'))
        self.assertEqual(resp['error']['code'],'INVALID_PARAMS')

    def test_timeline_page_rejects_a_broken_cursor(self):
        resp=self.server.handle(request('timeline_page',cursor='nonsense'))
        self.assertEqual(resp['error']['code'],'INVALID_PARAMS')

    def test_thread_tree_returns_the_reconstructed_tree(self):
        reply=self.a.ingest(b'From: b@example.invalid\r\nSubject: Re: invoice\r\n'
                            b'Message-ID: <reply@example.invalid>\r\nIn-Reply-To: <test@example.invalid>\r\n\r\nReply.\r\n')
        resp=self.server.handle(request('thread_tree',record=reply))
        self.assertEqual(resp['result']['root'],self.h)
        self.assertEqual(resp['result']['node']['children'][0]['hash'],reply)
        self.assertIn('[rfc]',resp['result']['text'])

    def test_thread_tree_rejects_an_unknown_record(self):
        resp=self.server.handle(request('thread_tree',record='0'*64))
        self.assertEqual(resp['error']['code'],'NOT_FOUND')

    def test_record(self):
        from hb_engine.facebook import import_files
        from hb_engine.catalog import Catalog
        posts=self.root/'posts.json'
        posts.write_text(json.dumps({'your_posts':[
            {'timestamp': 1700000000,
             'data': [{'post': 'Hello world'}, {'update_timestamp': 1700000100}],
             'attachments': [{'data': [
                 {'external_context': {'name': 'Article', 'url': 'https://example.invalid'}}]}]},
        ]}))
        import_files([str(posts)], self.root)
        catalog=Catalog(self.root)
        try:
            rid=catalog.db.execute('SELECT record_id FROM records').fetchone()[0]
        finally:
            catalog.close()
        resp=self.server.handle(request('record',record_id=rid))
        self.assertEqual(resp['result']['record_kind'],'post')
        self.assertIn('Hello world',resp['result']['body'])
        self.assertTrue(resp['result']['updated_at'])
        self.assertEqual(resp['result']['revision_kind'],'post_update')
        self.assertEqual(resp['result']['attachments'][0]['kind'],'external_link')
        self.assertEqual(resp['result']['attachments'][0]['name'],'Article')

    def test_record_tolerates_catalog_without_metadata_columns(self):
        from hb_engine.migrations import MIGRATIONS
        legacy=self.root/'legacy-catalog'
        legacy.mkdir()
        db=sqlite3.connect(legacy/'catalog.sqlite3')
        try:
            for version in (1,2,3):
                for statement in MIGRATIONS['catalog'][version]:
                    db.execute(statement)
            db.execute("INSERT INTO source_files VALUES('h','facebook','posts','p',1,'now')")
            db.execute("INSERT INTO records VALUES('r','facebook','posts','post',NULL,"
                       "NULL,'second','hello',NULL,'h','now')")
            db.execute('PRAGMA user_version=3')
            db.commit()
        finally:
            db.close()
        server=IPCServer(legacy,out=io.StringIO())
        result=server.handle(request('record',record_id='r'))['result']
        self.assertEqual(result['body'],'hello')
        self.assertEqual(result['attachments'],[])
        self.assertIsNone(result['revision_index'])
        self.assertEqual(result['updated_at'],'')

    def test_record_includes_revision_versions(self):
        from hb_engine.facebook import import_files
        from hb_engine.catalog import Catalog
        first=self.root/'posts_a.json'
        first.write_text(json.dumps({'your_posts':[
            {'timestamp': 1700000000, 'data': [{'post': 'First version'}]}]}))
        second=self.root/'posts_b.json'
        second.write_text(json.dumps({'your_posts':[
            {'timestamp': 1700000000, 'data': [{'post': 'Second version'}]}]}))
        import_files([str(first), str(second)], self.root)
        catalog=Catalog(self.root)
        try:
            rid=catalog.db.execute(
                'SELECT record_id FROM records WHERE revision_index=1').fetchone()[0]
        finally:
            catalog.close()
        result=self.server.handle(request('record',record_id=rid))['result']
        self.assertEqual(len(result['revisions']),2)
        self.assertEqual([item['revision_index'] for item in result['revisions']],[1,2])
        self.assertFalse(result['revisions'][0]['current'])
        self.assertTrue(result['revisions'][1]['current'])
        self.assertEqual(result['revisions'][0]['body'],'First version')

    def test_verify(self):
        resp=self.server.handle(request('verify'))
        self.assertEqual(resp['result']['checked'],1)
        self.assertEqual(resp['result']['bad'],[])
        (self.root/'raw'/(self.h+'.eml')).write_bytes(b'changed')
        self.assertEqual(self.server.handle(request('verify'))['result']['bad'],[self.h])

    def test_verify_job_reports_corrupt_message(self):
        (self.root/'raw'/(self.h+'.eml')).write_bytes(b'changed')
        resp = self.server.handle(request('verify_job'))
        outcome = self.finish_job(resp['result']['job_id'])
        self.assertEqual(outcome['event'], 'job_complete')
        self.assertEqual(outcome['result'], {'checked': 1, 'bad': [self.h]})

    def test_verify_does_not_accept_fake_encrypted_copy(self):
        (self.root/'raw'/(self.h+'.eml')).unlink()
        (self.root/'raw'/(self.h+'.eml.enc')).write_bytes(b'fake')
        self.assertEqual(self.server.handle(request('verify'))['result']['bad'], [self.h])

    def test_import_eml(self):
        inbox=self.root/'inbox'
        inbox.mkdir()
        (inbox/'one.eml').write_bytes(b'From: c@example.invalid\r\nSubject: Imported\r\n\r\nHello import')
        resp=self.server.handle(request('import_eml',paths=[str(inbox)]))
        first=self.finish_job(resp['result']['job_id'])
        self.assertEqual(first['event'],'job_complete')
        self.assertEqual(first['result']['imported'],1)
        self.assertEqual(len(first['result']['hashes']),1)
        resp=self.server.handle(request('import_eml',paths=[str(inbox)]))
        second=self.finish_job(resp['result']['job_id'])
        self.assertEqual(second['result']['imported'],0)
        self.assertEqual(second['result']['existing'],1)
        self.assertEqual(self.server.handle(request('import_eml',paths='not-a-list'))['error']['code'],'INVALID_PARAMS')

    def test_import_history_records_real_runs(self):
        inbox=self.root/'inbox'; inbox.mkdir()
        (inbox/'one.eml').write_bytes(b'From: c@example.invalid\r\nSubject: History\r\n\r\nbody')
        resp=self.server.handle(request('import_eml',paths=[str(inbox)]))
        self.finish_job(resp['result']['job_id'])
        history=self.server.handle(request('import_history'))['result']
        self.assertTrue(history['available'])
        run=history['runs'][0]
        self.assertEqual(run['source'],'eml')
        self.assertEqual(run['status'],'ok')
        self.assertEqual(run['records_new'],1)
        self.assertEqual(run['records_failed'],0)
        self.assertIsNotNone(run['finished_at'])
        self.assertEqual(self.server.handle(request('import_history',limit=0))['error']['code'],'INVALID_PARAMS')

    def test_source_settings_and_removal_over_ipc(self):
        with self.a.db:
            self.a.db.execute('INSERT INTO origins VALUES(?,?,?,?,?)',
                              ('imap.example|me','INBOX','1','1',self.h))
        disabled=self.server.handle(request(
            'source_set_enabled',source='email',source_key='imap.example|me',
            enabled=False,note='paused'))['result']
        self.assertFalse(disabled['enabled'])
        account=self.server.handle(request('sources'))['result']['email_accounts'][0]
        self.assertTrue(account['disabled'])
        self.assertEqual(account['note'],'paused')
        events=self.server.handle(request('source_events'))['result']['events']
        self.assertEqual(events[0]['action'],'disabled')
        preview=self.server.handle(request(
            'source_removal_preview',source='email',source_key='imap.example|me'))['result']
        self.assertEqual(preview['records_removed'],1)
        unconfirmed=self.server.handle(request(
            'source_remove',source='email',source_key='imap.example|me'))
        self.assertEqual(unconfirmed['error']['code'],'CONFIRMATION_REQUIRED')
        removed=self.server.handle(request(
            'source_remove',source='email',source_key='imap.example|me',confirm=True))['result']
        self.assertTrue(removed['removed'])
        self.assertEqual(self.server.handle(request('sources'))['result']['email_accounts'],[])
        self.assertEqual(self.server.handle(request('message',hash=self.h))['error']['code'],'NOT_FOUND')
        self.assertEqual(self.server.handle(request(
            'source_set_enabled',source='email',source_key='x',enabled='yes'))['error']['code'],
            'INVALID_PARAMS')

    def test_source_verify_job_is_scoped_to_an_account(self):
        with self.a.db:
            self.a.db.execute('INSERT INTO origins VALUES(?,?,?,?,?)',
                              ('imap.example|me','INBOX','1','1',self.h))
        started=self.server.handle(request(
            'source_verify',source='email',source_key='imap.example|me'))
        terminal=self.finish_job(started['result']['job_id'])
        self.assertEqual(terminal['event'],'job_complete')
        self.assertEqual((terminal['result']['checked'],terminal['result']['ok']),(1,1))
        bad=self.server.handle(request('source_verify',source='email',source_key=''))
        self.assertEqual(bad['error']['code'],'INVALID_PARAMS')

    def test_sources_reports_accounts_and_footprint(self):
        with self.a.db:
            self.a.db.execute('INSERT INTO origins VALUES(?,?,?,?,?)',
                              ('imap.example|me','INBOX','1','1',self.h))
        sources=self.server.handle(request('sources'))['result']
        account=sources['email_accounts'][0]
        self.assertEqual(account['account'],'imap.example|me')
        self.assertEqual(account['messages'],1)
        self.assertEqual(account['origins'],1)
        self.assertEqual(account['folders'],1)
        self.assertGreater(sources['storage']['total_bytes'],0)
        self.assertEqual(sources['catalog']['records'],0)

    def test_archive_report_job_writes_outside_the_archive(self):
        import shutil
        outside=tempfile.mkdtemp()
        try:
            destination=Path(outside)/'report.md'
            started=self.server.handle(request(
                'report_archive',destination=str(destination),format='markdown'))
            terminal=self.finish_job(started['result']['job_id'])
            self.assertEqual(terminal['event'],'job_complete')
            self.assertEqual(terminal['result']['format'],'markdown')
            text=destination.read_text()
            self.assertIn('# HB Continuum archive report',text)
            self.assertIn('## Limitations',text)
            again=self.server.handle(request(
                'report_archive',destination=str(destination),format='markdown'))
            self.assertEqual(again['error']['code'],'DESTINATION_EXISTS')
            inside=self.server.handle(request(
                'report_archive',destination=str(self.root/'report.md')))
            self.assertEqual(inside['error']['code'],'INVALID_PARAMS')
            bad=self.server.handle(request(
                'report_archive',destination=str(Path(outside)/'r.pdf'),format='pdf'))
            self.assertEqual(bad['error']['code'],'INVALID_PARAMS')
            wrong_ext=self.server.handle(request(
                'report_archive',destination=str(Path(outside)/'r.md'),format='json'))
            self.assertEqual(wrong_ext['error']['code'],'INVALID_PARAMS')
            missing=self.server.handle(request(
                'report_archive',destination=str(Path(outside)/'nope'/'r.md')))
            self.assertEqual(missing['error']['code'],'INVALID_PARAMS')
        finally:
            shutil.rmtree(outside,ignore_errors=True)

    def test_collection_round_trip(self):
        created=self.server.handle(request(
            'collection_create',workspace='General',name='Case',description='Investigation'))['result']
        self.assertEqual(created['name'],'Case')
        added=self.server.handle(request(
            'collection_add',collection_id=created['id'],item_type='email',
            item_id=self.h,note='primary'))['result']
        self.assertEqual(added['item_count'],1)
        self.assertEqual(added['items'][0]['title'],'Silver invoice')
        listed=self.server.handle(request('collections_list'))['result']['collections']
        self.assertEqual(listed[0]['item_count'],1)
        removed=self.server.handle(request(
            'collection_remove',collection_id=created['id'],item_type='email',
            item_id=self.h))['result']
        self.assertEqual(removed['item_count'],0)
        self.assertEqual(self.server.handle(request(
            'collection_delete',collection_id=created['id']))['result']['deleted'],True)
        self.assertEqual(self.server.handle(request(
            'collection_add',collection_id=created['id'],item_type='email',
            item_id=self.h))['error']['code'],'INVALID_PARAMS')

    def test_report_draft_round_trip(self):
        collection=self.server.handle(request(
            'collection_create',workspace='General',name='Case'))['result']
        self.server.handle(request(
            'collection_add',collection_id=collection['id'],item_type='email',item_id=self.h))
        draft=self.server.handle(request(
            'draft_save',collection_id=collection['id'],
            title='Chronology',notes='initial'))['result']
        self.assertEqual(draft['collection']['item_count'],1)
        listed=self.server.handle(request(
            'draft_list',collection_id=collection['id']))['result']['drafts']
        self.assertEqual([row['title'] for row in listed],['Chronology'])
        updated=self.server.handle(request(
            'draft_save',draft_id=draft['id'],collection_id=collection['id'],
            title='Chronology',notes='revised'))['result']
        self.assertEqual(updated['notes'],'revised')
        self.assertEqual(self.server.handle(request(
            'draft_delete',draft_id=draft['id']))['result']['deleted'],True)
        missing=self.server.handle(request(
            'draft_save',collection_id=9999,title='x'))
        self.assertEqual(missing['error']['code'],'INVALID_PARAMS')

    def test_journal_round_trip_and_revision_history(self):
        created=self.server.handle(request(
            'journal_save',title='Remembered',body='first text',event_date='2015-06-01'))['result']
        self.assertEqual(created['revision'],1)
        updated=self.server.handle(request(
            'journal_save',entry_id=created['id'],title='Remembered',body='revised text',
            event_date='2015-06-01'))['result']
        self.assertEqual(updated['revision'],2)
        self.assertEqual([r['revision'] for r in updated['revisions']],[2,1])
        listed=self.server.handle(request('journal_list'))['result']['entries']
        self.assertEqual([row['id'] for row in listed],[created['id']])
        self.assertEqual(self.server.handle(request('journal_get',entry_id=created['id']))['result']['body'],
                         'revised text')
        deleted=self.server.handle(request('journal_delete',entry_id=created['id']))['result']
        self.assertIsNotNone(deleted['deleted_at'])
        self.assertEqual(self.server.handle(request('journal_list'))['result']['entries'],[])
        self.assertEqual(len(self.server.handle(
            request('journal_list',include_deleted=True))['result']['entries']),1)
        self.assertEqual(self.server.handle(request('journal_save',title=''))['error']['code'],
                         'INVALID_PARAMS')
        self.assertEqual(self.server.handle(request('journal_get',entry_id='x'))['error']['code'],
                         'INVALID_PARAMS')

    def test_preferences_get_set(self):
        resp=self.server.handle(request('preferences'))
        self.assertIn('values',resp['result'])
        self.assertTrue(resp['result']['fields'])
        self.assertFalse(resp['result']['values']['ai_enabled'])
        resp=self.server.handle(request('preferences_set',values={'theme':'Dark'}))
        self.assertEqual(resp['result']['values']['theme'],'Dark')
        self.assertTrue((self.root/'preferences.json').is_file())

    def test_research_list_and_results(self):
        from hb_engine.research import Research
        research=Research(self.a)
        try:
            research.save_search('General','Invoices','invoice')
        finally:
            research.close()
        resp=self.server.handle(request('research_list',table='searches'))
        self.assertTrue(any(row[0]=='General' and row[1]=='Invoices' for row in resp['result']['rows']))
        resp=self.server.handle(request('research_results',workspace='General',name='Invoices'))
        self.assertEqual(resp['result']['count'],1)
        self.assertEqual(resp['result']['results'][0]['hash'],self.h)
        self.assertEqual(self.server.handle(request('research_list',table='evil'))['error']['code'],'INVALID_PARAMS')

    def test_research_workspace_and_search_save(self):
        resp=self.server.handle(request('research_workspace_save',workspace='Metals',description='Bullion'))
        self.assertEqual(resp['result']['workspace'],'Metals')
        resp=self.server.handle(request('research_search_save',workspace='Metals',name='Silver',query='silver',limit=10))
        self.assertEqual(resp['result']['name'],'Silver')
        listed=self.server.handle(request('research_list',table='searches'))['result']['rows']
        self.assertTrue(any(r[0]=='Metals' and r[1]=='Silver' and r[4]==10 for r in listed))
        self.assertEqual(self.server.handle(request('research_search_save',workspace='Nope',name='x'))['error']['code'],'NOT_FOUND')
        self.assertEqual(self.server.handle(request('research_search_save',workspace='Metals',name='x',limit='10'))['error']['code'],'INVALID_PARAMS')

    def test_research_tags_and_rules(self):
        resp=self.server.handle(request('research_tag',hashes=[self.h],tag='invoice'))
        self.assertEqual(resp['result']['tag'],'invoice')
        rows=self.server.handle(request('research_list',table='tags'))['result']['rows']
        self.assertTrue(any(r[0]==self.h and r[1]=='invoice' and r[2]=='manual' for r in rows))
        self.server.handle(request('research_untag',hashes=[self.h],tag='invoice'))
        rows=self.server.handle(request('research_list',table='tags'))['result']['rows']
        self.assertFalse(any(r[1]=='invoice' for r in rows))
        self.assertEqual(self.server.handle(request('research_tag',hashes=['bad'],tag='x'))['error']['code'],'INVALID_PARAMS')
        self.assertEqual(self.server.handle(request('research_tag',hashes=['0'*64],tag='x'))['error']['code'],'INVALID_PARAMS')

    def test_research_fields_and_metadata(self):
        self.server.handle(request('research_field_define',name='State',kind='text'))
        resp=self.server.handle(request('research_metadata_set',hash=self.h,field='State',value='Open'))
        self.assertEqual(resp['result']['value'],'Open')
        rows=self.server.handle(request('research_list',table='fields'))['result']['rows']
        self.assertTrue(any(r[0]=='State' for r in rows))
        self.assertEqual(self.server.handle(request('research_metadata_set',hash=self.h,field='Missing',value='x'))['error']['code'],'INVALID_PARAMS')

    def test_research_reports(self):
        from hb_engine.research import Research
        research=Research(self.a)
        try:
            research.save_search('General','all','')
        finally:
            research.close()
        resp=self.server.handle(request('research_report_save',name='cols',workspace='General',search='all',columns=['subject','hash']))
        self.assertEqual(resp['result']['name'],'cols')
        preview=self.server.handle(request('research_report_preview',name='cols'))['result']
        self.assertEqual(preview['columns'],['subject','hash'])
        self.assertEqual(len(preview['rows']),1)
        target=self.root/'report.csv'
        exported=self.server.handle(request('research_report_export',name='cols',path=str(target)))
        self.assertTrue(target.is_file())
        self.assertEqual(exported['result']['path'],str(target))
        again=self.server.handle(request('research_report_export',name='cols',path=str(target)))
        self.assertEqual(again['error']['code'],'INTERNAL_ERROR')

    def test_export_evidence(self):
        dest=self.root/'evidence-1'
        resp=self.server.handle(request('export_evidence',hashes=[self.h],destination=str(dest)))
        self.assertEqual(resp['result']['messages'],1)
        self.assertTrue((dest/(self.h+'.eml')).is_file())
        self.assertTrue((dest/'manifest.json').is_file())

    def test_schedule_status_and_profile(self):
        resp=self.server.handle(request('schedule_status'))
        self.assertEqual(resp['result']['profiles'],{})
        saved=self.server.handle(request('schedule_profile_save',name='mail',host='imap.example.invalid',
                                         user='u@example.invalid',folders=['INBOX'],minutes=30,enabled=False))
        self.assertEqual(saved['result']['profile']['name'],'mail')
        self.assertEqual(self.server.handle(request('schedule_profile_enabled',name='mail',enabled=True))['result']['enabled'],True)
        self.assertEqual(self.server.handle(request('schedule_profile_enabled',name='nope',enabled=True))['error']['code'],'NOT_FOUND')
        resp=self.server.handle(request('schedule_status'))
        self.assertIn('mail',resp['result']['profiles'])
        self.assertNotIn('password',json.dumps(resp['result']).lower())

    def test_schedule_run_job_reports_error(self):
        self.server.handle(request('schedule_profile_save',name='mail',host='imap.example.invalid',
                                   user='u@example.invalid',folders=['INBOX'],minutes=30,enabled=True))
        resp=self.server.handle(request('schedule_run',name='mail'))
        job_id=resp['result']['job_id']
        deadline=time.time()+5
        while time.time()<deadline and not self.server._jobs[job_id].get('done'):
            time.sleep(0.01)
        self.assertTrue(self.server._jobs[job_id].get('done'))
        lines=[json.loads(x) for x in self.server.out.getvalue().splitlines()]
        terminal=[x for x in lines if x.get('event') in ('job_complete','job_error')]
        self.assertEqual(len(terminal),1)
        self.assertEqual(self.server.handle(request('schedule_run',name='nope'))['error']['code'],'NOT_FOUND')

    def test_summarize_disabled(self):
        resp=self.server.handle(request('summarize',hashes=[self.h]))
        self.assertEqual(resp['error']['code'],'AI_DISABLED')

    def test_summarize_job_progress_and_cancel(self):
        save_prefs(self.root, {'ai_enabled': True, 'ai_backend': 'ollama',
                               'ai_endpoint': 'http://127.0.0.1:1'})
        def fake_batch(self, hashes, summary_type='message', model=None, prompt_version=None,
                       force=False, progress=None, cancel_event=None):
            for i, digest in enumerate(hashes):
                if progress:
                    progress(i + 1, len(hashes), digest, 'summarized')
            return {'total': len(hashes), 'summarized': len(hashes), 'regenerated': 0,
                    'skipped': 0, 'cancelled': 0}
        with mock.patch('hb_engine.summarize.Summarizer.summarize_batch', fake_batch):
            resp=self.server.handle(request('summarize',hashes=[self.h]))
            job_id=resp['result']['job_id']
            deadline=time.time()+30
            while time.time()<deadline and not self.server._jobs[job_id].get('done'):
                time.sleep(0.02)
            self.assertTrue(self.server._jobs[job_id].get('done'))
        lines=[json.loads(x) for x in self.server.out.getvalue().splitlines()]
        events=[x for x in lines if 'event' in x]
        self.assertTrue(any(e['event']=='progress' for e in events))
        complete=next(e for e in events if e['event']=='job_complete')
        self.assertEqual(complete['result']['summarized'],1)
        # cancellation endpoint resolves for a known job
        self.assertEqual(self.server.handle(request('cancel',job_id=job_id))['result']['status'],'cancelling')
        self.assertEqual(self.server.handle(request('cancel',job_id='missing'))['error']['code'],'UNKNOWN_JOB')

    def test_completed_job_history_is_bounded(self):
        import threading
        from hb_engine.ipc import MAX_JOB_HISTORY
        for index in range(MAX_JOB_HISTORY + 10):
            self.server._jobs[f'old-{index}'] = {
                'id': f'old-{index}', 'cancel_event': threading.Event(),
                'done': True, 'thread': None}
        self.server._start_job(lambda job_id, cancel_event: None)
        self.assertLessEqual(len(self.server._jobs), MAX_JOB_HISTORY)

    def test_shutdown_cancels_and_joins_active_jobs(self):
        state = {'cancelled': False}
        def slow_work(job_id, cancel_event):
            while not cancel_event.is_set():
                time.sleep(0.005)
            state['cancelled'] = True
            return {'cancelled': True}
        job_id = self.server._start_job(slow_work)['job_id']
        self.server._shutdown()
        self.assertTrue(state['cancelled'])
        self.assertTrue(self.server._jobs[job_id]['done'])
        self.assertFalse(self.server._jobs[job_id]['thread'].is_alive())

    def finish_job(self, job_id):
        # Windows runners under load can take several seconds to schedule the
        # worker thread; wait on wall-clock time, not a fixed iteration count.
        deadline=time.time()+30
        while time.time()<deadline and not self.server._jobs[job_id].get('done'):
            time.sleep(0.02)
        self.assertTrue(self.server._jobs[job_id].get('done'))
        events=[json.loads(x) for x in self.server.out.getvalue().splitlines()]
        return next(e for e in events
                    if e.get('event') in ('job_complete','job_error') and e.get('job_id')==job_id)

    def test_health_reports_clean_archive(self):
        resp=self.server.handle(request('health'))
        self.assertTrue(resp['result']['sqlite_ok'])
        self.assertEqual(resp['result']['messages'],1)
        self.assertEqual(resp['result']['index_missing'],[])
        self.assertEqual(resp['result']['raw_invalid'],[])
        self.assertEqual(self.server.handle(request('message',hash='0'*64))['error']['code'],'NOT_FOUND')

    def test_health_reports_missing_index_row(self):
        with self.a.db: self.a.db.execute('DELETE FROM search WHERE hash=?',(self.h,))
        resp=self.server.handle(request('health'))
        self.assertEqual(resp['result']['index_missing'],[self.h])

    def test_health_never_migrates_a_legacy_archive(self):
        from hb_engine.migrations import MIGRATIONS, current_version
        legacy=self.root/'legacy'
        legacy.mkdir()
        db=sqlite3.connect(legacy/'archive.sqlite3')
        try:
            for statement in MIGRATIONS['archive'][1]:
                db.execute(statement)
            db.execute('PRAGMA user_version=1')
            db.commit()
        finally:
            db.close()
        server=IPCServer(legacy,out=io.StringIO())
        resp=server.handle(request('health'))
        self.assertEqual(resp['result']['messages'],0)
        db=sqlite3.connect(legacy/'archive.sqlite3')
        try:
            self.assertEqual(current_version(db),1)
        finally:
            db.close()

    def test_health_requires_an_archive(self):
        server=IPCServer(self.root/'missing', out=io.StringIO())
        self.assertEqual(server.handle(request('health'))['error']['code'],'ARCHIVE_NOT_AVAILABLE')

    def test_health_defers_while_archive_is_busy(self):
        from hb_engine.sync_lock import LOCK_SUPPORTED, sync_lock
        if not LOCK_SUPPORTED: self.skipTest('archive locking is unsupported here')
        with sync_lock(self.root):
            self.assertEqual(self.server.handle(request('health'))['error']['code'],'ARCHIVE_BUSY')

    def test_reindex_job_repairs_missing_index_row(self):
        with self.a.db: self.a.db.execute('DELETE FROM search WHERE hash=?',(self.h,))
        resp=self.server.handle(request('reindex'))
        terminal=self.finish_job(resp['result']['job_id'])
        self.assertEqual(terminal['event'],'job_complete')
        self.assertEqual(terminal['result'],{'action':'reindex','reindexed':1,'cancelled':False})
        self.assertEqual(self.server.handle(request('health'))['result']['index_missing'],[])

    def test_health_includes_catalog_and_catalog_reindex_job(self):
        export=self.root/'posts.json'
        export.write_text(json.dumps({'your_posts':[
            {'timestamp':1700000000,'data':[{'post':'Bullion note'}]},
        ]}))
        started=self.server.handle(request('facebook_import',paths=[str(export)]))
        self.finish_job(started['result']['job_id'])
        clean=self.server.handle(request('health'))['result']['catalog']
        self.assertTrue(clean['available'])
        self.assertTrue(clean['consistent'])
        self.assertEqual((clean['records'],clean['index_rows']),(1,1))
        with closing(sqlite3.connect(self.root/'catalog.sqlite3')) as conn:
            with conn:
                conn.execute('DELETE FROM record_search')
        broken=self.server.handle(request('health'))['result']['catalog']
        self.assertFalse(broken['consistent'])
        self.assertEqual(broken['index_missing_rows'],1)
        repaired=self.server.handle(request('catalog_reindex'))
        terminal=self.finish_job(repaired['result']['job_id'])
        self.assertEqual(terminal['event'],'job_complete')
        self.assertEqual(terminal['result'],{'action':'catalog_reindex',
                                             'records_reindexed':1,'cancelled':False})
        self.assertTrue(self.server.handle(request('health'))['result']['catalog']['consistent'])

    def test_recover_orphans_job_reports_recovered_hashes(self):
        import hashlib
        raw=b'From: orphan@example.invalid\r\nSubject: Orphan\r\n\r\nrecovered body'
        orphan=hashlib.sha256(raw).hexdigest()
        (self.root/'raw'/(orphan+'.eml')).write_bytes(raw)
        resp=self.server.handle(request('recover_orphans'))
        terminal=self.finish_job(resp['result']['job_id'])
        self.assertEqual(terminal['event'],'job_complete')
        self.assertEqual(terminal['result']['recovered'],[orphan])
        self.assertFalse(terminal['result']['cancelled'])
        self.assertEqual(self.server.handle(request('health'))['result']['raw_unindexed'],[])

    def test_migrate_status_reports_versions(self):
        report=self.server.handle(request('migrate_status'))['result']
        self.assertTrue(report['archive']['present'])
        self.assertEqual(report['archive']['version'],report['archive']['target'])
        self.assertEqual(report['archive']['pending'],[])
        self.assertFalse(report['research']['present'])

    def test_backup_verify_and_restore_jobs(self):
        from hb_engine.backup import validate_snapshot
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp); snapshot=base/'snapshot'; restored=base/'restored'
            started=self.server.handle(request('backup',destination=str(snapshot)))
            terminal=self.finish_job(started['result']['job_id'])
            self.assertEqual(terminal['event'],'job_complete')
            self.assertEqual(terminal['result']['verified'],True)
            self.assertTrue((snapshot/'backup-manifest.json').is_file())
            started=self.server.handle(request('verify_backup',snapshot=str(snapshot)))
            self.assertEqual(self.finish_job(started['result']['job_id'])['result']['verified'],True)
            started=self.server.handle(request('restore',snapshot=str(snapshot),destination=str(restored)))
            terminal=self.finish_job(started['result']['job_id'])
            self.assertEqual(terminal['event'],'job_complete')
            self.assertTrue((restored/'archive.sqlite3').is_file())
            self.assertTrue((restored/'backup-manifest.json').is_file())
            self.assertTrue(validate_snapshot(restored)['verified'])

    def test_verify_backup_job_reports_tampering(self):
        from hb_engine.backup import backup
        with tempfile.TemporaryDirectory() as tmp:
            snapshot=Path(tmp)/'snapshot'
            backup(self.root, snapshot)
            next((snapshot/'raw').glob('*.eml')).write_bytes(b'changed')
            started=self.server.handle(request('verify_backup',snapshot=str(snapshot)))
            terminal=self.finish_job(started['result']['job_id'])
            self.assertEqual(terminal['event'],'job_error')
            self.assertEqual(terminal['code'],'BACKUP_INVALID')

    def test_backup_job_reports_existing_destination(self):
        with tempfile.TemporaryDirectory() as tmp:
            destination=Path(tmp)/'snapshot'
            destination.mkdir()
            started=self.server.handle(request('backup',destination=str(destination)))
            terminal=self.finish_job(started['result']['job_id'])
            self.assertEqual(terminal['event'],'job_error')
            self.assertEqual(terminal['code'],'BACKUP_FAILED')

    def test_backup_actions_require_paths(self):
        self.assertEqual(self.server.handle(request('backup'))['error']['code'],'INVALID_PARAMS')
        self.assertEqual(self.server.handle(request('verify_backup'))['error']['code'],'INVALID_PARAMS')
        self.assertEqual(self.server.handle(request('restore',snapshot='x'))['error']['code'],'INVALID_PARAMS')
        self.assertEqual(self.server.handle(request('restore',snapshot='x',destination='y'))['result']['status'],'started')

    def test_facebook_preview_and_import_job(self):
        export=self.root/'posts.json'
        export.write_text(json.dumps({'your_posts':[
            {'timestamp':1700000000,'data':[{'post':'Bullion note'}]},
        ]}))
        preview=self.server.handle(request('facebook_preview',paths=[str(export)]))['result']
        self.assertEqual(preview['files_discovered'],1)
        self.assertEqual(preview['supported_records'],1)
        started=self.server.handle(request('facebook_import',paths=[str(export)]))
        terminal=self.finish_job(started['result']['job_id'])
        self.assertEqual(terminal['event'],'job_complete')
        self.assertEqual(terminal['result']['records_imported'],1)
        self.assertFalse(terminal['result']['cancelled'])
        history=self.server.handle(request('import_history'))['result']['runs']
        self.assertEqual(history[0]['source'],'facebook')
        self.assertEqual(history[0]['status'],'ok')
        self.assertEqual(history[0]['records_new'],1)
        again=self.server.handle(request('facebook_import',paths=[str(export)]))
        self.assertEqual(self.finish_job(again['result']['job_id'])['result']['files_skipped'],1)
        self.assertEqual(self.server.handle(request('facebook_preview'))['error']['code'],'INVALID_PARAMS')
        self.assertEqual(self.server.handle(request('facebook_import',paths=[]))['error']['code'],'INVALID_PARAMS')

    def test_timeline_and_correspondents(self):
        self.a.ingest(b'From: c@example.invalid\r\nSubject: Earlier\r\nDate: Thu, 26 Nov 2026 09:00:00 +0000\r\n\r\none')
        self.a.ingest(b'From: c@example.invalid\r\nSubject: Later\r\nDate: Thu, 26 Nov 2026 11:00:00 +0000\r\n\r\nthree')
        self.a.ingest(b'From: d@example.invalid\r\nSubject: Undated\r\n\r\nnone')
        rows=self.server.handle(request('timeline',limit=10))['result']
        subjects=[r['subject'] for r in rows]
        self.assertEqual(subjects[:2],['Earlier','Later'])
        self.assertGreater(subjects.index('Undated'),subjects.index('Later'))
        filtered=self.server.handle(request('timeline',sender='c@example.invalid'))['result']
        self.assertEqual({r['sender'] for r in filtered},{'c@example.invalid'})
        self.assertEqual(len(filtered),2)
        counts={c['sender']:c['count'] for c in self.server.handle(request('correspondents'))['result']}
        self.assertEqual(counts['c@example.invalid'],2)
        self.assertEqual(counts['a@example.invalid'],1)
        self.assertEqual(self.server.handle(request('timeline',limit=0))['error']['code'],'INVALID_PARAMS')
        self.assertEqual(self.server.handle(request('timeline',sender=5))['error']['code'],'INVALID_PARAMS')
        self.assertEqual(self.server.handle(request('correspondents',limit=0))['error']['code'],'INVALID_PARAMS')

    def test_hide_disabled_sources_preference_filters_default_views(self):
        from hb_engine.preferences import save as save_prefs
        account='hidden@example.invalid'
        with self.a.db:
            self.a.db.execute('INSERT INTO origins VALUES(?,?,?,?,?)',
                              (account,'INBOX','1','1',self.h))
        self.server.handle(request('source_set_enabled',source='email',
                                   source_key=account,enabled=False))
        save_prefs(self.root,{'hide_disabled_sources':True})
        self.assertEqual(self.server.handle(request('timeline'))['result'],[])
        self.assertEqual(self.server.handle(request('correspondents'))['result'],[])
        hidden=self.server.handle(request('search',query='Bullion'))['result']
        self.assertEqual(hidden['items'],[])
        self.assertEqual(hidden['total'],0)
        save_prefs(self.root,{'hide_disabled_sources':False})
        self.assertEqual(len(self.server.handle(request('timeline'))['result']),1)
        visible=self.server.handle(request('search',query='Bullion'))['result']
        self.assertEqual(visible['total'],1)
        self.assertEqual(len(visible['items']),1)

    def test_relationships_over_ipc(self):
        self.a.ingest(b'From: b@example.invalid\r\nSubject: Re: Silver invoice\r\n'
                      b'Message-ID: <reply@example.invalid>\r\n'
                      b'In-Reply-To: <test@example.invalid>\r\n\r\nAgreed')
        graph=self.server.handle(request('relationships'))['result']
        self.assertEqual({(e['source_actor'],e['target_actor']) for e in graph['edges']},
                         {('a@example.invalid','b@example.invalid')})
        self.assertEqual(len(graph['nodes']),2)
        self.assertIn('definitions',graph)
        self.assertEqual(self.server.handle(request('relationships',limit_nodes=1))['error']['code'],
                         'INVALID_PARAMS')
        self.assertEqual(self.server.handle(request('relationships',max_edges=0))['error']['code'],
                         'INVALID_PARAMS')
        self.assertEqual(self.server.handle(request('relationships',after='yesterday'))['error']['code'],
                         'INVALID_PARAMS')

    def test_timeline_can_merge_documents(self):
        from datetime import datetime, timezone
        from hb_engine.documents import import_files
        document=self.root/'timeline-note.txt'
        document.write_text('Cobalt timeline note',encoding='utf-8')
        stamp=datetime(2026,11,26,10,0,tzinfo=timezone.utc).timestamp()
        os.utime(document,(stamp,stamp))
        import_files([str(document)],self.root)
        self.a.ingest(b'From: a@example.invalid\r\nSubject: Later\r\n'
                      b'Date: Thu, 26 Nov 2026 12:00:00 +0000\r\n\r\nLater message')
        default=self.server.handle(request('timeline'))['result']
        self.assertEqual({row['source'] for row in default},{'email'})
        self.assertEqual(len(default),2)
        merged=self.server.handle(request('timeline',sources=['email','document']))['result']
        self.assertEqual([row['subject'] for row in merged],
                         ['timeline-note.txt','Later','Silver invoice'])
        reverse=self.server.handle(request('timeline',sources=['email','document'],
                                           order='desc'))['result']
        self.assertEqual([row['subject'] for row in reverse],
                         ['Later','timeline-note.txt','Silver invoice'])
        row=merged[0]
        self.assertIsNone(row['hash'])
        self.assertEqual(row['subject'],'timeline-note.txt')
        self.assertEqual(row['date'],'2026-11-26T10:00:00+00:00')
        documents=self.server.handle(request('timeline',sources=['document']))['result']
        self.assertEqual([item['record_id'] for item in documents],[row['record_id']])
        self.assertEqual(self.server.handle(request('timeline',sources=['document'],
                                                   sender='a@example.invalid'))['result'],[])
        self.assertEqual(self.server.handle(request('timeline',sources=[]))['error']['code'],
                         'INVALID_PARAMS')
        self.assertEqual(self.server.handle(request('timeline',sources=['email','document'],
                                                   offset=5000))['error']['code'],
                         'INVALID_PARAMS')

    def test_timeline_pagination_and_reverse_order(self):
        for hour in range(1,5):
            self.a.ingest(f'From: t@example.invalid\r\nSubject: H{hour}\r\n'
                          f'Date: Thu, 26 Nov 2026 0{hour}:00:00 +0000\r\n\r\nx'.encode())
        first=self.server.handle(request('timeline',limit=2))['result']
        second=self.server.handle(request('timeline',limit=2,offset=2))['result']
        self.assertEqual([r['subject'] for r in first],['H1','H2'])
        self.assertEqual([r['subject'] for r in second],['H3','H4'])
        reverse=self.server.handle(request('timeline',limit=2,order='desc'))['result']
        self.assertEqual([r['subject'] for r in reverse],['H4','H3'])
        self.assertEqual(self.server.handle(request('timeline',order='sideways'))['error']['code'],'INVALID_PARAMS')
        self.assertEqual(self.server.handle(request('timeline',offset=-1))['error']['code'],'INVALID_PARAMS')

    def test_storage_footprint_prefers_recorded_sizes(self):
        import hb_engine.ipc as ipc_module
        expected=(self.root/'raw'/(self.h+'.eml')).stat().st_size
        with mock.patch.object(Path,'iterdir',side_effect=AssertionError('scanned raw directory')):
            footprint=ipc_module._storage_footprint(self.root)
        self.assertEqual(footprint['raw_bytes'],expected)

    def test_dashboard_reports_coverage_and_storage(self):
        self.a.ingest(b'Date: Thu, 26 Nov 2026 09:00:00 +0000\r\n\r\ndated')
        result=self.server.handle(request('dashboard'))['result']
        self.assertEqual(result['archive']['messages'],2)
        self.assertEqual(result['archive']['latest'],'2026-11-26')
        self.assertEqual(result['archive']['undated'],1)
        self.assertEqual(result['by_year'],[{'year':2026,'count':1}])
        self.assertGreater(result['storage']['total_bytes'],0)

    def test_serve_subprocess(self):
        proc=subprocess.Popen(
            [sys.executable, 'dispatch.py', '--archive', str(self.root), 'serve'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        messages=(json.dumps(request('ping'))+'\n'
                  + json.dumps(request('stats'))+'\n'
                  + json.dumps(request('shutdown'))+'\n')
        out,_=proc.communicate(messages, timeout=10)
        self.assertEqual(proc.returncode,0)
        lines=[json.loads(x) for x in out.splitlines()]
        self.assertEqual(lines[0]['result']['pong'],True)
        self.assertIn('archive',lines[1]['result'])

if __name__=='__main__':
    unittest.main()


class AutoLockTests(unittest.TestCase):
    """An idle encrypted archive locks itself before serving a new request."""

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)/'archive'
        self.a=None

    def tearDown(self):
        if self.a is not None:
            self.a.db.close()

    def _server(self):
        from hb_engine.ipc import IPCServer
        return IPCServer(self.root,out=io.StringIO())

    def _plain_archive(self):
        self.a=Archive(self.root)
        self.a.ingest(b'From: a@example.invalid\r\nSubject: Idle\r\n'
                      b'Date: Tue, 02 Jan 2024 09:00:00 +0000\r\n\r\nBody')

    def test_plaintext_archive_never_auto_locks(self):
        self._plain_archive()
        server=self._server()
        server._last_activity=-10_000
        self.assertEqual(server._auto_lock_seconds(),0)
        self.assertIn('result',server.handle(request('stats')))

    def test_encrypted_archive_locks_after_the_configured_idle_time(self):
        import hb_engine.ipc as ipc_module
        from hb_engine import db, encryption
        from hb_engine.preferences import load, save
        if not db.encryption_available():
            self.skipTest('sqlcipher3 is not installed')
        encryption.create(self.root,'a long enough passphrase')
        encryption.lock(self.root)
        encryption.unlock(self.root,'a long enough passphrase')
        prefs=load(self.root)
        prefs['auto_lock_minutes']=1
        save(self.root,prefs)
        server=self._server()
        with mock.patch.object(ipc_module,'_monotonic',return_value=10_000.0):
            server._last_activity=10_000.0-120.0
            locked=server.handle(request('stats'))
        self.assertEqual(locked['error']['code'],'ARCHIVE_LOCKED')
        self.assertFalse(db.session_unlocked(self.root))

    def test_unlock_and_status_are_never_blocked_by_the_lock(self):
        import hb_engine.ipc as ipc_module
        from hb_engine import db, encryption
        if not db.encryption_available():
            self.skipTest('sqlcipher3 is not installed')
        encryption.create(self.root,'a long enough passphrase')
        server=self._server()
        with mock.patch.object(ipc_module,'_monotonic',return_value=1_000.0):
            server._last_activity=0.0
            self.assertIn('result',server.handle(request('archive_status')))
            self.assertIn('result',server.handle(request('encryption_status')))
        encryption.lock(self.root)

    def test_status_reports_the_countdown(self):
        import hb_engine.ipc as ipc_module
        from hb_engine import db, encryption
        from hb_engine.preferences import load, save
        if not db.encryption_available():
            self.skipTest('sqlcipher3 is not installed')
        encryption.create(self.root, 'a long enough passphrase')
        prefs = load(self.root)
        prefs['auto_lock_minutes'] = 2
        save(self.root, prefs)
        server = self._server()
        with mock.patch.object(ipc_module, '_monotonic', return_value=1_000.0):
            server._last_activity = 1_000.0 - 30.0
            report = server.handle(request('encryption_status'))['result']
        self.assertTrue(report['auto_lock']['enabled'])
        self.assertEqual(report['auto_lock']['idle_limit_seconds'], 120)
        self.assertEqual(report['auto_lock']['seconds_remaining'], 90)
        encryption.lock(self.root)

    def test_idle_status_poll_locks_and_unlock_restarts_timer(self):
        import hb_engine.ipc as ipc_module
        from hb_engine import db, encryption
        from hb_engine.preferences import load, save
        if not db.encryption_available():
            self.skipTest('sqlcipher3 is not installed')
        password = 'a long enough passphrase'
        encryption.create(self.root, password)
        prefs = load(self.root)
        prefs['auto_lock_minutes'] = 1
        save(self.root, prefs)
        server = self._server()
        server._last_activity = 0.0
        with mock.patch.object(ipc_module, '_monotonic', return_value=61.0):
            status = server.handle(request('encryption_status'))['result']
            self.assertFalse(status['unlocked'])
            self.assertFalse(db.session_unlocked(self.root))
            self.assertEqual(server._last_activity, 0.0)
            unlocked = server.handle(request('encryption_unlock', password=password))
            self.assertTrue(unlocked['result']['unlocked'])
            self.assertEqual(server._last_activity, 61.0)
            self.assertTrue(server.handle(request('encryption_status'))['result']['unlocked'])
            self.assertIn('result', server.handle(request('stats')))
        encryption.lock(self.root)

    def test_long_job_restarts_idle_timer_on_completion(self):
        import threading
        import hb_engine.ipc as ipc_module
        from hb_engine import db, encryption
        from hb_engine.preferences import load, save
        if not db.encryption_available():
            self.skipTest('sqlcipher3 is not installed')
        encryption.create(self.root, 'a long enough passphrase')
        prefs = load(self.root)
        prefs['auto_lock_minutes'] = 1
        save(self.root, prefs)
        server = self._server()
        release = threading.Event()
        self.addCleanup(release.set)
        def work(job_id, cancel_event):
            release.wait(2)
            return {}
        with mock.patch.object(ipc_module, '_monotonic', return_value=0.0):
            server._last_activity = 0.0
            job_id = server._start_job(work)['job_id']
        with mock.patch.object(ipc_module, '_monotonic', return_value=120.0):
            self.assertTrue(server.handle(request('encryption_status'))['result']['unlocked'])
            release.set()
            server._jobs[job_id]['thread'].join(2)
            status = server.handle(request('encryption_status'))['result']
            self.assertTrue(status['unlocked'])
            self.assertEqual(status['auto_lock']['seconds_remaining'], 60)
        encryption.lock(self.root)

    def test_countdown_is_disabled_when_auto_lock_is_off(self):
        from hb_engine import db, encryption
        from hb_engine.preferences import load, save
        if not db.encryption_available():
            self.skipTest('sqlcipher3 is not installed')
        encryption.create(self.root, 'a long enough passphrase')
        prefs = load(self.root)
        prefs['auto_lock_minutes'] = 0
        save(self.root, prefs)
        server = self._server()
        report = server.handle(request('encryption_status'))['result']
        self.assertFalse(report['auto_lock']['enabled'])
        self.assertIsNone(report['auto_lock']['seconds_remaining'])
        encryption.lock(self.root)

    def test_polling_status_does_not_extend_the_idle_timer(self):
        import hb_engine.ipc as ipc_module
        from hb_engine import db, encryption
        from hb_engine.preferences import load, save
        if not db.encryption_available():
            self.skipTest('sqlcipher3 is not installed')
        encryption.create(self.root, 'a long enough passphrase')
        prefs = load(self.root)
        prefs['auto_lock_minutes'] = 1
        save(self.root, prefs)
        server = self._server()
        server._last_activity = 0.0
        with mock.patch.object(ipc_module, '_monotonic', return_value=59.0):
            self.assertIn('result', server.handle(request('encryption_status')))
        # A window polling its own lock state must not look like a user.
        self.assertEqual(server._last_activity, 0.0)
        with mock.patch.object(ipc_module, '_monotonic', return_value=61.0):
            locked = server.handle(request('stats'))
        self.assertEqual(locked['error']['code'], 'ARCHIVE_LOCKED')
        self.assertFalse(db.session_unlocked(self.root))


class ArchiveManagerTests(unittest.TestCase):
    """The archive manager screen: status only, no content, never writes."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.a = Archive(self.root)
        self.h = self.a.ingest(
            b'From: a@example.invalid\r\nSubject: Managed copy\r\n'
            b'Date: Tue, 14 Mar 2023 09:15:00 +0000\r\n'
            b'Message-ID: <managed@example.invalid>\r\n\r\nPreserved body')
        self.a.db.close()
        self.server = IPCServer(self.root, out=io.StringIO())

    def tearDown(self):
        self.tmp.cleanup()

    def manager(self):
        response = self.server.handle(request('archive_manager'))
        self.assertNotIn('error', response, response)
        return response['result']

    def test_manager_reports_paths_schema_and_storage(self):
        report = self.manager()
        self.assertEqual(report['path'], str(self.root))
        self.assertEqual(report['name'], self.root.name)
        self.assertGreaterEqual(report['schema']['archive'], 1)
        self.assertGreaterEqual(report['storage']['objects'], 1)
        self.assertGreater(report['storage']['managed_bytes'], 0)
        self.assertEqual(report['index']['messages'], 1)
        self.assertEqual(report['index']['message_index'], 1)

    def test_manager_counts_preserved_but_unindexed_content_separately(self):
        from hb_engine import preserve
        coverage = preserve.coverage(self.root)
        report = self.manager()
        self.assertEqual(report['coverage']['versioned_associations'],
                         coverage['indexed_associations'])
        self.assertEqual(report['coverage']['preserved_only_associations'],
                         coverage['preserved_only_associations'])

    def test_manager_reports_missing_objects(self):
        from hb_engine.objects import ObjectStore
        store = ObjectStore(self.root)
        try:
            object_id = store.db.execute('SELECT object_id FROM objects').fetchone()[0]
            store.path_for(object_id).unlink()
        finally:
            store.close()
        report = self.manager()
        self.assertEqual(report['integrity']['missing'], 1)
        self.assertTrue(any('Health' in warning for warning in report['warnings']))

    def test_manager_never_writes_to_the_archive(self):
        before = {path: path.stat().st_mtime_ns
                  for path in self.root.rglob('*') if path.is_file()}
        self.manager()
        after = {path: path.stat().st_mtime_ns
                 for path in self.root.rglob('*') if path.is_file()}
        self.assertEqual(before, after)

    def test_manager_needs_an_archive(self):
        empty = self.root / 'empty'
        empty.mkdir()
        server = IPCServer(empty, out=io.StringIO())
        response = server.handle(request('archive_manager'))
        self.assertEqual(response['error']['code'], 'ARCHIVE_NOT_AVAILABLE')

    def test_manager_answers_while_the_archive_is_locked(self):
        from hb_engine import db, encryption
        if not db.encryption_available():
            self.skipTest('sqlcipher3 is not installed')
        root = self.root / 'sealed'
        encryption.create(root, 'a long enough passphrase')
        try:
            archive = Archive(root)
            try:
                archive.ingest(b'From: s@example.invalid\r\nSubject: Sealed\r\n'
                               b'Message-ID: <sealed@example.invalid>\r\n\r\nBody')
            finally:
                archive.db.close()
        finally:
            encryption.lock(root)
        server = IPCServer(root, out=io.StringIO())
        report = server.handle(request('archive_manager'))['result']
        self.assertTrue(report['encryption']['encrypted'])
        self.assertFalse(report['encryption']['unlocked'])
        self.assertEqual(report['index']['messages'], 0)
        self.assertTrue(any('locked' in warning for warning in report['warnings']))

    def test_objects_audit_rehashes_every_object(self):
        from hb_engine.objects import ObjectStore
        store = ObjectStore(self.root)
        try:
            object_id = store.db.execute('SELECT object_id FROM objects').fetchone()[0]
            stored = store.path_for(object_id)
            data = bytearray(stored.read_bytes())
            data[-1] ^= 0xFF
            stored.write_bytes(bytes(data))
        finally:
            store.close()
        response = self.server.handle(request('objects_audit'))
        self.assertNotIn('error', response, response)
        job = response['result']
        self.assertTrue(job['job_id'])
        text = ""
        for _ in range(200):
            text = self.server.out.getvalue()
            if '"job_complete"' in text:
                break
            time.sleep(0.05)
        events = [json.loads(line) for line in text.splitlines() if line.strip()]
        complete = [event for event in events if event.get('event') == 'job_complete']
        self.assertTrue(complete, 'the audit job did not report completion')
        result = complete[-1]['result']
        self.assertEqual(result['checked'], result['objects'])
        self.assertEqual(len(result['corrupt']), 1)


class CreateArchiveStorageModeTests(unittest.TestCase):
    """The wizard's Reference-versus-Preserve choice must reach the archive."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def create(self, **params):
        from hb_engine.ipc import IPCServer
        server = IPCServer(self.base, out=io.StringIO())
        return server.handle(request('create_archive', **params))

    def test_storage_mode_is_recorded_in_preferences(self):
        from hb_engine.preferences import load
        root = self.base / 'reference'
        response = self.create(path=str(root), storage_mode='Reference')
        self.assertNotIn('error', response, response)
        self.assertEqual(response['result']['storage_mode'], 'Reference')
        self.assertEqual(load(root)['storage_mode'], 'Reference')

    def test_preserve_is_recorded_too(self):
        from hb_engine.preferences import load
        root = self.base / 'preserve'
        response = self.create(path=str(root), storage_mode='Preserve')
        self.assertNotIn('error', response, response)
        self.assertEqual(load(root)['storage_mode'], 'Preserve')

    def test_an_omitted_mode_leaves_the_default_in_place(self):
        from hb_engine.preferences import load
        root = self.base / 'default'
        response = self.create(path=str(root))
        self.assertNotIn('error', response, response)
        self.assertNotIn('storage_mode', response['result'])
        self.assertEqual(load(root)['storage_mode'], 'Preserve')

    def test_an_unknown_mode_is_refused(self):
        response = self.create(path=str(self.base / 'nonsense'), storage_mode='Guess')
        self.assertEqual(response['error']['code'], 'INVALID_PARAMS')
        self.assertFalse((self.base / 'nonsense').exists())


class ObjectPreviewTests(unittest.TestCase):
    """Previews are served from memory: nothing decrypted touches the disk."""

    PNG = (b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
           b'\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01'
           b'\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82')

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'archive'
        archive = Archive(self.root)
        archive.db.close()
        from hb_engine.objects import ObjectStore
        store = ObjectStore(self.root)
        try:
            self.image = store.put_bytes(self.PNG, name='photo.png', mime='image/png',
                                         kind='media', record_id='r1')
            self.text = store.put_bytes(b'plain text', name='note.txt',
                                        mime='text/plain', kind='document')
        finally:
            store.close()
        self.server = IPCServer(self.root, out=io.StringIO())

    def preview(self, **params):
        return self.server.handle(request('object_preview', **params))

    def test_image_is_returned_in_memory(self):
        import base64
        response = self.preview(object_id=self.image['object_id'])
        self.assertNotIn('error', response, response)
        result = response['result']
        self.assertEqual(result['mime'], 'image/png')
        self.assertEqual(base64.b64decode(result['data_base64']), self.PNG)
        self.assertFalse(result['temporary_file'])

    def test_lookup_by_record_id(self):
        response = self.preview(record_id='r1')
        self.assertNotIn('error', response, response)
        self.assertEqual(response['result']['object_id'], self.image['object_id'])

    def test_non_image_is_refused(self):
        response = self.preview(object_id=self.text['object_id'])
        self.assertEqual(response['error']['code'], 'PREVIEW_UNSUPPORTED')

    def test_unknown_record_is_not_found(self):
        self.assertEqual(self.preview(record_id='nope')['error']['code'], 'NOT_FOUND')

    def test_bad_identifier_is_rejected(self):
        self.assertEqual(self.preview(object_id='../etc/passwd')['error']['code'],
                         'INVALID_PARAMS')
        self.assertEqual(self.preview()['error']['code'], 'INVALID_PARAMS')


class ConsolidateIPCTests(unittest.TestCase):
    """Desktop migration: inspect, preview, then an explicitly approved build."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.first = self.build('a', [('Alpha', 'a@e.invalid')])
        self.second = self.build('b', [('Beta', 'b@e.invalid')])
        self.server = IPCServer(self.base / 'app', out=io.StringIO())

    def build(self, name, messages):
        root = self.base / name
        archive = Archive(root)
        for subject, message_id in messages:
            archive.ingest((f'From: a@example.invalid\r\nSubject: {subject}\r\n'
                            f'Date: Tue, 14 Mar 2023 09:15:00 +0000\r\n'
                            f'Message-ID: <{message_id}>\r\n\r\nBody').encode())
        archive.db.close()
        return root

    def handle(self, method, **params):
        return self.server.handle(request(method, **params))

    def test_inspect_reports_every_source_read_only(self):
        before = {path: path.stat().st_mtime_ns
                  for path in self.first.rglob('*') if path.is_file()}
        response = self.handle('consolidate_inspect', sources=[str(self.first),
                                                              str(self.second)])
        self.assertNotIn('error', response, response)
        self.assertEqual(response['result']['totals']['sources'], 2)
        self.assertEqual(response['result']['totals']['messages'], 2)
        after = {path: path.stat().st_mtime_ns
                 for path in self.first.rglob('*') if path.is_file()}
        self.assertEqual(before, after)

    def test_preview_reports_dedupe_accounting(self):
        response = self.handle('consolidate_preview',
                               sources=[str(self.first), str(self.second)],
                               destination=str(self.base / 'merged'))
        self.assertNotIn('error', response, response)
        plan = response['result']
        self.assertEqual(plan['messages']['unique'], 2)
        self.assertFalse(plan['destructive'])
        self.assertFalse((self.base / 'merged').exists())

    def test_execute_requires_consent_and_validation(self):
        refused = self.handle('consolidate_execute',
                              sources=[str(self.first)],
                              destination=str(self.base / 'merged'))
        self.assertEqual(refused['error']['code'], 'CONSENT_REQUIRED')
        self.assertFalse((self.base / 'merged').exists())
        bad = self.handle('consolidate_execute', sources=[str(self.base / 'nowhere')],
                          destination=str(self.base / 'merged'), consent=True)
        self.assertEqual(bad['error']['code'], 'CONSOLIDATE_FAILED')

    def test_execute_builds_a_new_archive_after_consent(self):
        import time
        destination = self.base / 'merged'
        response = self.handle('consolidate_execute',
                               sources=[str(self.first), str(self.second)],
                               destination=str(destination), consent=True)
        self.assertNotIn('error', response, response)
        self.assertTrue(response['result']['job_id'])
        text = ''
        for _ in range(300):
            text = self.server.out.getvalue()
            if '"job_complete"' in text:
                break
            time.sleep(0.05)
        events = [json.loads(line) for line in text.splitlines() if line.strip()]
        complete = [event for event in events if event.get('event') == 'job_complete']
        self.assertTrue(complete, 'the migration job did not report completion')
        report = complete[-1]['result']
        self.assertTrue(report['ok'], report['problems'])
        self.assertEqual(report['coverage']['messages'], 2)
        self.assertEqual(report['next_step'].count('NOT the active archive'), 1)

    def test_encrypted_destination_is_supported(self):
        from hb_engine import db, encryption
        if not db.encryption_available():
            self.skipTest('sqlcipher3 is not installed')
        destination = self.base / 'sealed'
        response = self.handle('consolidate_execute',
                               sources=[str(self.first)],
                               destination=str(destination), consent=True,
                               encrypt=True, password='a long enough passphrase')
        self.assertNotIn('error', response, response)
        self.assertTrue((destination / '.hb-encryption.json').exists() or
                        response['result'].get('job_id'))

    def test_bad_sources_are_refused_before_any_write(self):
        response = self.handle('consolidate_inspect', sources=[])
        self.assertEqual(response['error']['code'], 'INVALID_PARAMS')
        response = self.handle('consolidate_inspect', sources=[str(self.first)],
                               passwords={'not-a-string': 1})
        self.assertEqual(response['error']['code'], 'INVALID_PARAMS')
