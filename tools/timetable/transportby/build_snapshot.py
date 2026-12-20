"""Normalize captured Transport BY schedules without inventing trips or stop times.

Day records are keyed by provider route/direction/platform occurrence. Raw trip IDs
are not repurposed across stops. Actual per-platform events survive source route
variants and independently encoded IsDirect flags. No holiday rewrite is applied.
"""
from __future__ import annotations
import argparse
import gzip
import hashlib
import json
from pathlib import Path
from capture_audit import rows, validate_route, validate_schedule_group
from historical_fallback import HistoricalDay, Identity, resolve_day


def json_bytes(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()


def build(capture: Path, collected_at: str, history=(), *, enforce_source_availability=True):
    expected=json.loads((capture/'EXPECTED-ROUTE-PLATFORMS.json').read_text())
    logs=[json.loads(line) for line in (capture/'request-log.jsonl').read_text().splitlines() if line.strip()]
    attempts={row['name']:row for row in logs}
    metadata={}
    for file in sorted((capture/'responses').glob('route-*.json.gz')):
        record=rows(gzip.decompress(file.read_bytes()))
        assert len(record)==1
        record=record[0]
        rid=str(record['Route']['RouteId'])
        validate_route(record,rid)
        metadata[rid]=record
    assert set(metadata)=={rid for values in expected.values() for rid in values}
    groups={}
    for sid,rids in expected.items():
        bulk=capture/'responses'/f'schedule-{sid}.json.gz'
        if bulk.exists():
            for group in rows(gzip.decompress(bulk.read_bytes())):
                rid,_=validate_schedule_group(group,sid)
                if rid in rids:
                    assert (rid,sid) not in groups
                    groups[(rid,sid)]=(group,attempts.get('schedule-'+sid,{}))
        for rid in rids:
            pair=capture/'responses'/f'pair-{rid}-{sid}.json.gz'
            if (rid,sid) not in groups and pair.exists():
                records=rows(gzip.decompress(pair.read_bytes()))
                assert len(records)==1
                actual,_=validate_schedule_group(records[0],sid)
                assert actual==rid
                groups[(rid,sid)]=(records[0],attempts.get('pair-'+rid+'-'+sid,{}))
    for sid,rids in expected.items():
        for rid in rids:
            if (rid,sid) not in groups and 'pair-'+rid+'-'+sid not in attempts:
                raise ValueError('unattempted route/platform: '+rid+'/'+sid)
    if enforce_source_availability and len(groups)*100 < sum(map(len,expected.values()))*95:
        raise ValueError('source availability below 95%; preserve prior snapshot')
    geo={}
    routes=[]
    counts={'source':0,'estimated':0,'unavailable':0,'sourceFlagDisagreements':0,'ambiguousEvents':0,'tripAnchoredEvents':0}
    for rid,record in sorted(metadata.items()):
        info=record['Route']
        mode='trolleybus' if info['Type']==1 else 'bus'
        sequences={d:[str(s['StopId'])for s in record[d]]for d in ('StopsA','StopsB')}
        dirs={d:[]for d in sequences}
        for d in sequences:
            for n,stop in enumerate(record[d],1):
                sid=str(stop['StopId'])
                point={'order':n,'stopId':int(sid),'stopName':stop['StopName'],'timeDistance':0,
                       'lat':stop['Point']['Latitude'],'lon':stop['Point']['Longitude']}
                dirs[d].append(point)
                geo.setdefault(sid,{'id':int(sid),'name':stop['StopName'],'lat':point['lat'],'lon':point['lon'],
                                    'desc':stop.get('Address','')})
        assigned={d:{str(i):{str(day):[]for day in range(1,8)}for i in range(1,len(dirs[d])+1)}for d in dirs}
        ambiguous=set()
        anchors={}
        pending=[]
        def trip_key(event):
            return (str(event['TripId']),event['Days'],str(event['StopIdFirst']),str(event['StopIdLast']))
        def assign_event(d, order, event):
            if d!=('StopsB' if event['IsDirect'] else 'StopsA'):
                counts['sourceFlagDisagreements']+=1
            assigned[d][order][event['Days']].append(event)
        for sid in set(sequences['StopsA']+sequences['StopsB']):
            pair=groups.get((rid,sid))
            if pair is None:continue
            for event in pair[0]['Items']:
                last=str(event['StopIdLast']);first=str(event['StopIdFirst'])
                candidates=[]
                for d,seq in sequences.items():
                    indices=[i for i,value in enumerate(seq) if value==sid]
                    if len(indices)!=1:continue
                    at=indices[0]
                    candidates.append((d,str(at+1)))
                if len(candidates)>1 and sequences['StopsA']==sequences['StopsB']:
                    # Upstream can return the very same ordered physical sequence
                    # twice for a loop route. Its own direction flag is the only
                    # remaining distinction, not evidence for another platform.
                    flagged='StopsB'if event['IsDirect']else'StopsA'
                    candidates=[(d,i)for d,i in candidates if d==flagged]
                if len(candidates)>1:
                    forward=[(d,i)for d,i in candidates if last in sequences[d]
                             and sequences[d].index(last)>=int(i)-1]
                    if forward:candidates=forward
                if len(candidates)>1 and event['Arrivals']:
                    terminals=[(d,i)for d,i in candidates if int(i)==len(sequences[d]) and sid==last]
                    if len(terminals)==1:candidates=terminals
                if len(candidates)>1 and not event['Arrivals']:
                    origins=[(d,i)for d,i in candidates if int(i)==1 and sid==first]
                    if len(origins)==1:candidates=origins
                if len(candidates)>1:
                    bounded=[(d,i)for d,i in candidates if first in sequences[d]
                             and sequences[d].index(first)<=int(i)-1]
                    if len(bounded)==1:candidates=bounded
                if len(candidates)!=1:
                    pending.append((sid,event,candidates))
                    continue
                d,order=candidates[0]
                anchors.setdefault(trip_key(event),set()).add(d)
                assign_event(d,order,event)
        # Only an actual matching provider TripId/day/endpoints can disambiguate
        # a platform shared by the two route sequences. No neighboring times,
        # interpolation, or guessed trip IDs are introduced.
        for sid,event,candidates in pending:
            directions_seen=anchors.get(trip_key(event),set())
            anchored=[(d,order)for d,order in candidates if d in directions_seen]
            if len(directions_seen)==1 and len(anchored)==1:
                d,order=anchored[0]
                assign_event(d,order,event)
                counts['tripAnchoredEvents']+=1
            else:
                counts['ambiguousEvents']+=1
                for d,seq in sequences.items():
                    for i,value in enumerate(seq,1):
                        if value==sid:ambiguous.add((d,str(i),event['Days']))
        directions=[]
        for d,points in dirs.items():
            days={}
            occurrence={}
            for p in points:
                sid=str(p['stopId']);order=str(p['order'])
                occurrence[sid]=occurrence.get(sid,0)+1
                identity=Identity('transportby',rid,mode,d,sid,occurrence[sid])
                day_records={}
                pair=groups.get((rid,sid))
                for day in range(1,8):
                    ds=str(day)
                    base={'state':'unavailable','times':None,'reason':'no_valid_source_response',
                          'originalObservedAt':None,'sourceDataDate':None,'destinations':None,'arrivalOnly':False}
                    if pair is not None and (d,order,ds) not in ambiguous:
                        events=assigned[d][order][ds]
                        destinations={}
                        for e in events:
                            destinations.setdefault(str(e['StopIdLast']),set()).add(int(e['Hour'])*60+int(e['Minutes']))
                        base.update(state='source',times=sorted({v for values in destinations.values() for v in values}),
                                    reason=None,originalObservedAt=pair[1].get('audit_machine_observed_at'),
                                    destinations={k:sorted(values)for k,values in sorted(destinations.items())},
                                    arrivalOnly=bool(events) and all(e['Arrivals']for e in events))
                    elif pair is not None:
                        base['reason']='ambiguous_source_direction'
                    else:
                        failed=attempts.get('pair-'+rid+'-'+sid,{})
                        if failed.get('status')==500:
                            resolved=resolve_day(identity=identity,day=day,service_class='weekday'if day<=5 else'weekend_holiday',
                                                 http_status=500,source_times=None,history=history,checked_at=collected_at)
                            base.update(state='estimated'if resolved['estimated']else'unavailable',times=resolved['times'],
                                        reason=resolved.get('reason'),originalObservedAt=resolved.get('original_observed_at'),
                                        originalSource=resolved.get('original_source'),sourceDataDate=resolved.get('source_data_date'),
                                        inferredAt=resolved.get('estimated_at'),historicalDay=resolved.get('historical_day_used'),originalDay=resolved.get('original_day'),
                                        serviceClass=resolved.get('service_class'),historyWasEstimated=resolved.get('history_was_already_estimated',False))
                    counts[base['state']]+=1
                    day_records[ds]=base
                days[order]=day_records
            title=' — '.join([points[0]['stopName'],points[-1]['stopName']])if points else''
            directions.append({'title':title,'providerDirection':d,'points':points,'trips':[],'days':days})
        number=str(info['Number'])
        routes.append({'id':'tb_'+rid,'providerRouteId':rid,'number':number,
                       'type':1 if info['Type']==1 else(3 if len(number)==3 and number.isdigit() else 0),
                       'directions':directions})
    snapshot={'schemaVersion':1,'provider':'transportby','collectedAt':collected_at,'sourceDataDate':None,
              'calendar':{'kind':'source_week_pattern','validFrom':None,'validUntil':None},
              'routes':routes,'geoStops':[geo[sid]for sid in sorted(geo,key=int)],
              'coverage':{'routeCount':len(routes),'platformCount':len(geo),
                          'expectedRoutePlatformPairs':sum(map(len,expected.values())),
                          'sourceRoutePlatformPairs':len(groups),'dayStates':counts,
                          'allExpectedRecordsAccountedFor':True}}
    snapshot['snapshotId']=hashlib.sha256(json_bytes(snapshot)).hexdigest()
    return snapshot


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--capture',type=Path,required=True)
    p.add_argument('--collected-at',required=True);p.add_argument('--history',type=Path)
    p.add_argument('--output',type=Path,required=True);a=p.parse_args()
    history=[]
    if a.history:
        h=json.loads(a.history.read_text());assert h['schema_version']==1
        history=[HistoricalDay.from_dict(v)for v in h['days']]
    result=build(a.capture,a.collected_at,history)
    a.output.write_bytes(json_bytes(result)+b'\n')
    print(json.dumps({'snapshotId':result['snapshotId'],'bytes':a.output.stat().st_size,'coverage':result['coverage']},ensure_ascii=False,indent=2))
