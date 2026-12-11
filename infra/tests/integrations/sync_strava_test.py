#!/usr/bin/env python3
"""Offline tests: sync_strava.fetch_activities reads every Strava activities page."""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / 'infra/scripts/sync'), str(ROOT / 'infra/scripts/utils')]

# Importing loads infra/.env through _env; hide any local .env file and give the
# token an obvious dummy value. Importing habits_store opens no connection, and
# api_get is patched in every test, so nothing touches the network or a store.
_real_exists = Path.exists


def _no_env_file(path, *args, **kwargs):
    return False if path.name == '.env' else _real_exists(path, *args, **kwargs)


with patch.dict(os.environ, {'STRAVA_ACCESS_TOKEN': 'test-token'}), \
        patch.object(Path, 'exists', _no_env_file):
    import sync_strava


class FakeApi:
    """Serve activity pages by the request's page number and record every call."""

    def __init__(self, page_sizes):
        self.page_sizes = page_sizes  # callable page -> number of activities
        self.calls = []

    def __call__(self, path, token, params=None):
        self.calls.append((path, token, dict(params or {})))
        page = int((params or {}).get('page', 1))  # Strava defaults to page 1
        return [{'id': page * 1000 + i, 'start_date_local': '2026-12-01T07:00:00Z'}
                for i in range(self.page_sizes(page))]


class FetchActivitiesTest(unittest.TestCase):
    def test_reads_full_first_page_and_short_second_page(self):
        api = FakeApi(lambda page: {1: 30, 2: 5}[page])
        with patch.object(sync_strava, 'api_get', api):
            activities = sync_strava.fetch_activities('test-token', days=30)
        self.assertEqual(len(activities), 35)
        self.assertEqual([a['id'] for a in activities],
                         [1000 + i for i in range(30)] + [2000 + i for i in range(5)])
        self.assertEqual([c[2]['page'] for c in api.calls], [1, 2])
        self.assertEqual({c[0] for c in api.calls}, {'/athlete/activities'})
        self.assertEqual({c[1] for c in api.calls}, {'test-token'})
        afters = {c[2]['after'] for c in api.calls}
        self.assertEqual(len(afters), 1, 'every page uses the same after')
        self.assertEqual({str(c[2]['per_page']) for c in api.calls}, {'30'})

    def test_empty_first_page_returns_empty_list_after_one_request(self):
        api = FakeApi(lambda page: 0)
        with patch.object(sync_strava, 'api_get', api):
            activities = sync_strava.fetch_activities('test-token')
        self.assertEqual(activities, [])
        self.assertEqual(len(api.calls), 1)
        self.assertEqual(api.calls[0][2].get('page'), 1)

    def test_twenty_full_pages_raise_instead_of_partial_list(self):
        api = FakeApi(lambda page: 30)
        with patch.object(sync_strava, 'api_get', api):
            with self.assertRaises(RuntimeError):
                sync_strava.fetch_activities('test-token', days=365)
        self.assertEqual([c[2]['page'] for c in api.calls], list(range(1, 21)))


if __name__ == '__main__':
    unittest.main()
