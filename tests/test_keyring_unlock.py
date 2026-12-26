# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Optional OS credential-store unlock for encrypted archives."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from hb_engine import db, encryption, keyring_unlock, oskeyring


class _OsBackend:
    pass


_OsBackend.__module__ = 'keyring.backends.macOS'


class _PlaintextBackend:
    pass


_PlaintextBackend.__module__ = 'keyrings.alt.file'


class FakeKeyring:
    """Minimal in-memory stand-in for the `keyring` module."""

    def __init__(self, backend=None):
        self.store = {}
        self._backend = backend or _OsBackend()
        self.refused = False

    def get_keyring(self):
        return self._backend

    def set_password(self, service, account, secret):
        self.store[(service, account)] = secret

    def get_password(self, service, account):
        return self.store.get((service, account))

    def delete_password(self, service, account):
        if (service, account) not in self.store:
            raise KeyError('no such secret')
        del self.store[(service, account)]


class KeyringTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.fake = FakeKeyring()
        patcher = mock.patch.dict('sys.modules', {'keyring': self.fake})
        patcher.start()
        self.addCleanup(patcher.stop)

    def encrypted_archive(self, name='sealed', password='a long enough passphrase'):
        if not db.encryption_available():
            self.skipTest('sqlcipher3 is not installed')
        root = self.base / name
        encryption.create(root, password)
        return root


class StatusTests(KeyringTestCase):
    def test_status_reports_availability_without_storing_anything(self):
        report = keyring_unlock.status(self.base / 'nothing')
        self.assertTrue(report['available'])
        self.assertFalse(report['stored'])
        self.assertFalse(report['encrypted'])
        self.assertEqual(self.fake.store, {})

    def test_status_reports_a_locked_archive_without_unlocking_it(self):
        root = self.encrypted_archive()
        encryption.lock(root)
        report = keyring_unlock.status(root)
        self.assertTrue(report['encrypted'])
        self.assertFalse(encryption.status(root)['unlocked'])

    def test_account_name_is_opaque_and_stable(self):
        first = keyring_unlock.account('/tmp/one/archive')
        self.assertEqual(first, keyring_unlock.account('/tmp/one/archive'))
        self.assertNotIn('archive/', first)
        self.assertTrue(first.startswith('archive:'))
        self.assertNotEqual(first, keyring_unlock.account('/tmp/two/archive'))

    def test_availability_is_false_without_the_package(self):
        with mock.patch.dict('sys.modules', {'keyring': None}):
            self.assertFalse(oskeyring.available())
            report = keyring_unlock.status(self.base)
        self.assertFalse(report['available'])
        self.assertFalse(report['stored'])

    def test_a_plaintext_keyring_backend_is_refused(self):
        self.fake._backend = _PlaintextBackend()
        with self.assertRaises(oskeyring.Unavailable) as caught:
            keyring_unlock.remember(self.base, 'a long enough passphrase', consent=True)
        self.assertIn('not an operating-system', str(caught.exception))
        self.assertEqual(self.fake.store, {})


class RememberTests(KeyringTestCase):
    def test_storing_requires_explicit_consent(self):
        with self.assertRaises(keyring_unlock.ConsentRequired):
            keyring_unlock.remember(self.base, 'a long enough passphrase', consent=False)
        with self.assertRaises(keyring_unlock.ConsentRequired):
            keyring_unlock.remember(self.base, 'a long enough passphrase', consent='yes')
        self.assertEqual(self.fake.store, {})

    def test_remember_stores_the_password_under_an_opaque_account(self):
        root = self.encrypted_archive()
        report = keyring_unlock.remember(root, 'a long enough passphrase', consent=True)
        self.assertTrue(report['stored'])
        self.assertEqual(list(self.fake.store.values()), ['a long enough passphrase'])
        service, account = next(iter(self.fake.store))
        self.assertEqual(service, keyring_unlock.SERVICE)
        self.assertEqual(account, keyring_unlock.account(root))

    def test_empty_password_is_refused(self):
        with self.assertRaises(ValueError):
            keyring_unlock.remember(self.base, '', consent=True)

    def test_forget_removes_the_secret(self):
        root = self.encrypted_archive()
        keyring_unlock.remember(root, 'a long enough passphrase', consent=True)
        report = keyring_unlock.forget(root)
        self.assertFalse(report['stored'])
        self.assertEqual(self.fake.store, {})

    def test_the_password_is_never_written_into_the_archive(self):
        root = self.encrypted_archive()
        keyring_unlock.remember(root, 'a long enough passphrase', consent=True)
        for path in root.rglob('*'):
            if path.is_file():
                self.assertNotIn(b'a long enough passphrase', path.read_bytes(), path)


class UnlockTests(KeyringTestCase):
    def test_unlock_uses_the_remembered_password(self):
        root = self.encrypted_archive()
        keyring_unlock.remember(root, 'a long enough passphrase', consent=True)
        encryption.lock(root)
        self.assertTrue(encryption.status(root)['encrypted'])
        report = keyring_unlock.unlock(root)
        self.assertTrue(report['unlocked'])

    def test_unlock_without_a_remembered_password_fails_closed(self):
        root = self.encrypted_archive()
        with self.assertRaises(encryption.EncryptionError) as caught:
            keyring_unlock.unlock(root)
        self.assertIn('no archive password is remembered', str(caught.exception))

    def test_a_stale_remembered_password_is_reported_clearly(self):
        root = self.encrypted_archive()
        keyring_unlock.remember(root, 'a long enough passphrase', consent=True)
        encryption.change_password(root, 'a long enough passphrase', 'another long passphrase')
        encryption.lock(root)
        with self.assertRaises(encryption.EncryptionError) as caught:
            keyring_unlock.unlock(root)
        self.assertIn('no longer opens this archive', str(caught.exception))

    def test_rotation_updates_a_stored_password(self):
        root = self.encrypted_archive()
        keyring_unlock.remember(root, 'a long enough passphrase', consent=True)
        encryption.change_password(root, 'a long enough passphrase', 'another long passphrase')
        report = keyring_unlock.rotate(root, 'another long passphrase')
        self.assertTrue(report['stored'])
        self.assertEqual(list(self.fake.store.values()), ['another long passphrase'])
        encryption.lock(root)
        self.assertTrue(keyring_unlock.unlock(root)['unlocked'])

    def test_rotation_stores_nothing_when_nothing_was_stored(self):
        root = self.encrypted_archive()
        report = keyring_unlock.rotate(root, 'a long enough passphrase')
        self.assertFalse(report['stored'])
        self.assertEqual(self.fake.store, {})


class IPCTests(KeyringTestCase):
    def request(self, method, **params):
        from hb_engine.ipc import PROTOCOL_VERSION
        return {'protocol_version': PROTOCOL_VERSION, 'request_id': '1',
                'method': method, 'params': params}

    def test_status_answers_while_locked(self):
        from hb_engine.ipc import IPCServer
        root = self.encrypted_archive()
        encryption.lock(root)
        server = IPCServer(root, out=io.StringIO())
        report = server.handle(self.request('encryption_keychain_status'))
        self.assertNotIn('error', report, report)
        self.assertTrue(report['result']['available'])
        self.assertFalse(report['result']['stored'])

    def test_remember_requires_consent_over_ipc(self):
        from hb_engine.ipc import IPCServer
        root = self.encrypted_archive()
        encryption.unlock(root, 'a long enough passphrase')
        server = IPCServer(root, out=io.StringIO())
        refused = server.handle(self.request('encryption_keychain_remember',
                                             password='a long enough passphrase'))
        self.assertEqual(refused['error']['code'], 'CONSENT_REQUIRED')
        allowed = server.handle(self.request('encryption_keychain_remember',
                                             password='a long enough passphrase',
                                             consent=True))
        self.assertNotIn('error', allowed, allowed)
        self.assertTrue(allowed['result']['stored'])

    def test_unlock_with_the_remembered_password(self):
        from hb_engine.ipc import IPCServer
        root = self.encrypted_archive()
        keyring_unlock.remember(root, 'a long enough passphrase', consent=True)
        encryption.lock(root)
        server = IPCServer(root, out=io.StringIO())
        report = server.handle(self.request('encryption_unlock', use_keychain=True))
        self.assertNotIn('error', report, report)
        self.assertTrue(report['result']['unlocked'])

    def test_unlock_without_a_remembered_password_is_an_error(self):
        from hb_engine.ipc import IPCServer
        root = self.encrypted_archive()
        encryption.lock(root)
        server = IPCServer(root, out=io.StringIO())
        report = server.handle(self.request('encryption_unlock', use_keychain=True))
        self.assertEqual(report['error']['code'], 'UNLOCK_FAILED')

    def test_forget_over_ipc(self):
        from hb_engine.ipc import IPCServer
        root = self.encrypted_archive()
        keyring_unlock.remember(root, 'a long enough passphrase', consent=True)
        encryption.unlock(root, 'a long enough passphrase')
        server = IPCServer(root, out=io.StringIO())
        report = server.handle(self.request('encryption_keychain_forget'))
        self.assertNotIn('error', report, report)
        self.assertFalse(report['result']['stored'])
        self.assertEqual(self.fake.store, {})

    def test_missing_credential_store_is_reported(self):
        from hb_engine.ipc import IPCServer
        root = self.encrypted_archive()
        encryption.unlock(root, 'a long enough passphrase')
        server = IPCServer(root, out=io.StringIO())
        with mock.patch.dict('sys.modules', {'keyring': None}):
            report = server.handle(self.request('encryption_keychain_remember',
                                                password='a long enough passphrase',
                                                consent=True))
        self.assertEqual(report['error']['code'], 'KEYRING_UNAVAILABLE')


class CliTests(KeyringTestCase):
    def run_cli(self, *argv):
        from hb_engine import dispatch
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = dispatch.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_keychain_status_and_forget(self):
        root = self.encrypted_archive()
        code, out, _ = self.run_cli('--archive', str(root), 'keychain', 'status')
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)['available'])
        keyring_unlock.remember(root, 'a long enough passphrase', consent=True)
        code, out, _ = self.run_cli('--archive', str(root), 'keychain', 'forget')
        self.assertEqual(code, 0)
        self.assertFalse(json.loads(out)['stored'])

    def test_keychain_remember_needs_an_explicit_flag(self):
        root = self.encrypted_archive()
        code, _, err = self.run_cli('--archive', str(root), 'keychain', 'remember')
        self.assertEqual(code, 1)
        self.assertIn('--yes', err)
        self.assertEqual(self.fake.store, {})

    def test_keychain_remember_verifies_the_password_before_storing_it(self):
        root = self.encrypted_archive()
        with mock.patch('getpass.getpass', side_effect=['wrong passphrase',
                                                        'wrong passphrase']):
            code, _, err = self.run_cli('--archive', str(root), 'keychain',
                                        'remember', '--yes')
        self.assertEqual(code, 1)
        self.assertIn('incorrect password', err)
        self.assertEqual(self.fake.store, {})
