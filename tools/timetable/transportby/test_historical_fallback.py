import unittest
from dataclasses import replace
from historical_fallback import (
    FallbackError, HistoricalDay, Identity, resolve_day, snapshot_quality,
)

KEY = Identity('transportby', '4605964', 'bus', 'StopsB', '10288140')
CHECK = '2026-12-06T12:00:00+03:00'


def history(day=1, cls='weekday', times=(360, 420), observed='2026-12-01T10:00:00+03:00', **extra):
    return HistoricalDay(KEY, day, cls, times, observed, 'transportby', **extra)


def resolve(rows=(), day=1, cls='weekday', status=500, current=None, key=KEY):
    return resolve_day(identity=key, day=day, service_class=cls, http_status=status,
                       source_times=current, history=rows, checked_at=CHECK)


class HistoricalFallbackTests(unittest.TestCase):
    def test_successful_current_response_wins(self):
        r = resolve([history()], status=200, current=[500])
        self.assertEqual([500], r['times'])
        self.assertFalse(r['estimated'])

    def test_successful_empty_response_is_not_replaced(self):
        r = resolve([history()], status=200, current=[])
        self.assertEqual([], r['times'])
        self.assertFalse(r['estimated'])

    def test_500_uses_same_day_history_and_marks_it(self):
        r = resolve([history(times=(420, 360, 420))])
        self.assertEqual([360, 420], r['times'])
        self.assertTrue(r['estimated'])
        self.assertFalse(r['current_response_verified'])
        self.assertEqual('same_day', r['selection'])

    def test_same_day_preferred_to_different_workday(self):
        r = resolve([history(1, times=(360,)), history(2, times=(420,), observed='2026-12-02T10:00:00+03:00')])
        self.assertEqual([360], r['times'])

    def test_missing_exact_day_uses_one_workday_not_union(self):
        r = resolve([history(2, times=(420,)), history(3, times=(500,))])
        self.assertEqual([420], r['times'])
        self.assertEqual('same_service_class', r['selection'])

    def test_latest_source_observation_wins_within_fallback_group(self):
        r = resolve([history(2, times=(420,)), history(3, times=(500,), observed='2026-12-03T10:00:00+03:00')])
        self.assertEqual([500], r['times'])

    def test_weekend_never_uses_workday_history(self):
        r = resolve([history()], day=6, cls='weekend_holiday')
        self.assertIsNone(r['times'])

    def test_weekday_never_uses_weekend_history(self):
        r = resolve([history(6, 'weekend_holiday')])
        self.assertIsNone(r['times'])

    def test_holiday_friday_uses_weekend_not_ordinary_friday(self):
        r = resolve([history(5, times=(400,)), history(6, 'weekend_holiday', times=(600,))],
                    day=5, cls='weekend_holiday')
        self.assertEqual([600], r['times'])
        self.assertEqual(6, r['historical_day_used'])

    def test_successful_source_response_not_reclassified_by_holiday(self):
        r = resolve([history(6, 'weekend_holiday', times=(600,))], day=5,
                    cls='weekend_holiday', status=200, current=[450])
        self.assertEqual([450], r['times'])

    def test_explicit_empty_historical_weekend_remains_estimated_empty(self):
        r = resolve([history(6, 'weekend_holiday', times=())], day=5, cls='weekend_holiday')
        self.assertEqual([], r['times'])
        self.assertTrue(r['estimated'])

    def test_missing_history_is_unknown_not_fake_empty(self):
        r = resolve()
        self.assertIsNone(r['times'])
        self.assertEqual('no_matching_history', r['reason'])

    def test_each_identity_component_is_required_for_matching(self):
        wrong = [replace(KEY, provider='gotrans'), replace(KEY, route_id='4631564'),
                 replace(KEY, mode='trolleybus'), replace(KEY, direction='StopsA'),
                 replace(KEY, stop_id='10291212'), replace(KEY, occurrence=2)]
        for key in wrong:
            with self.subTest(key=key):
                self.assertIsNone(resolve([history()], key=key)['times'])

    def test_other_errors_do_not_activate_500_policy(self):
        for status in [0, 401, 403, 404, 408, 429, 502, 503]:
            with self.subTest(status=status):
                r = resolve([history()], status=status)
                self.assertIsNone(r['times'])
                self.assertFalse(r['estimated'])

    def test_partial_error_body_is_never_used(self):
        with self.assertRaises(FallbackError):
            resolve([history()], current=[360])

    def test_malformed_success_is_not_silently_replaced(self):
        with self.assertRaises(FallbackError):
            resolve([history()], status=200, current=None)

    def test_old_source_date_not_refreshed_by_reconstruction(self):
        h = history(source_data_date='2026-11-25')
        r = resolve([h])
        self.assertEqual('2026-11-25', r['source_data_date'])
        self.assertEqual(h.original_observed_at, r['original_observed_at'])
        self.assertEqual(CHECK, r['estimated_at'])
        self.assertIsNone(r['last_successful_source_check_at'])

    def test_reused_estimate_does_not_become_fresh_source_data(self):
        h = HistoricalDay(KEY, 1, 'weekday', (360,), '2026-11-28T10:00:00+03:00', 'gotrans',
                          was_estimated=True, original_day=2,
                          estimated_at='2026-12-05T10:00:00+03:00')
        r = resolve([h])
        self.assertEqual('2026-11-28T10:00:00+03:00', r['original_observed_at'])
        self.assertEqual(2, r['original_day'])
        self.assertTrue(r['history_was_already_estimated'])

    def test_future_observations_are_not_past_history(self):
        self.assertIsNone(resolve([history(observed='2026-12-07T10:00:00+03:00')])['times'])

    def test_after_midnight_service_minutes_preserved(self):
        r = resolve([history(times=(1472,))])
        self.assertEqual([1472], r['times'])

    def test_invalid_or_missing_history_times_rejected(self):
        for values in [None, [-1], [2880], [True], ['360']]:
            with self.subTest(values=values):
                with self.assertRaises(FallbackError):
                    history(times=values)

    def test_aggregate_does_not_call_estimates_verified(self):
        quality = snapshot_quality([resolve([history()])])
        self.assertTrue(quality['all_records_available'])
        self.assertFalse(quality['all_records_current_source_verified'])
        self.assertFalse(quality['whole_pipeline_release_ready'])

    def test_aggregate_missing_record_is_not_available(self):
        self.assertFalse(snapshot_quality([resolve()])['all_records_available'])

    def test_conflicting_equal_priority_history_is_unknown_in_any_order(self):
        a, b = history(times=(360,)), history(times=(420,))
        for rows in ([a, b], [b, a]):
            with self.subTest(rows=rows):
                result = resolve(rows)
                self.assertIsNone(result['times'])
                self.assertEqual('conflicting_history', result['reason'])

    def test_equal_times_provenance_is_deterministic(self):
        a = replace(history(), original_source='a')
        b = replace(history(), original_source='b')
        self.assertEqual(resolve([a, b]), resolve([b, a]))
        self.assertEqual('a', resolve([b, a])['original_source'])

    def test_same_source_instant_different_timezones_is_deterministic(self):
        a = history(observed='2026-12-01T10:00:00+03:00')
        b = history(observed='2026-12-01T07:00:00+00:00')
        self.assertEqual(resolve([a, b]), resolve([b, a]))

    def test_unvalidated_identity_is_rejected(self):
        with self.assertRaises(FallbackError):
            replace(history(), identity={'route_id': '4605964'})

    def test_invalid_original_source_date_is_rejected(self):
        with self.assertRaises(FallbackError):
            history(source_data_date='yesterday')

    def test_unknown_calendar_class_is_rejected_instead_of_guessed(self):
        with self.assertRaises(FallbackError):
            resolve([history()], cls='unknown')

    def test_unzoned_timestamps_rejected(self):
        with self.assertRaises(FallbackError):
            history(observed='2026-12-01T10:00:00')


if __name__ == '__main__':
    unittest.main(verbosity=2)
