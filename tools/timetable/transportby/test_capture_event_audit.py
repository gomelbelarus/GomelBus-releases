import gzip
import json
from pathlib import Path
import tempfile
import unittest
from audit_capture_events import audit


class EventAuditTests(unittest.TestCase):
    def fixture(self, root, *, direction=False, arrivals=False, first='10', last='11', hour='25', duplicate=False):
        dest=root/'responses'
        dest.mkdir()
        stop=lambda sid:{'StopId':sid,'Point':{'Latitude':52.4,'Longitude':31.0}}
        route={'Route':{'RouteId':'1'},'StopsA':[stop('10'),stop('11')],'StopsB':[stop('12'),stop('13')]}
        (dest/'route-1.json.gz').write_bytes(gzip.compress(json.dumps(route).encode()))
        item={'Days':'1','Hour':hour,'Minutes':'12','IsDirect':direction,
              'StopIdFirst':first,'StopIdLast':last,'TripId':'12345','StopId':'10','Arrivals':arrivals}
        items=[item]
        if duplicate:items.append({**item,'Minutes':'13'})
        group={'Id':{'RouteId':'1','StopId':'10'},'Items':items}
        (dest/'schedule-10.json.gz').write_bytes(gzip.compress(json.dumps(group).encode()))

    def test_absent_response_files_are_not_counted_as_empty(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);self.fixture(root)
            r=audit(root)
            self.assertEqual(3,r['unavailable_platform_count'])
            self.assertEqual(0,r['missing_route_platform_count'])
            self.assertEqual(1,r['observed_expected_route_platform_pairs'])

    def test_extended_hour_is_counted_without_wrapping(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);self.fixture(root)
            self.assertEqual(1,audit(root)['counts']['explicit_after_midnight_minutes'])

    def test_departure_direction_assumption_mismatch_is_reported(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);self.fixture(root,direction=True)
            r=audit(root)
            self.assertEqual(1,r['event_issue_counts']['platform_absent_from_indicated_direction'])
            self.assertFalse(r['release_ready'])

    def test_arrival_event_at_non_destination_is_reported(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);self.fixture(root,arrivals=True)
            self.assertEqual(1,audit(root)['event_issue_counts']['arrival_flag_not_at_trip_destination'])

    def test_same_trip_day_point_conflicting_times_are_reported(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);self.fixture(root,duplicate=True)
            self.assertEqual(1,audit(root)['event_issue_counts']['same_trip_day_platform_has_conflicting_times'])


if __name__=='__main__':
    unittest.main(verbosity=2)
