#!/usr/bin/env python3
"""GitHub App installation tokens with the Python standard library only.

Contract (owner decision 2026-11-28): GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY name one App that is
installed on every owner a consumer touches. The App JWT is RS256 (iat = now - 60, exp = now + 540,
iss = App id); the installation id comes from /orgs/{owner}/installation with a fallback to
/users/{owner}/installation; tokens are minted per owner with a down-scoped body and re-minted when
less than five minutes remain. PKCS#1 and PKCS#8 PEM keys are accepted, and literal "\\n" sequences
count as newlines.

Secrets never leave this module in text form: errors carry a code, the HTTP status and the owner
only, never the key, the JWT or a token.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
import time
from datetime import datetime, timezone
from typing import Callable
from urllib import error, request
from urllib.parse import quote

API = 'https://api.github.com'
USER_AGENT = 'bookchaowalit-github-app-client/1'
# DigestInfo prefix for SHA-256 (RFC 8017 section 9.2, note 1).
_SHA256_PREFIX = bytes.fromhex('3031300d060960864801650304020105000420')
_RSA_OID = bytes.fromhex('2a864886f70d010101')
REMINT_SECONDS = 300

Transport = Callable[[str, str, dict, bytes | None], tuple[int, object]]


class GitHubAppError(RuntimeError):
    """A failure that is safe to print: code, HTTP status and owner only."""

    def __init__(self, code: str, *, status: int | None = None, owner: str | None = None):
        self.code, self.status, self.owner = code, status, owner
        detail = ', '.join(part for part in [f'status {status}' if status is not None else '',
                                             f'owner {owner}' if owner else ''] if part)
        super().__init__(code + (f' ({detail})' if detail else ''))


def configured(environ: dict | None = None) -> bool:
    """True when both App variables are set; otherwise callers keep their PAT behaviour."""
    environ = os.environ if environ is None else environ
    return bool(environ.get('GITHUB_APP_ID', '').strip() and environ.get('GITHUB_APP_PRIVATE_KEY', '').strip())


# --- RSA private key (DER) -------------------------------------------------------------------

def _der(data: bytes, offset: int) -> tuple[int, bytes, int]:
    """Read one DER TLV at offset; return (tag, value, next offset)."""
    if offset + 2 > len(data):
        raise GitHubAppError('github_app_key_invalid')
    tag, length = data[offset], data[offset + 1]
    offset += 2
    if length & 0x80:
        count = length & 0x7F
        if not count or count > 4 or offset + count > len(data):
            raise GitHubAppError('github_app_key_invalid')
        length = int.from_bytes(data[offset:offset + count], 'big')
        offset += count
    if offset + length > len(data):
        raise GitHubAppError('github_app_key_invalid')
    return tag, data[offset:offset + length], offset + length


def _sequence(data: bytes) -> list[tuple[int, bytes]]:
    tag, body, end = _der(data, 0)
    if tag != 0x30 or end != len(data):
        raise GitHubAppError('github_app_key_invalid')
    items, offset = [], 0
    while offset < len(body):
        item_tag, value, offset = _der(body, offset)
        items.append((item_tag, value))
    return items


def _pkcs1(der: bytes) -> tuple[int, int]:
    items = _sequence(der)
    if len(items) < 9 or any(tag != 0x02 for tag, _ in items[:9]) or int.from_bytes(items[0][1], 'big') != 0:
        raise GitHubAppError('github_app_key_invalid')
    n, d = (int.from_bytes(items[i][1], 'big') for i in (1, 3))
    if n.bit_length() < 2048 or not 0 < d < n:
        raise GitHubAppError('github_app_key_invalid')
    return n, d


def load_private_key(pem: str) -> tuple[int, int]:
    """Return (n, d) from a PKCS#1 or PKCS#8 RSA PEM; literal \\n sequences are newlines."""
    text = (pem or '').replace('\\n', '\n').strip()
    for label, pkcs8 in [('RSA PRIVATE KEY', False), ('PRIVATE KEY', True)]:
        begin, end = f'-----BEGIN {label}-----', f'-----END {label}-----'
        if text.startswith(begin) and text.endswith(end):
            body = ''.join(text[len(begin):-len(end)].split())
            try:
                der = base64.b64decode(body, validate=True)
            except ValueError as exc:
                raise GitHubAppError('github_app_key_invalid') from exc
            if not pkcs8:
                return _pkcs1(der)
            items = _sequence(der)
            if len(items) < 3 or items[1][0] != 0x30 or items[2][0] != 0x04:
                raise GitHubAppError('github_app_key_invalid')
            oid_tag, oid, _ = _der(items[1][1], 0)
            if (oid_tag, oid) != (0x06, _RSA_OID):
                raise GitHubAppError('github_app_key_not_rsa')
            return _pkcs1(items[2][1])
    raise GitHubAppError('github_app_key_invalid')


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def sign_rs256(key: tuple[int, int], message: bytes) -> bytes:
    """RSASSA-PKCS1-v1_5 with SHA-256 (RFC 8017 section 8.2.1)."""
    n, d = key
    size = (n.bit_length() + 7) // 8
    digest = _SHA256_PREFIX + hashlib.sha256(message).digest()
    encoded = b'\x00\x01' + b'\xff' * (size - len(digest) - 3) + b'\x00' + digest
    return pow(int.from_bytes(encoded, 'big'), d, n).to_bytes(size, 'big')


def app_jwt(app_id: str, key: tuple[int, int], now: float | None = None) -> str:
    now = int(time.time() if now is None else now)
    issuer: int | str = int(app_id) if app_id.isdigit() else app_id
    header = _b64url(json.dumps({'alg': 'RS256', 'typ': 'JWT'}, separators=(',', ':')).encode())
    claims = _b64url(json.dumps({'iat': now - 60, 'exp': now + 540, 'iss': issuer}, separators=(',', ':')).encode())
    signing_input = f'{header}.{claims}'.encode('ascii')
    return f'{header}.{claims}.{_b64url(sign_rs256(key, signing_input))}'


# --- HTTP -------------------------------------------------------------------------------------

def urllib_transport(method: str, url: str, headers: dict, body: bytes | None) -> tuple[int, object]:
    req = request.Request(url, data=body, method=method, headers=headers)
    try:
        with request.urlopen(req, timeout=30) as response:  # noqa: S310 - fixed https API host
            raw, status = response.read(), response.status
    except error.HTTPError as exc:
        return exc.code, None
    except (error.URLError, OSError, TimeoutError) as exc:
        raise GitHubAppError('github_app_unreachable') from exc
    try:
        return status, json.loads(raw.decode('utf-8')) if raw else None
    except ValueError as exc:
        raise GitHubAppError('github_app_invalid_json', status=status) from exc


class GitHubApp:
    """Mint and cache installation tokens per owner and requested scope."""

    def __init__(self, app_id: str, private_key: str, *, transport: Transport | None = None,
                 clock: Callable[[], float] = time.time):
        if not str(app_id or '').strip():
            raise GitHubAppError('github_app_id_missing')
        self._app_id = str(app_id).strip()
        self._key = load_private_key(private_key)
        self._transport = transport or urllib_transport
        self._clock = clock
        self._installations: dict[str, dict] = {}
        self._tokens: dict[tuple, tuple[str, float]] = {}
        self._lock = threading.Lock()

    @classmethod
    def from_env(cls, environ: dict | None = None, **kwargs) -> 'GitHubApp | None':
        environ = os.environ if environ is None else environ
        if not configured(environ):
            return None
        return cls(environ['GITHUB_APP_ID'], environ['GITHUB_APP_PRIVATE_KEY'], **kwargs)

    def _call(self, method: str, path: str, bearer: str, body: dict | None = None) -> tuple[int, object]:
        headers = {'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28',
                   'User-Agent': USER_AGENT, 'Authorization': 'Bearer ' + bearer}
        data = None
        if body is not None:
            headers['Content-Type'] = 'application/json'
            data = json.dumps(body).encode('utf-8')
        return self._transport(method, API + path, headers, data)

    def jwt(self) -> str:
        return app_jwt(self._app_id, self._key, self._clock())

    def installation(self, owner: str) -> dict:
        """The owner's installation record (org first, then user); cached for the process."""
        with self._lock:
            if owner in self._installations:
                return self._installations[owner]
        token, status = self.jwt(), None
        for kind in ('orgs', 'users'):
            status, payload = self._call('GET', f'/{kind}/{quote(owner, safe="")}/installation', token)
            if status == 200 and isinstance(payload, dict) and isinstance(payload.get('id'), int):
                account = payload.get('account') if isinstance(payload.get('account'), dict) else {}
                if str(account.get('login', '')).casefold() != owner.casefold():
                    raise GitHubAppError('github_app_installation_mismatch', status=status, owner=owner)
                with self._lock:
                    self._installations[owner] = payload
                return payload
            if status != 404:
                break
        raise GitHubAppError('github_app_not_installed' if status == 404 else 'github_app_installation_lookup_failed',
                             status=status, owner=owner)

    def installations(self) -> list[dict]:
        """Every installation of the App (JWT only, no installation permission needed)."""
        token, rows, page = self.jwt(), [], 1
        while True:
            status, payload = self._call('GET', f'/app/installations?per_page=100&page={page}', token)
            if status != 200 or not isinstance(payload, list):
                raise GitHubAppError('github_app_installations_failed', status=status)
            rows += [row for row in payload if isinstance(row, dict)]
            if len(payload) < 100:
                return rows
            page += 1

    def token(self, owner: str, permissions: dict[str, str], repositories: list[str] | None = None) -> str:
        """An installation token for owner, down-scoped to permissions (and repository names)."""
        names = None
        if repositories:
            # The API wants bare repository names of this installation's account, not owner/name.
            bare = []
            for name in repositories:
                prefix, _, repo = name.rpartition('/')
                if (prefix and prefix.casefold() != owner.casefold()) or not repo:
                    raise GitHubAppError('github_app_repository_outside_owner', owner=owner)
                bare.append(repo)
            names = tuple(sorted(set(bare)))
        key = (owner.casefold(), tuple(sorted(permissions.items())), names)
        with self._lock:
            cached = self._tokens.get(key)
            if cached and cached[1] - self._clock() > REMINT_SECONDS:
                return cached[0]
        installation = self.installation(owner)
        body: dict = {'permissions': dict(permissions)}
        if names:
            body['repositories'] = list(names)
        status, payload = self._call('POST', f"/app/installations/{installation['id']}/access_tokens", self.jwt(), body)
        if status != 201 or not isinstance(payload, dict) or not isinstance(payload.get('token'), str):
            raise GitHubAppError('github_app_token_failed', status=status, owner=owner)
        try:
            expires = datetime.strptime(payload['expires_at'], '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc).timestamp()
        except (KeyError, TypeError, ValueError):
            expires = self._clock() + 3600
        with self._lock:
            self._tokens[key] = (payload['token'], expires)
        return payload['token']


def git_auth_env(tokens: dict[str, str], environ: dict | None = None) -> dict[str, str]:
    """GIT_CONFIG_* variables that send each owner's token only to https://github.com/<owner>/.

    The header lives in the child process environment: never in a remote URL, .git/config or output.
    Existing GIT_CONFIG_COUNT entries are kept.
    """
    environ = os.environ if environ is None else environ
    try:
        start = int(environ.get('GIT_CONFIG_COUNT', '0') or 0)
    except ValueError:
        start = 0
    result = {}
    for offset, (owner, token) in enumerate(sorted(tokens.items())):
        basic = base64.b64encode(f'x-access-token:{token}'.encode()).decode('ascii')
        result[f'GIT_CONFIG_KEY_{start + offset}'] = f'http.https://github.com/{owner}/.extraheader'
        result[f'GIT_CONFIG_VALUE_{start + offset}'] = f'AUTHORIZATION: basic {basic}'
    result['GIT_CONFIG_COUNT'] = str(start + len(tokens))
    return result
