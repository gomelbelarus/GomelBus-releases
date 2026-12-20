"""Central bounded daily collection. No handset queries, retries, bypass or publishing.

Output is a prepared gzip snapshot and aggregate status. Raw responses remain local
quarantine files and must NOT be uploaded as public workflow artifacts.
"""
from __future__ import annotations
import argparse
import gzip
import io
import json
import time
from pathlib import Path
from urllib.error import URLError
from capture_audit import Capture, AuditError, SourceHttpError, RECTANGLE, rows, unique, is_city_route, validate_route, validate_schedule_group, utcnow
from build_snapshot import build, json_bytes
from historical_fallback import HistoricalDay, Identity


def history_from_snapshot(snapshot):
    if snapshot.get('schemaVersion')!=1 or snapshot.get('provider')!='transportby':raise ValueError('wrong previous snapshot')
    result=[]
    for route in snapshot['routes']:
        mode='trolleybus'if route['type']==1 else'bus'
        for direction in route['directions']:
            occurrences={}
            for point in direction['points']:
                sid=str(point['stopId']);occurrences[sid]=occurrences.get(sid,0)+1
                identity=Identity('transportby',route['providerRouteId'],mode,direction['providerDirection'],sid,occurrences[sid])
                for day,record in direction['days'][str(point['order'])].items():
                    if record['state']not in ('source','estimated') or record['times']is None or not record.get('originalObservedAt'):continue
                    cls=record.get('serviceClass')or('weekday'if int(day)<=5 else'weekend_holiday')
                    source=record.get('originalSource')or'transportby; weekday/weekend class assumed from source day number'
                    result.append(HistoricalDay(identity,int(day),cls,tuple(record['times']),record['originalObservedAt'],source,
                        source_data_date=record.get('sourceDataDate'),was_estimated=record['state']=='estimated',
                        original_day=record.get('originalDay',int(day)),estimated_at=record.get('inferredAt')))
    return result


def read_previous(path):
    if path.stat().st_size>4_000_000:raise ValueError('oversized compressed history')
    with gzip.GzipFile(fileobj=io.BytesIO(path.read_bytes()))as stream:
        raw=stream.read(32_000_001)
    if len(raw)>32_000_000:raise ValueError('oversized uncompressed history')
    return json.loads(raw)


def collect(root, previous=None):
    if root.exists() and any(root.iterdir()):raise ValueError('new capture directory required; no implicit stale/error reuse')
    root.mkdir(parents=True,exist_ok=True)
    capture=Capture(root,1.6,1300)
    started=time.monotonic()
    history=history_from_snapshot(previous)if previous else[]
    def fetch(name,endpoint,payload,allow_unavailable=False):
        if time.monotonic()-started>40*60:raise AuditError('collection time budget exhausted')
        try:return rows(capture.get(name,endpoint,payload))
        except SourceHttpError as error:
            if not allow_unavailable or error.status in (401,403,429):raise
        except (AuditError,ValueError,UnicodeError,URLError,TimeoutError):
            if not allow_unavailable or capture.requests>=capture.max_requests:raise
        return None
    before=unique(fetch('catalog-before','GetRectangleRoutes',RECTANGLE),'RouteId')
    routes={rid:r for rid,r in before.items()if is_city_route(r)}
    if not routes:raise AuditError('empty source inventory')
    if previous and len(routes)*100<len(previous['routes'])*80:raise AuditError('route inventory regression; preserve prior snapshot')
    expected={}
    for rid in sorted(routes):
        records=fetch('route-'+rid,'GetRouteStops',{'RouteId':rid})
        if len(records)!=1:raise AuditError('invalid metadata response count')
        platforms=validate_route(records[0],rid)
        if not platforms:raise AuditError('empty route metadata')
        for sid in platforms:expected.setdefault(sid,set()).add(rid)
    (root/'EXPECTED-ROUTE-PLATFORMS.json').write_text(json.dumps({s:sorted(r)for s,r in expected.items()}))
    for index,(sid,rids)in enumerate(sorted(expected.items()),1):
        groups=fetch('schedule-'+sid,'GetStopSchedule',{'StopId':sid,'Types':[0,1]},True)
        found=set()
        if groups is not None:
            for group in groups:
                rid,_=validate_schedule_group(group,sid)
                if rid in found:raise AuditError('duplicate route group')
                found.add(rid)
        for rid in sorted(rids-found):
            individual=fetch('pair-'+rid+'-'+sid,'GetSchedule',{'StopId':sid,'RouteId':rid},True)
            if individual is not None:
                if len(individual)!=1:raise AuditError('invalid individual response count')
                actual,_=validate_schedule_group(individual[0],sid)
                if actual!=rid:raise AuditError('individual identity mismatch')
        if index%100==0:print('CHECKED_PLATFORMS',index,'OF',len(expected),flush=True)
    after=unique(fetch('catalog-after','GetRectangleRoutes',RECTANGLE),'RouteId')
    if before!=after:raise AuditError('source inventory changed during collection')
    snapshot=build(root,utcnow(),history)
    states=snapshot['coverage']['dayStates']
    if states['unavailable']*100>sum(states[key]for key in ('source','estimated','unavailable'))*5:
        raise AuditError('too many unavailable days; preserve prior snapshot')
    raw=json_bytes(snapshot)+b'\n'
    (root/'transportby-v1.json.gz').write_bytes(gzip.compress(raw,mtime=0))
    status={'schemaVersion':1,'provider':'transportby','snapshotId':snapshot['snapshotId'],'collectedAt':snapshot['collectedAt'],
            'sourceDataDate':None,'calendarValidityVerified':False,'coverage':snapshot['coverage'],
            'networkRequests':capture.requests,'sourceWindowIsAtomic':False,'automaticRetries':False,
            'minimumRequestIntervalSeconds':1.6}
    (root/'status.json').write_text(json.dumps(status,ensure_ascii=False,indent=2)+'\n')
    return status


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--output',type=Path,required=True);p.add_argument('--previous',type=Path)
    args=p.parse_args();previous=read_previous(args.previous)if args.previous else None
    print(json.dumps(collect(args.output,previous),ensure_ascii=False,indent=2))
