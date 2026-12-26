# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Serverless OAuth2 for IMAP using the RFC 8252 loopback flow.

The user supplies their own desktop OAuth client ID. A short-lived server binds
to 127.0.0.1 on an ephemeral port, the system browser performs the consent, and
the authorization code is exchanged with PKCE (S256). A Google Desktop client
credential may be supplied for token exchange; it is not treated as proof of
app identity because desktop clients cannot keep a secret confidential.

Refresh tokens are stored only in the OS credential store. If no store is
available the flow fails closed rather than writing a token to a file.
"""

import base64
import hashlib
import http.server
import json
import secrets
import threading
import urllib.parse
import urllib.request
import webbrowser

from . import oskeyring

TIMEOUT_SECONDS = 300

PROVIDERS = {
    'google': {
        'authorize': 'https://accounts.google.com/o/oauth2/v2/auth',
        'token': 'https://oauth2.googleapis.com/token',
        'scope': 'https://mail.google.com/',
        'host': 'imap.gmail.com',
    },
    'microsoft': {
        'authorize': 'https://login.microsoftonline.com/common/oauth2/v2.0/authorize',
        'token': 'https://login.microsoftonline.com/common/oauth2/v2.0/token',
        'scope': 'https://outlook.office.com/IMAP.AccessAsUser.All offline_access',
        'host': 'outlook.office365.com',
        # Entra ID ignores the port only for the "localhost" host name.
        'redirect_host': 'localhost',
    },
}


class OAuthError(RuntimeError):
    """The authorization or token exchange failed."""


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')


def pkce_pair() -> tuple[str, str]:
    """Return (verifier, challenge) using S256 as required by RFC 7636."""
    verifier = _b64url(secrets.token_bytes(32))
    challenge = _b64url(hashlib.sha256(verifier.encode('ascii')).digest())
    return verifier, challenge


def provider_config(name: str) -> dict:
    key = (name or '').strip().lower()
    if key == 'gmail':
        key = 'google'
    if key == 'outlook' or key == 'm365' or key == 'office365':
        key = 'microsoft'
    try:
        return dict(PROVIDERS[key], key=key)
    except KeyError:
        raise OAuthError(f'no OAuth endpoints for provider {name!r}; '
                         f'known providers: {", ".join(sorted(PROVIDERS))}') from None


def authorize_url(config: dict, client_id: str, redirect_uri: str, state: str,
                  challenge: str, login_hint=None) -> str:
    fields = {
        'client_id': client_id,
        'response_type': 'code',
        'redirect_uri': redirect_uri,
        'scope': config['scope'],
        'state': state,
        'code_challenge': challenge,
        'code_challenge_method': 'S256',
        'access_type': 'offline',
        'prompt': 'consent',
    }
    if login_hint:
        fields['login_hint'] = login_hint
    query = urllib.parse.urlencode(fields)
    return f"{config['authorize']}?{query}"


def xoauth2_bytes(user: str, access_token: str) -> bytes:
    """Raw SASL payload for AUTHENTICATE XOAUTH2.

    imaplib.authenticate() base64-encodes whatever the callback returns, so this
    must stay unencoded.
    """
    if not user or not access_token:
        raise OAuthError('user and access token are required')
    return f'user={user}\x01auth=Bearer {access_token}\x01\x01'.encode('utf-8')


def xoauth2_string(user: str, access_token: str) -> str:
    """Base64 SASL payload, for callers that feed the wire themselves."""
    return base64.b64encode(xoauth2_bytes(user, access_token)).decode('ascii')


def _post_form(url: str, fields: dict, opener=None) -> dict:
    if opener is None:
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None
        from .mail_tls import context
        opener = urllib.request.build_opener(NoRedirect(),
            urllib.request.HTTPSHandler(context=context())).open
    data = urllib.parse.urlencode(fields).encode('ascii')
    request = urllib.request.Request(url, data=data, method='POST')
    try:
        with opener(request, timeout=30) as response:
            raw = response.read(1048577)
            if len(raw) > 1048576:
                raise OAuthError('OAuth response too large.')
            payload = json.loads(raw.decode('utf-8'))
            if not isinstance(payload, dict):
                raise OAuthError('Invalid OAuth response.')
            return payload
    except Exception as exc:
        # Provider response bodies and exception strings may contain sensitive data.
        code = getattr(exc, 'code', None)
        detail = f' (HTTP {code})' if isinstance(code, int) else ''
        raise OAuthError('OAuth token exchange failed' + detail + '; sign in again or check provider policy.') from None


def exchange_code(config: dict, client_id: str, code: str, verifier: str,
                  redirect_uri: str, opener=None, *, client_secret=None) -> dict:
    fields = {
        'grant_type': 'authorization_code',
        'client_id': client_id,
        'code': code,
        'code_verifier': verifier,
        'redirect_uri': redirect_uri,
    }
    if client_secret:
        fields['client_secret'] = client_secret
    tokens = _post_form(config['token'], fields, opener)
    if 'access_token' not in tokens:
        raise OAuthError('token endpoint returned no access token')
    return tokens


def refresh_access_token(config: dict, client_id: str, refresh_token: str,
                         opener=None, *, client_secret=None) -> dict:
    fields = {
        'grant_type': 'refresh_token',
        'client_id': client_id,
        'refresh_token': refresh_token,
        'scope': config['scope'],
    }
    if client_secret:
        fields['client_secret'] = client_secret
    tokens = _post_form(config['token'], fields, opener)
    if 'access_token' not in tokens:
        raise OAuthError('refresh returned no access token')
    return tokens


class _CallbackServer(http.server.HTTPServer):
    expected_state: str = ''
    event: threading.Event
    code: str = ''
    error: str = ''


class _CallbackHandler(http.server.BaseHTTPRequestHandler):
    server_version = 'HBCallback/1.0'
    timeout = 10

    def setup(self):
        super().setup()
        try:
            self.connection.settimeout(self.timeout)
        except OSError:
            pass

    def log_message(self, *args):  # keep the console quiet
        return

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)
        server = self.server
        if parsed.path != '/callback':
            self.send_response(404)
            self.end_headers()
            return
        if params.get('state', [''])[0] != server.expected_state:
            server.error = 'state mismatch; refusing the callback'
            body = b'Authorization failed: state mismatch. You can close this window.'
            self.send_response(400)
        else:
            server.code = params.get('code', [''])[0]
            if not server.code:
                server.error = 'Authorization denied or cancelled by provider.'
            body = (b'Authorization complete. You can close this window.'
                    if server.code else b'Authorization failed. You can close this window.')
            self.send_response(200)
        self.send_header('Content-Type', 'text/plain; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        server.event.set()


class LoopbackServer:
    """A one-shot loopback listener for the OAuth redirect."""

    def __init__(self, state: str, uri_host: str = '127.0.0.1'):
        self.state = state
        self.uri_host = uri_host
        self.event = threading.Event()
        self.code = ''
        self.error = ''
        self.httpd = _CallbackServer(('127.0.0.1', 0), _CallbackHandler)
        self.httpd.expected_state = state
        self.httpd.event = self.event
        self.httpd.code = ''
        self.httpd.error = ''
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def redirect_uri(self) -> str:
        return f'http://{self.uri_host}:{self.port}/callback'

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc_info):
        self.httpd.shutdown()
        self.httpd.server_close()
        return False

    def wait(self, timeout: float = TIMEOUT_SECONDS, cancel=None) -> str:
        import time
        deadline = time.monotonic() + timeout
        while not self.event.is_set():
            if cancel is not None and cancel.is_set():
                raise OAuthError('Authorization cancelled.')
            left = deadline - time.monotonic()
            if left <= 0:
                raise OAuthError('timed out waiting for the browser callback')
            self.event.wait(min(left, 0.2))
        if self.httpd.error:
            raise OAuthError(self.httpd.error)
        return self.httpd.code


def login(provider: str, client_id: str, *, open_browser=True,
          timeout: float = TIMEOUT_SECONDS, opener=None, client_secret=None,
          login_hint=None, cancel=None) -> dict:
    """Run the full loopback flow and return the token response."""
    if not client_id.strip():
        raise OAuthError('a desktop OAuth client ID is required')
    config = provider_config(provider)
    verifier, challenge = pkce_pair()
    state = _b64url(secrets.token_bytes(16))
    with LoopbackServer(state, uri_host=config.get('redirect_host', '127.0.0.1')) as server:
        url = authorize_url(config, client_id, server.redirect_uri, state, challenge, login_hint)
        if open_browser and not webbrowser.open(url):
            raise OAuthError('Could not open the system browser for sign-in.')
        code = server.wait(timeout, cancel=cancel)
        if cancel is not None and cancel.is_set():
            raise OAuthError('Authorization cancelled.')
        tokens = exchange_code(config, client_id, code, verifier,
                               server.redirect_uri, opener, client_secret=client_secret)
    tokens['provider'] = config['key']
    return tokens


SERVICE_PREFIX = 'HB Continuum IMAP'


class KeyringUnavailable(OAuthError):
    """No OS credential store is available for the refresh token."""


def _keyring():
    """The OS credential store, or a failure that explains what is missing.

    OAuth tokens are stored only in an operating-system credential store; this
    module never writes them to a file, and a plaintext keyring backend is
    refused rather than accepted.
    """
    try:
        return oskeyring.client()
    except oskeyring.Unavailable as exc:
        raise KeyringUnavailable(
            'OAuth refresh tokens are stored only in the OS credential store: '
            + str(exc)) from None


def _account_key(account: str) -> str:
    return f'oauth:{account}'


def store_refresh_token(account: str, refresh_token: str) -> None:
    if not refresh_token:
        raise OAuthError('refusing to store an empty refresh token')
    keyring = _keyring()
    try:
        keyring.set_password(SERVICE_PREFIX, _account_key(account), refresh_token)
    except Exception as exc:
        raise OAuthError(f'the credential store refused the token: {exc}') from None


def load_refresh_token(account: str) -> str:
    keyring = _keyring()
    try:
        token = keyring.get_password(SERVICE_PREFIX, _account_key(account))
    except Exception as exc:
        raise OAuthError(f'the credential store could not be read: {exc}') from None
    if not token:
        raise OAuthError(f'no OAuth token stored for {account}')
    return token


def delete_refresh_token(account: str) -> None:
    keyring = _keyring()
    try:
        keyring.delete_password(SERVICE_PREFIX, _account_key(account))
    except Exception as exc:
        raise OAuthError(f'the credential store could not delete the token: {exc}') from None
