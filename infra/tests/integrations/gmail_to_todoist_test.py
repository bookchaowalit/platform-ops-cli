#!/usr/bin/env python3
"""Offline tests: gmail_to_todoist reads every Todoist v1 page and de-duplicates within a run."""
import contextlib
import io
import json
import sys
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / 'infra/scripts/sync'), str(ROOT / 'infra/scripts/utils')]
import _env

# The module resolves credentials at import time; give it obvious dummy values.
with patch.object(_env, 'get_env', return_value='test-token'), \
        patch.object(_env, 'get_google_creds',
                     return_value=('test-client-id', 'test-client-secret', 'test-refresh-token')):
    import gmail_to_todoist as g2t

HEADERS = {'Authorization': 'Bearer test-token'}


def query(url):
    return urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)


class FakeApi:
    """Serve pages keyed by the cursor in the request URL (None for the first page)."""

    def __init__(self, pages):
        self.pages = pages
        self.urls = []

    def __call__(self, url, headers=None, **_):
        self.urls.append(url)
        cursor = query(url).get('cursor', [None])[0]
        return self.pages[cursor]


class GmailToTodoistPagingTest(unittest.TestCase):
    def test_existing_tasks_read_every_page_with_encoded_cursor(self):
        api = FakeApi({
            None: {'results': [{'content': 'Task A'}], 'next_cursor': 'abc+/1=='},
            'abc+/1==': {'results': [{'content': 'Task B'}], 'next_cursor': 'x/y+z'},
            'x/y+z': {'results': [{'content': 'Task C'}], 'next_cursor': None},
        })
        with patch.object(g2t, 'api_request', api):
            titles = g2t.get_existing_tasks(HEADERS, '42')
        self.assertEqual(titles, {'Task A', 'Task B', 'Task C'})
        self.assertEqual(len(api.urls), 3)
        for url in api.urls:
            self.assertTrue(url.startswith(f'{g2t.TODOIST_BASE}/tasks?'), url)
            self.assertEqual(query(url)['project_id'], ['42'])
            self.assertEqual(query(url)['limit'], ['200'])
        self.assertIn('cursor=abc%2B%2F1%3D%3D', api.urls[1])
        self.assertIn('cursor=x%2Fy%2Bz', api.urls[2])
        self.assertNotIn('cursor=', api.urls[0])

    def test_projects_read_every_page(self):
        api = FakeApi({
            None: {'results': [{'name': 'Inbox', 'id': '1'}], 'next_cursor': 'p+2'},
            'p+2': {'results': [{'name': 'Work', 'id': '2'}], 'next_cursor': ''},
        })
        with patch.object(g2t, 'api_request', api):
            projects = g2t.get_todoist_projects(HEADERS)
        self.assertEqual(projects, {'Inbox': '1', 'Work': '2'})
        self.assertEqual(len(api.urls), 2)
        self.assertIn('cursor=p%2B2', api.urls[1])
        self.assertTrue(all(query(u)['limit'] == ['200'] for u in api.urls))

    def test_plain_list_response_is_one_page(self):
        api = FakeApi({None: [{'content': 'Only'}, {'content': 'Two'}]})
        with patch.object(g2t, 'api_request', api):
            titles = g2t.get_existing_tasks(HEADERS, '7')
        self.assertEqual(titles, {'Only', 'Two'})
        self.assertEqual(len(api.urls), 1)

    def test_endless_cursor_stops_at_cap_with_error(self):
        calls = []

        def endless(url, headers=None, **_):
            calls.append(url)
            return {'results': [{'content': f'T{len(calls)}'}], 'next_cursor': f'c{len(calls)}'}

        with patch.object(g2t, 'api_request', endless):
            with self.assertRaises(RuntimeError):
                g2t.get_existing_tasks(HEADERS, '9')
        self.assertEqual(len(calls), g2t.MAX_TODOIST_PAGES)
        self.assertEqual(g2t.MAX_TODOIST_PAGES, 50)


class GmailToTodoistMainTest(unittest.TestCase):
    def test_same_new_subject_twice_creates_one_task(self):
        emails = [
            {'id': 'm1', 'from': 'a@example.com', 'subject': 'Same new subject',
             'date': '', 'snippet': 'first', 'labels': []},
            {'id': 'm2', 'from': 'b@example.com', 'subject': 'Same new subject',
             'date': '', 'snippet': 'second', 'labels': []},
        ]
        stdout = io.StringIO()
        with patch.object(sys, 'argv', ['gmail_to_todoist.py', '--json']), \
                patch.object(g2t, 'get_google_token', return_value='test-google-token'), \
                patch.object(g2t, 'get_todoist_headers', return_value=HEADERS), \
                patch.object(g2t, 'fetch_starred_emails', return_value=emails), \
                patch.object(g2t, 'get_todoist_projects', return_value={'Inbox': '1'}), \
                patch.object(g2t, 'get_existing_tasks', return_value={'Older task'}), \
                patch.object(g2t, 'create_todoist_task', return_value={'id': 't1'}) as create, \
                patch.object(g2t.time, 'sleep'), \
                patch.object(g2t, 'open_cell_store') as cell_store, \
                contextlib.redirect_stdout(stdout):
            g2t.main()
        self.assertEqual(create.call_count, 1)
        self.assertEqual(create.call_args.args[1], 'Same new subject')
        result = json.loads(stdout.getvalue().strip().splitlines()[-1])
        self.assertEqual(result['status'], 'success')
        self.assertEqual(result['created'], 1)
        self.assertEqual(result['skipped'], 1)
        self.assertEqual(result['total_starred'], 2)
        cell_store.assert_called_once()


if __name__ == '__main__':
    unittest.main()
