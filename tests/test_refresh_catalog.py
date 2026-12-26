"""Tests for authoritative metadata refresh and public-only reconciliation."""

import io
import json
import sys
import tempfile
import unittest
import urllib.error
from collections import Counter
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'pipeline'))

from harvest_enumerate import Limiter  # noqa: E402
from rebuild_catalog import attach_deep, load_packed, merge_live_record, write_artifacts  # noqa: E402
from reconcile_stale_rows import resolve  # noqa: E402
from catalog_summary import render  # noqa: E402


class RefreshTest(unittest.TestCase):
    def test_live_empty_metadata_wins_over_shard(self):
        catalog = {'test/repo': {'id': 17}}
        attach_deep(catalog, {17: {'description': 'stale', 'topics': ['old'],
                                   'pushed_at': '2026-09-25', 'is_archived': False,
                                   'beginner_intel': {'what_it_does': 'Curated'}}})
        merge_live_record(catalog, {'owner': 'Test', 'name': 'Repo', 'id': 99,
                                    'stars': 700, 'forks': 14, 'description': '', 'topics': [],
                                    'pushed_at': None, 'is_archived': True}, Counter())
        row = catalog['test/repo']
        self.assertEqual(row['id'], 17)
        self.assertEqual(row['full_name'], 'Test/Repo')
        self.assertEqual(row['description'], '')
        self.assertEqual(row['topics'], [])
        self.assertEqual(row['license'], 'Unknown')
        self.assertIsNone(row['pushed_at'])
        self.assertTrue(row['is_archived'])
        self.assertEqual(row['beginner_intel']['what_it_does'], 'Curated')

    def test_creation_dates_and_filter_fields_survive_both_tier1_formats(self):
        records = [
            {'id': 1, 'owner': 'o', 'name': 'new', 'stars': 900, 'forks': 20, 'language': 'Python',
             'domain': 'AI & Machine Learning', 'subsystem': 'General Components', 'artifact': 'Library / SDK',
             'license': 'MIT', 'topics': ['llm'], 'created_at': '2026-12-20T12:00:00Z',
             'pushed_at': '2026-12-20T12:00:00Z'},
            {'id': 2, 'owner': 'o', 'name': 'unknown', 'stars': 800, 'forks': 10, 'language': 'Other',
             'domain': 'Other / General', 'subsystem': 'General Components', 'artifact': 'Application / Service',
             'license': 'Unknown', 'created_at': None},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            write_artifacts(records, tmp)
            packed = json.loads((Path(tmp) / 'catalog-packed.json').read_text())
            fallback = json.loads((Path(tmp) / 'catalog-index.json').read_text())
            restored = load_packed(str(Path(tmp) / 'catalog-packed.json'))
            self.assertEqual(packed['created'], [1797768000, None])
            self.assertEqual(restored['o/new']['created_at'], '2026-12-20T12:00:00Z')
            self.assertIsNone(restored['o/unknown']['created_at'])
            self.assertEqual([r['createdAt'] for r in fallback], packed['created'])
            self.assertEqual([r['licenseTier'] for r in fallback], packed['license_tiers'])
            self.assertEqual([r['signal'] for r in fallback], packed['signal'])
            self.assertEqual(fallback[0]['topics'], ['llm'])
            self.assertEqual(fallback[0]['activity'], {'status': packed['activity'][0][0], 'pushedAt': packed['activity'][0][1]})
            self.assertIsNone(fallback[1]['activity'])
            del packed['created']
            (Path(tmp) / 'catalog-packed.json').write_text(json.dumps(packed))
            self.assertIsNone(load_packed(str(Path(tmp) / 'catalog-packed.json'))['o/new']['created_at'])

    def test_snapshot_report_lists_latest_creation_dates(self):
        packed = {'rows': [[1, 'older', 'o', 900, 0], [2, 'new', 'o', 500, 0], [3, 'unknown', 'o', 700, 0]],
                  'domains': {'0': 'Other / General'}, 'languages': {'0': 'Other'},
                  'activity': [[None, None]] * 3, 'created': [1797768000, 1797854400, None]}
        facets = {'total': 3, 'domains': [{'name': 'Other / General', 'count': 3}]}
        changelog = {'generated': '2026-12-26', 'period': None}
        harvest = {'windows_done': 2, 'windows_planned': 2, 'windows_failed': 0, 'windows_truncated': 0,
                   'unique_repositories': 3, 'universe_estimate': 3, 'backend': 'GraphQL + REST Search'}
        report = render(packed, facets, changelog, harvest)
        self.assertIn('Latest repositories by creation date', report)
        self.assertLess(report.index('[o/new]'), report.index('[o/older]'))
        self.assertIn('2026-12-21', report)
        self.assertNotIn('[o/unknown]', report)
        self.assertIn('Search backend: **GraphQL + REST Search**', report)

    def test_reconciliation_does_not_publish_private_repository(self):
        body = {'private': True, 'stargazers_count': 1000, 'name': 'repo'}
        with patch('urllib.request.urlopen', return_value=io.BytesIO(json.dumps(body).encode())):
            self.assertEqual(resolve('test-token', 'test/repo', 500, Limiter(0))['verdict'], 'blocked')

    def test_tos_block_is_a_reconciled_blocked_row(self):
        body = {'message': 'Repository access blocked', 'block': {'reason': 'tos'}}
        failure = urllib.error.HTTPError(
            'https://api.github.com/', 403, 'Forbidden', {},
            io.BytesIO(json.dumps(body).encode()))
        with patch('urllib.request.urlopen', side_effect=failure):
            self.assertEqual(resolve('test-token', 'test/repo', 500, Limiter(0))['verdict'], 'blocked')

    def test_other_forbidden_response_cannot_be_a_drop(self):
        body = {'message': 'Resource not accessible by integration'}
        failure = urllib.error.HTTPError(
            'https://api.github.com/', 403, 'Forbidden', {},
            io.BytesIO(json.dumps(body).encode()))
        with patch('urllib.request.urlopen', side_effect=failure):
            self.assertEqual(resolve('test-token', 'test/repo', 500, Limiter(0))['verdict'], 'error')

    def test_auth_error_cannot_be_a_drop(self):
        failure = urllib.error.HTTPError('https://api.github.com/', 401, 'Unauthorized', {}, None)
        with patch('urllib.request.urlopen', side_effect=failure):
            self.assertEqual(resolve('test-token', 'test/repo', 500, Limiter(0))['verdict'], 'error')
