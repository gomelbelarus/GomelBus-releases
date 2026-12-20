"""Offline whole-capture audit. Read-only inputs; reports ambiguities, never fixes data."""
from __future__ import annotations
import argparse
import collections
import gzip
import json
from pathlib import Path
from capture_audit import rows, validate_route, validate_schedule_group


def audit(root):
    routes={}
    for file in sorted((root/'responses').glob('route-*.json.gz')):
        records=rows(gzip.decompress(file.read_bytes()))
        assert len(records)==1
        record=records[0]
        rid=str(record['Route']['RouteId'])
        validate_route(record,rid)
        routes[rid]=record
    sequences={rid:{key:[str(stop['StopId']) for stop in route[key]] for key in ('StopsA','StopsB')}
               for rid,route in routes.items()}
    expected={}
    for rid,dirs in sequences.items():
        for sid in set(dirs['StopsA']+dirs['StopsB']):expected.setdefault(sid,set()).add(rid)
    counts=collections.Counter()
    issues=collections.Counter()
    issue_examples={}
    missing=[]
    unavailable_platforms=[]
    per_route={rid:collections.Counter() for rid in routes}
    seen_groups=set()
    source_trip_times={}
    trip_day_counts=collections.defaultdict(set)

    def issue(kind,rid,sid,item):
        issues[kind]+=1
        examples=issue_examples.setdefault(kind,[])
        if len(examples)<12: examples.append({'route':rid,'platform':sid,'item':item})

    for sid,rids in sorted(expected.items()):
        path=root/'responses'/f'schedule-{sid}.json.gz'
        if not path.exists():
            unavailable_platforms.append(sid)
            continue
        groups={}
        for group in rows(gzip.decompress(path.read_bytes())):
            rid,n=validate_schedule_group(group,sid)
            if rid in groups:raise ValueError('duplicate group '+rid+'/'+sid)
            groups[rid]=group
        for rid in sorted(rids):
            group=groups.get(rid)
            if group is None:
                individual=root/'responses'/f'pair-{rid}-{sid}.json.gz'
                if individual.exists():
                    records=rows(gzip.decompress(individual.read_bytes()))
                    assert len(records)==1
                    actual,_=validate_schedule_group(records[0],sid)
                    assert actual==rid
                    group=records[0]
                    counts['individual_group_rescues']+=1
            if group is None:
                missing.append({'route':rid,'platform':sid})
                continue
            seen_groups.add((rid,sid))
            counts['groups']+=1
            if not group['Items']: counts['explicitly_empty_groups']+=1
            for item in group['Items']:
                counts['items']+=1
                per_route[rid]['items']+=1
                direction='StopsB' if item['IsDirect'] else 'StopsA'
                sequence=sequences[rid][direction]
                first,last=str(item['StopIdFirst']),str(item['StopIdLast'])
                per_route[rid][direction]+=1
                if sid not in sequence:issue('platform_absent_from_indicated_direction',rid,sid,item)
                if first not in sequence:issue('trip_origin_absent_from_indicated_direction',rid,sid,item)
                if last not in sequence:issue('trip_destination_absent_from_indicated_direction',rid,sid,item)
                if all(x in sequence for x in (sid,first,last)):
                    if not sequence.index(first)<=sequence.index(sid)<=sequence.index(last):
                        issue('platform_outside_trip_segment',rid,sid,item)
                if item['Arrivals']:
                    counts['arrival_events']+=1
                    if sid!=last: issue('arrival_flag_not_at_trip_destination',rid,sid,item)
                else:counts['departure_events']+=1
                minute=60*int(item['Hour'])+int(item['Minutes'])
                if minute>=1440: counts['explicit_after_midnight_minutes']+=1
                key=(rid,item['TripId'],item['Days'],direction,sid,item['Arrivals'])
                previous=source_trip_times.get(key)
                if previous is not None:
                    if previous!=minute:issue('same_trip_day_platform_has_conflicting_times',rid,sid,item)
                    else:counts['duplicate_same_time_events']+=1
                source_trip_times[key]=minute
                trip_day_counts[(rid,item['TripId'])].add(item['Days'])
    return {'scope':'All locally captured route-platform event records; absent response files explicitly listed',
            'route_count':len(routes),'expected_platform_count':len(expected),
            'captured_platform_count':len(expected)-len(unavailable_platforms),
            'expected_route_platform_pairs':sum(map(len,expected.values())),
            'observed_expected_route_platform_pairs':len(seen_groups),
            'unavailable_platform_count':len(unavailable_platforms),'unavailable_platforms':unavailable_platforms,
            'missing_route_platform_count':len(missing),'missing_route_platform_pairs':missing,
            'counts':dict(counts),'event_issue_counts':dict(issues),'issue_examples':issue_examples,
            'per_route':{rid:dict(count)for rid,count in per_route.items()},
            'trips_with_multiple_source_day_numbers':sum(len(days)>1 for days in trip_day_counts.values()),
            'audit_interpretation':'An issue may represent source variants; no automatic data repair or release-readiness claim',
            'source_date_verified':False,'calendar_validity_verified':False,'release_ready':False}


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--capture',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    result=audit(args.capture)
    args.output.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps({k:v for k,v in result.items() if k not in
                    ('unavailable_platforms','missing_route_platform_pairs','issue_examples','per_route')},ensure_ascii=False,indent=2))
