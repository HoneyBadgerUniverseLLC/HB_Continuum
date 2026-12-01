# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Optional OS credential-store unlock for an encrypted archive.

Remembering an archive password is a convenience that trades one risk for
another: the archive then opens without a human typing anything, and the
protection becomes exactly as strong as the logged-in user account. It is
therefore opt-in, never a default, and the caller must pass ``consent=True``
after showing the user what is being stored and where.

What this module does *not* do:

* it never derives a key from a stored secret - the password is looked up and
  handed to the normal unlock path, so key derivation stays in one place;
* it never writes a password to preferences, logs or the archive itself;
* it never falls back to a file-based keyring (see :mod:`hb_engine.oskeyring`).

The keychain account is a hash of the resolved archive path, so the operating
system's credential list does not record where the user keeps their history.
Moving or renaming the archive therefore loses the stored credential; that is
deliberate.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

from . import oskeyring

SERVICE = 'HB Continuum Archive'
MAX_PASSWORD = 1024


class ConsentRequired(ValueError):
    """The caller tried to store an archive password without consent."""


def available():
    return oskeyring.available()


def account(root):
    """An opaque, stable keychain account name for one archive."""
    resolved = str(Path(root).expanduser().resolve())
    return 'archive:' + hashlib.sha256(resolved.encode('utf-8')).hexdigest()[:32]


def stored_password(root):
    """The remembered password, or None when nothing is stored."""
    return oskeyring.load(SERVICE, account(root))


def status(root):
    """Report availability and whether this archive has a stored password."""
    try:
        available_now = oskeyring.available()
    except oskeyring.Unavailable:
        available_now = False
    report = {'available': available_now, 'stored': False, 'accounted': False,
              'service': SERVICE,
              'encrypted': (Path(root).expanduser()
                            / '.hb-encryption.json').is_file()}
    if not available_now:
        return report
    try:
        report['stored'] = stored_password(root) is not None
    except oskeyring.Unavailable:
        report['available'] = False
    report['accounted'] = True
    return report


def remember(root, password, *, consent):
    """Store the archive password in the OS credential store.

    ``consent`` must be literally true: the user has been told that the archive
    will open without a typed password for as long as they stay logged in.
    """
    if consent is not True:
        raise ConsentRequired(
            'storing an archive password requires explicit consent')
    if not isinstance(password, str) or not password:
        raise ValueError('a non-empty archive password is required')
    if len(password) > MAX_PASSWORD:
        raise ValueError('archive password is too long')
    oskeyring.store(SERVICE, account(root), password)
    return status(root)


def forget(root):
    """Remove the stored password so unlocking requires typing it again."""
    try:
        oskeyring.delete(SERVICE, account(root))
    except oskeyring.Unavailable as exc:
        raise oskeyring.Unavailable(str(exc)) from None
    return status(root)


def rotate(root, new_password):
    """Update the stored password after a successful change, if one exists."""
    try:
        if stored_password(root) is None:
            return status(root)
    except oskeyring.Unavailable:
        return status(root)
    return remember(root, new_password, consent=True)


def unlock(root):
    """Unlock using the remembered password and report what happened."""
    from .db import EncryptionUnavailable
    from .encryption import EncryptionError, unlock as unlock_archive
    try:
        password = stored_password(root)
    except oskeyring.Unavailable as exc:
        raise oskeyring.Unavailable(str(exc)) from None
    if password is None:
        raise EncryptionError(
            'no archive password is remembered in the OS credential store')
    try:
        return unlock_archive(root, password)
    except EncryptionUnavailable:
        raise
    except EncryptionError:
        # A stale credential is a normal outcome of a password change made
        # elsewhere. Say so instead of pretending the archive is corrupt.
        raise EncryptionError(
            'the remembered password no longer opens this archive; forget the '
            'stored credential and unlock with the current password') from None
