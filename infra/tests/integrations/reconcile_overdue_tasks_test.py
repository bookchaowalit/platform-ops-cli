#!/usr/bin/env python3
"""Offline tests: reconcile_overdue_tasks reads every Todoist v1 page with an encoded cursor."""
import io
import json
import os
import sys
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / 'infra/scripts/sync'), str(ROOT / 'infra/scripts/utils')]

# The module loads infra/.env and reads the token at import time; hide any local
# .env file and give the token an obvious dummy value.
_real_exists = Path.exists


def _no_env_file(path, *args, **kwargs):
    return False if path.name == '.env' else _real_exists(path, *args, **kwargs)


with patch.dict(os.environ, {'TODOIST_API_TOKEN': 'test-token'}), \
        patch.object(Path, 'exists', _no_env_file):
    import reconcile_overdue_tasks as rot


def query(url):
    return urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)


class FakeApi:
    """Serve pages keyed by the cursor in the request URL (None for the first page)."""

    def __init__(self, pages):
        self.pages = pages
        self.urls = []

    def __call__(self, req, **_):
        url = req.full_url
        self.urls.append(url)
        cursor = query(url).get('cursor', [None])[0]
        return io.BytesIO(json.dumps(self.pages[cursor]).encode())


class FetchAllTodoistTasksTest(unittest.TestCase):
    def test_second_page_request_carries_encoded_cursor(self):
        api = FakeApi({
            None: {'results': [{'id': '1', 'content': 'Task A'}], 'next_cursor': 'abc+/1=='},
            'abc+/1==': {'results': [{'id': '2', 'content': 'Task B'}], 'next_cursor': None},
        })
        with patch.object(rot, '_api_request', api), patch.object(rot.time, 'sleep') as sleep:
            tasks = rot.fetch_all_todoist_tasks()
        self.assertEqual([t['content'] for t in tasks], ['Task A', 'Task B'])
        self.assertEqual(len(api.urls), 2)
        for url in api.urls:
            self.assertTrue(url.startswith(f'{rot.TODOIST_BASE}/tasks?'), url)
            self.assertEqual(query(url)['limit'], ['200'])
        self.assertNotIn('cursor=', api.urls[0])
        self.assertIn('cursor=abc%2B%2F1%3D%3D', api.urls[1])
        self.assertEqual(query(api.urls[1])['cursor'], ['abc+/1=='])
        sleep.assert_called_once_with(rot.REQUEST_DELAY)

    @staticmethod
    def _pages(last_next_cursor):
        """20 pages, one task each; page i points at cursor c{i+1}."""
        pages = {}
        for i in range(20):
            key = None if i == 0 else f'c{i}'
            nxt = f'c{i + 1}' if i < 19 else last_next_cursor
            pages[key] = {'results': [{'id': str(i), 'content': f'Task {i}'}], 'next_cursor': nxt}
        return pages

    def test_raises_when_page_cap_reached_with_cursor_left(self):
        api = FakeApi(self._pages(last_next_cursor='c20'))
        with patch.object(rot, '_api_request', api), patch.object(rot.time, 'sleep'):
            with self.assertRaises(RuntimeError):
                rot.fetch_all_todoist_tasks()
        self.assertEqual(len(api.urls), 20)

    def test_returns_all_tasks_when_twentieth_page_is_last(self):
        api = FakeApi(self._pages(last_next_cursor=None))
        with patch.object(rot, '_api_request', api), patch.object(rot.time, 'sleep'):
            tasks = rot.fetch_all_todoist_tasks()
        self.assertEqual([t['id'] for t in tasks], [str(i) for i in range(20)])
        self.assertEqual(len(api.urls), 20)


if __name__ == '__main__':
    unittest.main()
