# SPDX-License-Identifier: GPL-3.0-only
import json
import io
from contextlib import redirect_stdout, redirect_stderr
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock
from hb_engine import mail_auth, oauth_local, schedule
from hb_engine.dispatch import Archive, MailAuthenticationError


class ScheduledOAuthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.p = schedule.profile('gmail','imap.gmail.com','synthetic@example.invalid',['INBOX'],minutes=30,enabled=False)
        self.bundle = {'client_id':'synthetic.apps.googleusercontent.com','client_secret':'synthetic-client-secret','refresh_token':'synthetic-refresh'}
        schedule.write_json(self.root/'schedule.json', {'gmail':self.p})
    def tearDown(self):
        self.tmp.cleanup()
    def test_authorize_paused_profile_stores_secret_outside_profile(self):
        with mock.patch.object(mail_auth,'authorize',return_value=self.bundle), mock.patch.object(mail_auth,'store') as store:
            result = schedule.oauth_authorize(self.root,'gmail','fake.json')
        store.assert_called_once_with(self.root,self.p,self.bundle)
        self.assertTrue(result['authorized'])
        p = schedule.config(self.root)['gmail']
        self.assertEqual(p['auth_method'],'google_oauth')
        self.assertFalse(p['enabled'])
        self.assertNotIn('synthetic-refresh',(self.root/'schedule.json').read_text())
        self.assertNotIn('synthetic-client-secret',(self.root/'schedule.json').read_text())
    def test_cli_authorization_output_is_allowlisted(self):
        # Even an unexpected credential-bearing return value must never be
        # serialized by the CLI. No actual OAuth endpoint or OS store is used.
        output, errors = io.StringIO(), io.StringIO()
        response = dict(self.bundle, name='gmail', authorized=True, enabled=False)
        with mock.patch.object(schedule, 'oauth_authorize', return_value=response) as authorize, redirect_stdout(output), redirect_stderr(errors):
            result = schedule.main(['--archive', str(self.root), 'oauth-login', 'gmail', '--client-file', 'fake.json'])
        authorize.assert_called_once_with(self.root.resolve(), 'gmail', 'fake.json')
        self.assertIsNone(result)
        self.assertEqual(json.loads(output.getvalue()), {'name': 'gmail', 'authorized': True, 'enabled': False})
        self.assertEqual(errors.getvalue(), '')
        self.assertNotIn('synthetic-refresh', output.getvalue())
        self.assertNotIn('synthetic-client-secret', output.getvalue())

    def test_cli_authorization_failure_never_prints_secret(self):
        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.object(schedule, 'oauth_authorize', side_effect=oauth_local.OAuthError('synthetic-private-token')), redirect_stdout(output), redirect_stderr(errors):
            result = schedule.main(['--archive', str(self.root), 'oauth-login', 'gmail', '--client-file', 'fake.json'])
        self.assertEqual(result, 1)
        self.assertEqual(output.getvalue(), '')
        self.assertIn('OAuth authorization could not complete', errors.getvalue())
        self.assertNotIn('synthetic-private-token', errors.getvalue())

    def test_enabled_profile_cannot_authorize(self):
        schedule.write_json(self.root/'schedule.json',{'gmail':dict(self.p,enabled=True)})
        with mock.patch.object(mail_auth,'authorize') as login:
            with self.assertRaises(oauth_local.OAuthError):
                schedule.oauth_authorize(self.root,'gmail','fake.json')
        login.assert_not_called()
    def test_changed_profile_not_overwritten(self):
        def change(*args):
            schedule.write_json(self.root/'schedule.json',{'gmail':dict(self.p,user='changed@example.invalid')})
            return self.bundle
        with mock.patch.object(mail_auth,'authorize',side_effect=change), mock.patch.object(mail_auth,'store') as store:
            with self.assertRaises(oauth_local.OAuthError):
                schedule.oauth_authorize(self.root,'gmail','fake.json')
        store.assert_not_called()
    def test_oauth_tick_refreshes_and_never_requests_password(self):
        schedule.write_json(self.root/'schedule.json',{'gmail':dict(self.p,enabled=True,auth_method='google_oauth')})
        with mock.patch.object(mail_auth,'access_token',return_value='synthetic-access') as refresh, mock.patch.object(Archive,'sync',return_value=2) as sync:
            r=schedule.tick(self.root,now=datetime.now(timezone.utc),get_password=lambda p:self.fail('password fallback'))
        self.assertEqual(r['gmail']['status'],'ok')
        refresh.assert_called_once()
        sync.assert_called_once_with('imap.gmail.com','synthetic@example.invalid','','INBOX',oauth_token='synthetic-access')
        self.assertNotIn('synthetic-access',(self.root/'schedule-status.json').read_text())
    def test_oauth_failure_never_falls_back(self):
        schedule.write_json(self.root/'schedule.json',{'gmail':dict(self.p,enabled=True,auth_method='google_oauth')})
        with mock.patch.object(mail_auth,'access_token',side_effect=oauth_local.OAuthError('synthetic-private-token')), mock.patch.object(Archive,'sync') as sync:
            r=schedule.tick(self.root,get_password=lambda p:self.fail('password fallback'))
        self.assertEqual(r['gmail']['status'],'error: OAuthError')
        self.assertIn('auth_hint',r['gmail'])
        sync.assert_not_called()
        self.assertNotIn('synthetic-private-token',(self.root/'schedule-status.json').read_text())
    def test_refresh_rotation_keeps_new_token_only_in_os_store(self):
        with mock.patch.object(oauth_local,'load_refresh_token',return_value=json.dumps(self.bundle)), mock.patch.object(oauth_local,'refresh_access_token',return_value={'access_token':'fresh','refresh_token':'rotated'}) as refresh, mock.patch.object(mail_auth,'store') as store:
            self.assertEqual(mail_auth.access_token(self.root,self.p),'fresh')
        refresh.assert_called_once_with(oauth_local.provider_config('google'),self.bundle['client_id'],self.bundle['refresh_token'],client_secret=self.bundle['client_secret'])
        store.assert_called_once_with(self.root,self.p,dict(self.bundle,refresh_token='rotated'))
    def test_profile_identity_and_archive_isolation(self):
        self.assertNotEqual(mail_auth.account_key(self.root,self.p),mail_auth.account_key(self.root/'other',self.p))
        self.assertNotEqual(mail_auth.account_key(self.root,self.p),mail_auth.account_key(self.root,dict(self.p,user='other@example.invalid')))
        self.assertNotIn('synthetic@example.invalid',mail_auth.account_key(self.root,self.p))
    def test_desktop_file_rejects_web_and_wrong_host(self):
        path=self.root/'client.json'
        path.write_text(json.dumps({'web':self.bundle}))
        with self.assertRaises(oauth_local.OAuthError):mail_auth.desktop_client(path)
        path.write_text(json.dumps({'installed':self.bundle}))
        self.assertEqual(mail_auth.desktop_client(path),(self.bundle['client_id'],self.bundle['client_secret']))
        with self.assertRaises(oauth_local.OAuthError):mail_auth.authorize(self.root,dict(self.p,host='imap.example.invalid'),path)
    def test_auth_error_sanitized(self):
        schedule.write_json(self.root/'schedule.json',{'gmail':dict(self.p,enabled=True)})
        with mock.patch.object(Archive,'sync',side_effect=MailAuthenticationError('private server response')):
            r=schedule.tick(self.root,get_password=lambda p:'synthetic')
        self.assertEqual(r['gmail']['status'],'error: MailAuthenticationError')
        self.assertIn('auth_hint',r['gmail'])
        self.assertNotIn('private server response',(self.root/'schedule-status.json').read_text())

    def test_consent_requires_a_successful_pilot(self):
        with mock.patch.object(mail_auth,'authorize',return_value=self.bundle), mock.patch.object(mail_auth,'store'):
            schedule.oauth_authorize(self.root,'gmail','fake.json')
        item=schedule.config(self.root)['gmail']
        with self.assertRaises(ValueError):schedule.require_oauth_pilot(self.root,item)
        with mock.patch.object(mail_auth,'access_token',return_value='fresh'), mock.patch.object(Archive,'sync',return_value=0):
            schedule.tick(self.root,force='gmail')
        schedule.require_oauth_pilot(self.root,item)

    def test_frozen_mac_context_uses_system_ca_and_verifies(self):
        from hb_engine import mail_tls
        with mock.patch.object(mail_tls.sys,'platform','darwin'), mock.patch.object(mail_tls.sys,'frozen',True,create=True), mock.patch.dict(mail_tls.os.environ,{},clear=True), mock.patch.object(mail_tls.Path,'is_file',return_value=True), mock.patch.object(mail_tls.ssl,'create_default_context') as ctx:
            mail_tls.context()
        ctx.assert_called_once_with(cafile='/etc/ssl/cert.pem')

    def test_tls_override_respected(self):
        from hb_engine import mail_tls
        with mock.patch.object(mail_tls.sys,'platform','darwin'), mock.patch.object(mail_tls.sys,'frozen',True,create=True), mock.patch.dict(mail_tls.os.environ,{'SSL_CERT_FILE':'/private/ca.pem'},clear=True), mock.patch.object(mail_tls.ssl,'create_default_context') as ctx:
            mail_tls.context()
        ctx.assert_called_once_with()
