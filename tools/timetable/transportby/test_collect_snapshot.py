import gzip
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import collect_snapshot as collector
from capture_audit import SourceHttpError
from publish_snapshot import validate


class FakeCapture:
    error=None
    changed=False
    def __init__(self,root,interval,max_requests):
        self.root=root;self.requests=0;self.max_requests=max_requests
        (root/'responses').mkdir()
    def get(self,name,endpoint,payload):
        self.requests+=1
        if self.error and endpoint=='GetStopSchedule':raise SourceHttpError(self.error)
        route={'RouteId':'1','Type':0,'Number':'1','RouteCategory':1}
        point=lambda sid:{'StopId':sid,'StopName':sid,'Point':{'Latitude':52.4,'Longitude':31.0}}
        if endpoint=='GetRectangleRoutes':
            result=[{**route,'Number':'changed'}if self.changed and name=='catalog-after'else route]
        elif endpoint=='GetRouteStops':result=[{'Route':route,'StopsA':[point('10'),point('11')],'StopsB':[point('12'),point('13')]}]
        elif endpoint=='GetStopSchedule':
            sid=payload['StopId'];direct=sid in ('12','13');first='12'if direct else'10';last='13'if direct else'11'
            result=[{'Id':{'StopId':sid,'RouteId':'1'},'Items':[{'StopId':sid,'Days':str(day),'Hour':'06','Minutes':'15',
                'TripId':str(day)+'123','StopIdFirst':first,'StopIdLast':last,'IsDirect':direct,'Arrivals':sid==last}for day in range(1,8)]}]
        else:raise AssertionError(endpoint)
        raw=b'\n'.join(json.dumps(value).encode()for value in result)
        (self.root/'responses'/(name+'.json.gz')).write_bytes(gzip.compress(raw))
        with (self.root/'request-log.jsonl').open('a')as log:
            log.write(json.dumps({'name':name,'status':200,'audit_machine_observed_at':'2026-12-01T10:00:00+03:00'})+'\n')
        return raw


class CollectorTests(unittest.TestCase):
    def setUp(self):FakeCapture.error=None;FakeCapture.changed=False
    def test_bounded_collect_produces_valid_prepared_gzip_not_raw_publication(self):
        with tempfile.TemporaryDirectory()as tmp,patch.object(collector,'Capture',FakeCapture):
            root=Path(tmp);status=collector.collect(root)
            snapshot=collector.read_previous(root/'transportby-v1.json.gz')
            validate(snapshot,status)
            self.assertEqual(7,status['networkRequests'])
            self.assertEqual(28,status['coverage']['dayStates']['source'])
            self.assertFalse(status['calendarValidityVerified'])
            self.assertFalse(status['sourceWindowIsAtomic'])
    def test_access_rejection_stops_without_new_prepared_feed(self):
        FakeCapture.error=403
        with tempfile.TemporaryDirectory()as tmp,patch.object(collector,'Capture',FakeCapture):
            root=Path(tmp)
            with self.assertRaises(SourceHttpError):collector.collect(root)
            self.assertFalse((root/'transportby-v1.json.gz').exists())
    def test_changed_inventory_stops_without_new_prepared_feed(self):
        FakeCapture.changed=True
        with tempfile.TemporaryDirectory()as tmp,patch.object(collector,'Capture',FakeCapture):
            root=Path(tmp)
            with self.assertRaises(ValueError):collector.collect(root)
            self.assertFalse((root/'transportby-v1.json.gz').exists())
    def test_estimate_reuse_preserves_its_original_observation(self):
        snapshot={'schemaVersion':1,'provider':'transportby','routes':[{'providerRouteId':'1','type':0,'directions':[
            {'providerDirection':'StopsA','points':[{'order':1,'stopId':10}],'days':{'1':{'1':{
                'state':'estimated','times':[360],'reason':'http_500','originalObservedAt':'2026-12-01T10:00:00+03:00',
                'originalSource':'test-old','originalDay':2,'serviceClass':'weekday','inferredAt':'2026-12-05T10:00:00+03:00'}}}}]}]}
        rows=collector.history_from_snapshot(snapshot)
        self.assertEqual(1,len(rows));row=rows[0]
        self.assertEqual('2026-12-01T10:00:00+03:00',row.original_observed_at)
        self.assertEqual(2,row.original_day)
        self.assertTrue(row.was_estimated)
    def test_reusing_nonempty_capture_directory_is_not_implicit(self):
        with tempfile.TemporaryDirectory()as tmp:
            root=Path(tmp);(root/'old').write_text('old')
            with self.assertRaises(ValueError):collector.collect(root)


if __name__=='__main__':unittest.main(verbosity=2)
