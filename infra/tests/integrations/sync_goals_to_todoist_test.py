#!/usr/bin/env python3
"""Offline tests: sync_goals_to_todoist sees existing tasks on every Todoist v1 page."""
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
# .env file and give the token an obvious dummy value. Importing cell_store opens
# no connection, so no cell store is touched.
_real_exists = Path.exists


def _no_env_file(path, *args, **kwargs):
    return False if path.name == '.env' else _real_exists(path, *args, **kwargs)


with patch.dict(os.environ, {'TODOIST_API_TOKEN': 'test-token'}), \
        patch.object(Path, 'exists', _no_env_file):
    import sync_goals_to_todoist as sgt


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
        return io.BytesIO(json.dumps(self.pages(cursor) if callable(self.pages) else self.pages[cursor]).encode())


class GetExistingTasksTest(unittest.TestCase):
    def test_reads_every_page_with_encoded_cursor(self):
        api = FakeApi({
            None: {'results': [{'id': '1', 'content': 'Task A'}], 'next_cursor': 'abc+/1=='},
            'abc+/1==': {'results': [{'id': '2', 'content': 'Task B'}], 'next_cursor': None},
        })
        with patch.object(sgt, '_api_request', api):
            existing = sgt.get_existing_tasks('proj 42')
        self.assertEqual(existing, {'Task A': '1', 'Task B': '2'})
        self.assertEqual(len(api.urls), 2)
        for url in api.urls:
            self.assertTrue(url.startswith(f'{sgt.BASE_URL}/tasks?'), url)
            self.assertEqual(query(url)['project_id'], ['proj 42'])
        self.assertNotIn('cursor', query(api.urls[0]))
        # The raw cursor characters are percent-encoded on the wire.
        self.assertIn('cursor=abc%2B%2F1%3D%3D', api.urls[1])
        self.assertEqual(query(api.urls[1])['cursor'], ['abc+/1=='])

    def test_raises_when_more_pages_remain_after_twenty(self):
        api = FakeApi(lambda cursor: {
            'results': [{'id': str(cursor), 'content': f'Task {cursor}'}],
            'next_cursor': f'c{int((cursor or "c0")[1:]) + 1}',
        })
        with patch.object(sgt, '_api_request', api):
            with self.assertRaises(RuntimeError):
                sgt.get_existing_tasks('42')
        self.assertEqual(len(api.urls), 20)

    def test_object_without_results_aborts_instead_of_empty_page(self):
        for pages in (
            {None: {'error': 'unexpected success response'}},
            {None: {'results': [{'id': '1', 'content': 'Task A'}], 'next_cursor': 'p2'},
             'p2': {'error': 'unexpected success response'}},
        ):
            with patch.object(sgt, '_api_request', FakeApi(pages)):
                with self.assertRaises(KeyError):
                    sgt.get_existing_tasks('42')

    def test_bare_list_response_still_supported(self):
        with patch.object(sgt, '_api_request', FakeApi({None: [{'id': '1', 'content': 'Task A'}]})):
            self.assertEqual(sgt.get_existing_tasks('42'), {'Task A': '1'})


if __name__ == '__main__':
    unittest.main()
