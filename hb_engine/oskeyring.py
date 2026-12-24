# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Operating-system credential store access with no plaintext fallback.

Two features use the OS keychain: OAuth refresh tokens for scheduled IMAP sync
and, when the user explicitly opts in, the archive password. Both must refuse
anything that is not an operating-system backend, because a file-based keyring
would put the secret on disk in the clear while claiming to be a credential
store.

Secrets are never cached, logged or written anywhere else by this module.
"""
from __future__ import annotations

OS_BACKEND_MODULES = ('keyring.backends.macOS', 'keyring.backends.Windows',
                      'keyring.backends.SecretService', 'keyring.backends.kwallet')

MISSING_PACKAGE = (
    'the "keyring" package is not installed. Install it (Linux also needs a '
    'Secret Service provider such as gnome-keyring) or keep entering the secret '
    'yourself.')

PLAINTEXT_BACKEND = (
    'the configured keyring backend is not an operating-system credential store '
    '({module}.{name}). Secrets are never written to plain files: uninstall the '
    'keyrings.alt plaintext backend or configure a system backend.')


class Unavailable(RuntimeError):
    """No operating-system credential store is usable on this machine."""


def client():
    """Return the `keyring` module only when its backend is an OS store."""
    try:
        import keyring
    except Exception:
        raise Unavailable(MISSING_PACKAGE) from None
    try:
        backend = keyring.get_keyring()
    except Exception as exc:
        raise Unavailable(
            f'the credential store backend could not be selected: {exc}') from None
    module = type(backend).__module__
    if not module.startswith(OS_BACKEND_MODULES):
        raise Unavailable(PLAINTEXT_BACKEND.format(
            module=module, name=type(backend).__name__))
    return keyring


def available():
    try:
        client()
    except Unavailable:
        return False
    return True


def store(service, account, secret):
    keyring = client()
    try:
        keyring.set_password(service, account, secret)
    except Exception as exc:
        raise Unavailable(f'the credential store refused the secret: {exc}') from None


def _secret_service_load(backend, service, account):
    # SecretService.get_password may create a default collection or prompt to
    # unlock it. A read must never create credentials or block on GUI consent.
    from contextlib import closing
    import secretstorage
    with closing(secretstorage.dbus_init()) as connection:
        try:
            path = getattr(backend, 'preferred_collection',
                           '/org/freedesktop/secrets/aliases/default')
            collection = secretstorage.Collection(connection, path)
        except secretstorage.exceptions.ItemNotFoundException:
            return None
        if collection.is_locked():
            raise Unavailable('Unlock the system credential store before reading it.')
        for item in collection.search_items(backend._query(service, account)):
            if item.is_locked():
                raise Unavailable('Unlock the system credential store before reading it.')
            return item.get_secret().decode('utf-8')
        return None


def load(service, account):
    keyring = client()
    try:
        backend = keyring.get_keyring()
        if type(backend).__module__ == 'keyring.backends.SecretService':
            return _secret_service_load(backend, service, account)
        return keyring.get_password(service, account)
    except Unavailable:
        raise
    except Exception:
        raise Unavailable('the credential store could not be read') from None


def delete(service, account):
    keyring = client()
    try:
        keyring.delete_password(service, account)
    except Exception as exc:
        raise Unavailable(
            f'the credential store could not delete the secret: {exc}') from None
