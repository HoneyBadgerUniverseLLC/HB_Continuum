# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Scheduled Google OAuth credentials. Secrets exist only in OS keyring."""
import hashlib
import json
from pathlib import Path

from . import oauth_local as oauth


def account_key(root, profile):
    identity = [str(Path(root).resolve()), profile['name'],
                profile['host'].lower(), profile['user']]
    return 'scheduled:' + hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def desktop_client(file):
    try:
        with Path(file).open('rb') as handle:
            raw = handle.read(65537)
        if len(raw) > 65536:
            raise ValueError()
        item = json.loads(raw)['installed']
        cid, secret = item['client_id'], item['client_secret']
        if not isinstance(cid, str) or not cid.endswith('.apps.googleusercontent.com'):
            raise ValueError()
        if not isinstance(secret, str) or not secret or len(secret) > 4096:
            raise ValueError()
        if len(cid) > 4096 or any(c.isspace() for c in cid):
            raise ValueError()
        return cid, secret
    except (OSError, ValueError, TypeError, KeyError, UnicodeError):
        raise oauth.OAuthError('Select a valid Google Desktop OAuth client JSON file.') from None


def authorize(root, profile, client_file, cancel=None):
    if profile['host'].lower() != 'imap.gmail.com':
        raise oauth.OAuthError('Google sign-in is available only for imap.gmail.com.')
    cid, secret = desktop_client(client_file)
    # Fail before launching the browser if no permitted credential store exists.
    oauth._keyring()
    result = oauth.login('google', cid, client_secret=secret,
                         login_hint=profile['user'], cancel=cancel)
    token = result.get('refresh_token')
    if not isinstance(token, str) or not token:
        raise oauth.OAuthError('Google did not return a refresh token. Reauthorize offline access.')
    return {'client_id': cid, 'client_secret': secret, 'refresh_token': token}


def store(root, profile, bundle):
    oauth.store_refresh_token(account_key(root, profile), json.dumps(bundle))


def access_token(root, profile):
    try:
        bundle = json.loads(oauth.load_refresh_token(account_key(root, profile)))
        cid, secret, refresh = (bundle[k] for k in ('client_id', 'client_secret', 'refresh_token'))
        if not all(isinstance(x, str) and x for x in (cid, secret, refresh)):
            raise ValueError()
    except (TypeError, KeyError, ValueError):
        raise oauth.OAuthError('Stored OAuth credentials are invalid; sign in again.') from None
    tokens = oauth.refresh_access_token(oauth.provider_config('google'), cid, refresh,
                                        client_secret=secret)
    token = tokens.get('access_token')
    if not isinstance(token, str) or not token:
        raise oauth.OAuthError('Google returned no usable access token.')
    replacement = tokens.get('refresh_token')
    if replacement and replacement != refresh:
        if not isinstance(replacement, str):
            raise oauth.OAuthError('Google returned an invalid refresh token.')
        store(root, profile, dict(bundle, refresh_token=replacement))
    return token
