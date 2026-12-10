#!/usr/bin/env python3
"""Offline tests: reconcile_overdue_tasks reads every Todoist v1 page with an encoded cursor."""
import io
import json
import os
import sys
import unittest
import urllib.parse
from datetime import timezone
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


class FakeStore:
    """In-memory store: list(due_before=...) keeps rows due strictly before that date."""

    def __init__(self, rows):
        self.rows = rows
        self.list_calls = []
        self.updates = []

    def list(self, **kwargs):
        self.list_calls.append(kwargs)
        return [r for r in self.rows if r['due_date'] < kwargs['due_before']]

    def update(self, task_id, fields, **_):
        self.updates.append((task_id, fields))


class FakeDatetime(rot.datetime):
    """Local clock 2026-01-02 00:30 (UTC+7); the UTC date is still 2026-01-01."""

    @classmethod
    def now(cls, tz=None):
        if tz is None:
            return cls(2026, 1, 2, 0, 30)
        return cls(2026, 1, 1, 17, 30, tzinfo=timezone.utc).astimezone(tz)


class ReconcileOverdueLocalDateTest(unittest.TestCase):
    def test_task_due_yesterday_local_is_overdue_while_utc_date_lags(self):
        store = FakeStore([{'id': 't1', 'title': 'Local task', 'project': 'Home',
                            'status': 'open', 'due_date': '2026-01-01',
                            'external_source': None, 'external_id': None}])
        with patch.object(rot, '_store', return_value=store), \
                patch.object(rot, 'TODAY', '2026-01-02'), \
                patch.object(rot, 'datetime', FakeDatetime), \
                patch('sys.stdout', new_callable=io.StringIO):
            updated, errors = rot.reconcile_overdue('dummy.db', execute=True,
                                                    todoist_only=False, local_only=False)
        self.assertEqual(store.list_calls[0]['due_before'], '2026-01-02')
        self.assertEqual((updated, errors), (1, 0))
        self.assertEqual(store.updates, [('t1', {'due_date': '2026-01-02'})])


class MainTokenCheckTest(unittest.TestCase):
    """Without a token, main() stops before any run that calls Todoist."""

    def _run_main(self, argv):
        phases = {name: patch.object(rot, name, return_value=(0, 0) if name == 'reconcile_overdue' else 0)
                  for name in ('reconcile_overdue', 'pull_completed', 'push_new_tasks', 'auto_cleanup')}
        mocks = {}
        for name, p in phases.items():
            mocks[name] = p.start()
            self.addCleanup(p.stop)
        out = io.StringIO()
        with patch.object(rot, 'TOKEN', None), \
                patch.object(sys, 'argv', ['reconcile_overdue_tasks.py', *argv]), \
                patch('sys.stdout', out):
            try:
                rot.main()
                code = None
            except SystemExit as e:
                code = e.code
        return code, mocks, out.getvalue()

    def test_dry_run_without_token_exits_before_calling_todoist(self):
        code, mocks, out = self._run_main([])
        self.assertEqual(code, 1)
        self.assertIn('TODOIST_API_TOKEN not set', out)
        for name in ('reconcile_overdue', 'pull_completed', 'push_new_tasks'):
            mocks[name].assert_not_called()

    def test_archive_only_without_token_runs_cleanup(self):
        code, mocks, _ = self._run_main(['--archive-only'])
        self.assertIsNone(code)
        mocks['auto_cleanup'].assert_called_once()

    def test_local_only_without_token_runs_reconcile(self):
        code, mocks, _ = self._run_main(['--local-only'])
        self.assertIsNone(code)
        mocks['reconcile_overdue'].assert_called_once()
        mocks['pull_completed'].assert_not_called()
        mocks['push_new_tasks'].assert_not_called()


if __name__ == '__main__':
    unittest.main()
