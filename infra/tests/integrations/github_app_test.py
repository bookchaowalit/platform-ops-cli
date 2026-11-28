#!/usr/bin/env python3
"""GitHub App installation tokens: key loading, JWT, installation lookup, down-scoping, no leaks.

Offline: HTTP is a fake transport and the throwaway RSA key comes from the openssl CLI.
"""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

MODULE = Path(__file__).resolve().parents[3] / 'infra/scripts/utils/github_app.py'
spec = importlib.util.spec_from_file_location('github_app', MODULE)
ga = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = ga
spec.loader.exec_module(ga)


def _b64(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + '=' * (-len(part) % 4))


@unittest.skipUnless(shutil.which('openssl'), 'openssl CLI is needed to generate a throwaway key')
class GitHubAppTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as tmp:
            pkcs8 = Path(tmp) / 'k8.pem'
            subprocess.run(['openssl', 'genpkey', '-algorithm', 'RSA', '-pkeyopt', 'rsa_keygen_bits:2048',
                            '-out', str(pkcs8)], check=True, capture_output=True)
            pkcs1 = subprocess.run(['openssl', 'pkey', '-in', str(pkcs8), '-traditional'], check=True,
                                   capture_output=True, text=True).stdout
            if 'BEGIN RSA PRIVATE KEY' not in pkcs1:  # OpenSSL 1.x spelling
                pkcs1 = subprocess.run(['openssl', 'rsa', '-in', str(pkcs8)], check=True,
                                       capture_output=True, text=True).stdout
            cls.pkcs8, cls.pkcs1 = pkcs8.read_text(), pkcs1

    def app(self, routes, clock=lambda: 1_800_000_000.0):
        calls = []

        def transport(method, url, headers, body):
            calls.append((method, url, headers, json.loads(body) if body else None))
            path = url.removeprefix(ga.API)
            for (m, p), reply in routes.items():
                if m == method and p == path:
                    return reply() if callable(reply) else reply
            return 404, None
        return ga.GitHubApp('12345', self.pkcs8, transport=transport, clock=clock), calls

    def test_pkcs1_pkcs8_and_escaped_newlines_load_the_same_key(self):
        one = ga.load_private_key(self.pkcs1)
        eight = ga.load_private_key(self.pkcs8)
        self.assertEqual(one, eight)
        self.assertEqual(ga.load_private_key(self.pkcs8.strip().replace('\n', '\\n')), eight)

    def test_bad_key_error_never_contains_key_material(self):
        broken = self.pkcs8.replace('A', 'B', 3)[:-40] + '\n-----END PRIVATE KEY-----'
        for text in [broken, 'not a key', '']:
            with self.assertRaises(ga.GitHubAppError) as error:
                ga.load_private_key(text)
            self.assertTrue(error.exception.code.startswith('github_app_key'))
            self.assertNotIn('PRIVATE', str(error.exception))
            self.assertNotIn(self.pkcs8.splitlines()[1][:20], str(error.exception))

    def test_jwt_claims_and_rs256_signature(self):
        token = ga.app_jwt('12345', ga.load_private_key(self.pkcs8), now=1_000_000)
        header, claims, signature = token.split('.')
        self.assertEqual(json.loads(_b64(header)), {'alg': 'RS256', 'typ': 'JWT'})
        self.assertEqual(json.loads(_b64(claims)), {'iat': 999_940, 'exp': 1_000_540, 'iss': 12345})
        n, _ = ga.load_private_key(self.pkcs8)
        recovered = pow(int.from_bytes(_b64(signature), 'big'), 65537, n).to_bytes(256, 'big')
        digest = hashlib.sha256(f'{header}.{claims}'.encode()).digest()
        self.assertTrue(recovered.startswith(b'\x00\x01\xff'))
        self.assertTrue(recovered.endswith(ga._SHA256_PREFIX + digest))

    def test_installation_falls_back_from_org_to_user_and_is_cached(self):
        app, calls = self.app({('GET', '/users/someone/installation'):
                               (200, {'id': 7, 'account': {'login': 'someone', 'type': 'User'}})})
        self.assertEqual(app.installation('someone')['id'], 7)
        self.assertEqual(app.installation('someone')['id'], 7)
        self.assertEqual([c[1] for c in calls], [ga.API + '/orgs/someone/installation',
                                                 ga.API + '/users/someone/installation'])
        headers = calls[0][2]
        self.assertEqual(headers['Accept'], 'application/vnd.github+json')
        self.assertEqual(headers['X-GitHub-Api-Version'], '2022-11-28')
        self.assertNotIn('python-urllib', headers['User-Agent'].lower())
        self.assertTrue(headers['Authorization'].startswith('Bearer '))

    def test_missing_installation_reports_status_and_owner_only(self):
        app, calls = self.app({})
        with self.assertRaises(ga.GitHubAppError) as error:
            app.installation('nobody')
        self.assertEqual((error.exception.code, error.exception.status, error.exception.owner),
                         ('github_app_not_installed', 404, 'nobody'))
        jwt = calls[0][2]['Authorization'].split()[1]
        self.assertNotIn(jwt, str(error.exception))

    def test_token_body_is_down_scoped_cached_and_reminted_near_expiry(self):
        now = [1_800_000_000.0]
        serial = iter(range(100))
        expires = '2027-01-15T08:30:00Z'  # 1_800_001_800 = now + 30 min
        app, calls = self.app({
            ('GET', '/orgs/acme/installation'): (200, {'id': 9, 'account': {'login': 'acme'}}),
            ('POST', '/app/installations/9/access_tokens'):
                lambda: (201, {'token': f'ghs_secret{next(serial)}', 'expires_at': expires}),
        }, clock=lambda: now[0])
        first = app.token('acme', {'contents': 'write', 'metadata': 'read'}, ['acme/hub'])
        self.assertEqual(app.token('acme', {'metadata': 'read', 'contents': 'write'}, ['acme/hub']), first)
        posts = [c for c in calls if c[0] == 'POST']
        self.assertEqual(posts[0][3], {'permissions': {'contents': 'write', 'metadata': 'read'},
                                       'repositories': ['hub']})  # bare names, as the API requires
        with self.assertRaises(ga.GitHubAppError) as error:
            app.token('acme', {'metadata': 'read'}, ['other/hub'])
        self.assertEqual(error.exception.code, 'github_app_repository_outside_owner')
        app.token('acme', {'metadata': 'read'})
        self.assertEqual([c for c in calls if c[0] == 'POST'][1][3], {'permissions': {'metadata': 'read'}})
        self.assertEqual(len([c for c in calls if c[0] == 'POST']), 2)
        now[0] = 1_800_001_800 - 299  # less than five minutes left
        self.assertNotEqual(app.token('acme', {'contents': 'write', 'metadata': 'read'}, ['acme/hub']), first)
        self.assertEqual(len([c for c in calls if c[0] == 'GET']), 1)  # installation id stays cached

    def test_token_failure_carries_no_secret(self):
        app, calls = self.app({('GET', '/orgs/acme/installation'): (200, {'id': 9, 'account': {'login': 'acme'}}),
                               ('POST', '/app/installations/9/access_tokens'): (403, {'token': 'ghs_leak'})})
        with self.assertRaises(ga.GitHubAppError) as error:
            app.token('acme', {'metadata': 'read'})
        text = str(error.exception)
        self.assertEqual(text, 'github_app_token_failed (status 403, owner acme)')
        self.assertNotIn(calls[-1][2]['Authorization'].split()[1], text)

    def test_installation_for_another_account_is_refused(self):
        app, _ = self.app({('GET', '/orgs/acme/installation'): (200, {'id': 9, 'account': {'login': 'evil'}})})
        with self.assertRaises(ga.GitHubAppError) as error:
            app.installation('acme')
        self.assertEqual(error.exception.code, 'github_app_installation_mismatch')

    def test_unset_variables_mean_pat_fallback(self):
        self.assertIsNone(ga.GitHubApp.from_env({}))
        self.assertIsNone(ga.GitHubApp.from_env({'GITHUB_APP_ID': '1', 'GITHUB_APP_PRIVATE_KEY': ' '}))
        self.assertIsNotNone(ga.GitHubApp.from_env({'GITHUB_APP_ID': '1', 'GITHUB_APP_PRIVATE_KEY': self.pkcs8}))

    def test_git_header_reaches_only_its_owner(self):
        env = ga.git_auth_env({'acme': 'tok-a', 'acme-ai': 'tok-b'}, environ={'GIT_CONFIG_COUNT': '1'})
        self.assertEqual(env['GIT_CONFIG_COUNT'], '3')
        self.assertNotIn('GIT_CONFIG_KEY_0', env)
        full = {**os.environ, 'GIT_CONFIG_KEY_0': 'core.quotepath', 'GIT_CONFIG_VALUE_0': 'false', **env}

        def header(url):
            proc = subprocess.run(['git', 'config', '--get-urlmatch', 'http.extraheader', url],
                                  capture_output=True, text=True, env=full)
            return proc.stdout.strip()
        expected = 'AUTHORIZATION: basic ' + base64.b64encode(b'x-access-token:tok-a').decode()
        self.assertEqual(header('https://github.com/acme/hub.git'), expected)
        self.assertNotEqual(header('https://github.com/acme-ai/hub.git'), expected)
        self.assertEqual(header('https://github.com/acme-other/hub.git'), '')


if __name__ == '__main__':
    unittest.main(verbosity=2)
