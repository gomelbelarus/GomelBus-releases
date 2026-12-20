"""Entire capture entry point, mocked transport: never makes network requests."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import capture_audit as audit

CHECK = '2026-12-01T00:00:00+03:00'


def group(rid, items=None):
    return {'Id': {'StopId': '100', 'RouteId': rid}, 'Items': items or []}


def historical(direction='StopsA', occurrence=1, day=1, times=(360,)):
    return {'identity': {'provider': 'transportby', 'route_id': '1', 'mode': 'bus',
                         'direction': direction, 'stop_id': '100', 'occurrence': occurrence},
            'day': day, 'service_class': 'weekday' if day <= 5 else 'weekend_holiday',
            'times': list(times), 'original_observed_at': CHECK, 'original_source': 'transportby'}


class HistoryCaptureIntegrationTests(unittest.TestCase):
    def run_capture(self, *, pair_status=500, bulk_status=200, histories=None,
                    opt_in=True, bulk_has_target=False, repeated=False):
        catalog = [{'RouteId': str(rid), 'Type': 0, 'RouteCategory': 1} for rid in (1, 2)]
        stop = {'StopId': '100', 'Point': {'Latitude': 52.42, 'Longitude': 31.0}}
        routes = {str(rid): {'Route': cat, 'StopsA': [stop] * (2 if repeated and rid == 1 else 1),
                             'StopsB': []} for rid, cat in zip((1, 2), catalog)}
        calls = []

        def get(capture, name, endpoint, payload, force=False):
            calls.append((endpoint, payload))
            capture.requests += 1
            if endpoint == 'GetRectangleRoutes':
                result = catalog
            elif endpoint == 'GetRouteStops':
                result = [routes[payload['RouteId']]]
            elif endpoint == 'GetStopSchedule':
                if bulk_status != 200:
                    raise audit.SourceHttpError(bulk_status)
                result = [group('2')] + ([group('1')] if bulk_has_target else [])
            elif endpoint == 'GetSchedule':
                if payload['RouteId'] == '1' and pair_status != 200:
                    raise audit.SourceHttpError(pair_status)
                result = [group(payload['RouteId'])]
            else:
                raise AssertionError(endpoint)
            return b'\n'.join(json.dumps({'result': x}).encode() for x in result)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            history_file = root / 'history.json'
            history_file.write_text(json.dumps({'schema_version': 1, 'days': histories if histories is not None
                else [historical(day=1), historical(day=6)]}))
            argv = ['capture_audit.py', '--output', tmp]
            if opt_in:
                argv += ['--history', str(history_file)]
            error = None
            with patch('sys.argv', argv), patch.object(audit.Capture, 'get', get), contextlib.redirect_stdout(io.StringIO()):
                try:
                    audit.main()
                except audit.SourceHttpError as caught:
                    error = caught
            manifest = json.loads((root / 'CAPTURE-MANIFEST.json').read_text())
            recovery = root / 'HISTORY-RECOVERY.jsonl'
            records = [json.loads(line) for line in recovery.read_text().splitlines()] if recovery.exists() else []
            return manifest, records, calls, error

    def test_exact_500_reconstructs_seven_days_without_claiming_release_ready(self):
        m, r, calls, error = self.run_capture()
        self.assertIsNone(error)
        self.assertEqual(7, len(r))
        self.assertEqual(1, m['recovered_route_platform_pairs'])
        self.assertTrue(m['schedule_capture_complete_relative_to_catalog'])
        self.assertFalse(m['all_captured_times_source_verified'])
        self.assertFalse(m['safe_to_publish'])
        self.assertTrue(all(x['estimated'] for x in r))
        self.assertEqual(1, sum(ep == 'GetSchedule' for ep, _ in calls))

    def test_bulk_500_checks_exact_pairs_before_reconstructing(self):
        m, r, calls, error = self.run_capture(bulk_status=500)
        self.assertIsNone(error)
        self.assertEqual(2, sum(ep == 'GetSchedule' for ep, _ in calls))
        self.assertEqual(7, len(r))
        self.assertTrue(m['schedule_capture_complete_relative_to_catalog'])

    def test_successful_empty_exact_response_never_replaced(self):
        m, r, _, error = self.run_capture(pair_status=200)
        self.assertIsNone(error)
        self.assertEqual([], r)
        self.assertEqual(0, m['estimated_day_records'])
        self.assertTrue(m['schedule_capture_complete_relative_to_catalog'])
        self.assertIn({'route_id': '1', 'stop_id': '100'}, m['empty_expected_groups'])

    def test_successful_empty_bulk_group_never_replaced_or_requeried(self):
        m, r, calls, _ = self.run_capture(bulk_has_target=True)
        self.assertEqual([], r)
        self.assertFalse(any(ep == 'GetSchedule' for ep, _ in calls))
        self.assertTrue(m['schedule_capture_complete_relative_to_catalog'])

    def test_no_history_keeps_pair_unknown(self):
        m, r, _, _ = self.run_capture(histories=[])
        self.assertEqual(7, len(r))
        self.assertTrue(all(x['times'] is None for x in r))
        self.assertFalse(m['schedule_capture_complete_relative_to_catalog'])
        self.assertFalse(m['all_expected_groups_current_source_verified'])

    def test_partial_history_never_counts_pair_as_recovered(self):
        m, r, _, _ = self.run_capture(histories=[historical()])
        self.assertEqual(5, sum(x['estimated'] for x in r))
        self.assertFalse(m['all_captured_times_source_verified'])
        self.assertEqual(0, m['recovered_route_platform_pairs'])
        self.assertEqual(1, m['missing_group_count'])

    def test_distinct_occurrences_do_not_share_history(self):
        m, r, _, _ = self.run_capture(repeated=True)
        self.assertEqual(14, len(r))
        self.assertEqual(0, m['recovered_route_platform_pairs'])
        self.assertTrue(all(x['times'] is None for x in r if x['identity']['occurrence'] == 2))

    def test_missing_bulk_group_without_optin_does_not_trigger_pair_checks(self):
        m, r, calls, _ = self.run_capture(opt_in=False)
        self.assertFalse(any(ep == 'GetSchedule' for ep, _ in calls))
        self.assertEqual([], r)
        self.assertEqual(1, m['missing_group_count'])

    def test_non500_error_stops_without_using_history(self):
        for status in (403, 429, 503):
            with self.subTest(status=status):
                m, r, _, error = self.run_capture(pair_status=status)
                self.assertEqual(status, error.status)
                self.assertFalse(m['safe_to_publish'])
                self.assertEqual([], r)

    def test_bulk_500_without_optin_stops(self):
        m, r, _, error = self.run_capture(bulk_status=500, opt_in=False)
        self.assertEqual(500, error.status)
        self.assertEqual([], r)
        self.assertFalse(m['safe_to_publish'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
