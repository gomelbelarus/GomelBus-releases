import gzip
import json
from pathlib import Path
import tempfile
import unittest
from build_snapshot import build
from historical_fallback import HistoricalDay, Identity

CHECK='2026-12-06T12:00:00+03:00'


class SnapshotBuilderTests(unittest.TestCase):
    def fixture(self, root, *, status=200, direct=False, shared=False, empty=False, arrivals=False):
        (root/'responses').mkdir()
        stop=lambda sid:{'StopId':sid,'StopName':'Stop '+sid,'Point':{'Latitude':52.4,'Longitude':31.0}}
        route={'Route':{'RouteId':'1','Type':0,'Number':'1'},'StopsA':[stop('10'),stop('11')],
               'StopsB':[stop('11' if shared else '12'),stop('10' if shared else '13')]}
        expected={sid:['1']for sid in {'10','11','12','13'} if any(s['StopId']==sid for d in ('StopsA','StopsB')for s in route[d])}
        (root/'EXPECTED-ROUTE-PLATFORMS.json').write_text(json.dumps(expected))
        (root/'responses/route-1.json.gz').write_bytes(gzip.compress(json.dumps(route).encode()))
        logs=[]
        for sid in expected:
            item={'StopId':sid,'Days':'1','Hour':'06','Minutes':'15','TripId':'12345',
                  'StopIdFirst':'10','StopIdLast':'11','IsDirect':direct,'Arrivals':arrivals}
            if sid in ('12','13'):
                item.update(StopIdFirst='12',StopIdLast='13',IsDirect=False)
            if status==200:
                group={'Id':{'RouteId':'1','StopId':sid},'Items':[] if empty else [item]}
                (root/'responses'/('schedule-'+sid+'.json.gz')).write_bytes(gzip.compress(json.dumps(group).encode()))
                logs.append({'name':'schedule-'+sid,'status':200,'audit_machine_observed_at':'2026-12-01T10:00:00+03:00'})
            else:
                logs.append({'name':'pair-1-'+sid,'status':status,'audit_machine_observed_at':CHECK})
        (root/'request-log.jsonl').write_text(''.join(json.dumps(x)+'\n'for x in logs))

    def test_original_service_day_pattern_is_not_rewritten(self):
        with tempfile.TemporaryDirectory()as tmp:
            p=Path(tmp);self.fixture(p)
            r=build(p,CHECK)
            days=r['routes'][0]['directions'][0]['days']['1']
            self.assertEqual([375],days['1']['times'])
            self.assertEqual([],days['6']['times'])
            self.assertEqual('source',days['6']['state'])
            self.assertIsNone(r['sourceDataDate'])

    def test_platform_identity_overrides_inconsistent_direction_flag(self):
        with tempfile.TemporaryDirectory()as tmp:
            p=Path(tmp);self.fixture(p,direct=True)
            r=build(p,CHECK)
            self.assertEqual([375],r['routes'][0]['directions'][0]['days']['1']['1']['times'])
            self.assertGreater(r['coverage']['dayStates']['sourceFlagDisagreements'],0)

    def test_shared_platform_arrival_belongs_to_destination_direction(self):
        with tempfile.TemporaryDirectory()as tmp:
            p=Path(tmp);self.fixture(p,shared=True,arrivals=True)
            r=build(p,CHECK)
            self.assertEqual([375],r['routes'][0]['directions'][0]['days']['2']['1']['times'])
            self.assertEqual([],r['routes'][0]['directions'][1]['days']['1']['1']['times'])

    def test_only_matching_identity_gets_http500_history(self):
        with tempfile.TemporaryDirectory()as tmp:
            p=Path(tmp);self.fixture(p,status=500)
            h=HistoricalDay(Identity('transportby','1','bus','StopsA','10'),1,'weekday',(400,),
                            '2026-12-01T00:00:00+03:00','test-history')
            r=build(p,CHECK,[h],enforce_source_availability=False);d=r['routes'][0]['directions'][0]['days']
            self.assertEqual('estimated',d['1']['1']['state'])
            self.assertEqual([400],d['1']['1']['times'])
            self.assertEqual(h.original_observed_at,d['1']['1']['originalObservedAt'])
            self.assertEqual('unavailable',d['2']['1']['state'])
            self.assertIsNone(d['2']['1']['times'])
            self.assertEqual('unavailable',d['1']['6']['state'])

    def test_503_is_never_reconstructed(self):
        with tempfile.TemporaryDirectory()as tmp:
            p=Path(tmp);self.fixture(p,status=503)
            h=HistoricalDay(Identity('transportby','1','bus','StopsA','10'),1,'weekday',(400,),
                            '2026-12-01T00:00:00+03:00','test-history')
            r=build(p,CHECK,[h],enforce_source_availability=False)
            self.assertEqual(0,r['coverage']['dayStates']['estimated'])

    def test_successful_empty_group_is_preserved_for_all_days(self):
        with tempfile.TemporaryDirectory()as tmp:
            p=Path(tmp);self.fixture(p,empty=True)
            r=build(p,CHECK)
            self.assertEqual(28,r['coverage']['dayStates']['source'])
            self.assertEqual(0,r['coverage']['dayStates']['estimated'])
            self.assertEqual(0,r['coverage']['dayStates']['unavailable'])

    def test_total_source_outage_cannot_replace_prepared_snapshot(self):
        with tempfile.TemporaryDirectory()as tmp:
            p=Path(tmp);self.fixture(p,status=500)
            with self.assertRaises(ValueError):build(p,CHECK)

    def test_unattempted_pair_prevents_complete_snapshot_claim(self):
        with tempfile.TemporaryDirectory()as tmp:
            p=Path(tmp);self.fixture(p)
            (p/'responses/schedule-10.json.gz').unlink()
            with self.assertRaises(ValueError):build(p,CHECK)

    def test_identical_loop_sequences_use_provider_flag_not_empty_assumptions(self):
        with tempfile.TemporaryDirectory()as tmp:
            p=Path(tmp);self.fixture(p)
            file=p/'responses/route-1.json.gz'
            route=json.loads(gzip.decompress(file.read_bytes()))
            route['StopsB']=route['StopsA']
            file.write_bytes(gzip.compress(json.dumps(route).encode()))
            (p/'EXPECTED-ROUTE-PLATFORMS.json').write_text(json.dumps({'10':['1'],'11':['1']}))
            r=build(p,CHECK)
            self.assertEqual(0,r['coverage']['dayStates']['ambiguousEvents'])
            self.assertEqual([375],r['routes'][0]['directions'][0]['days']['1']['1']['times'])
            self.assertEqual([],r['routes'][0]['directions'][1]['days']['1']['1']['times'])

    def test_snapshot_identity_is_repeatable_for_identical_inputs(self):
        with tempfile.TemporaryDirectory()as tmp:
            p=Path(tmp);self.fixture(p)
            self.assertEqual(build(p,CHECK)['snapshotId'],build(p,CHECK)['snapshotId'])


if __name__=='__main__':unittest.main(verbosity=2)
