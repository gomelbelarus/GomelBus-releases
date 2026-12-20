#!/usr/bin/env python3
"""Manual public-host diagnostic: reports structure/counts, never republishes raw schedules."""
import json
import sys
import time
from collections import Counter
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def main():
    output = Path(sys.argv[1]) if len(sys.argv) > 1 else Path('transportby-probe')
    output.mkdir(parents=True, exist_ok=True)
    queries = [
        ('catalog', 'GetRectangleRoutes', {'Point1': {'Latitude': 52.32, 'Longitude': 30.84},
                                         'Point2': {'Latitude': 52.55, 'Longitude': 31.16}}),
        ('route52', 'GetRouteStops', {'RouteId': '4636684'}),
        ('origin52', 'GetSchedule', {'StopId': '10643468', 'RouteId': '4636684'}),
        ('saleo12', 'GetSchedule', {'StopId': '10969100', 'RouteId': '13649932'}),
        ('bus17-interior', 'GetSchedule', {'StopId': '10288140', 'RouteId': '4605964'}),
        ('bus42a-interior', 'GetSchedule', {'StopId': '10372108', 'RouteId': '4631564'}),
        ('trolley25-interior', 'GetSchedule', {'StopId': '10372108', 'RouteId': '834572'}),
        ('bus17-neighbor-control', 'GetSchedule', {'StopId': '10291212', 'RouteId': '4605964'}),
    ]
    reports = []
    for name, endpoint, payload in queries:
        row = {'name': name, 'endpoint': endpoint, 'request': payload}
        blocked = False
        try:
            request = Request('https://transport-by.app/api/' + endpoint,
                              data=json.dumps(payload).encode(), headers={
                                  'User-Agent': 'GomelBusSourceProbe/1.0',
                                  'Content-Type': 'application/json', 'Accept-Language': '0'})
            with urlopen(request, timeout=25) as response:
                body = response.read(2_000_001)
                row.update(status=response.status, bytes=len(body))
            if len(body) > 2_000_000:
                raise ValueError('oversized response')
            objects = [json.loads(line) for line in body.decode('utf-8').splitlines() if line.strip()]
            if not objects or not all(isinstance(x, dict) for x in objects):
                raise ValueError('invalid response')
            objects = [x.get('result', x) for x in objects]
            if endpoint == 'GetRectangleRoutes':
                if not all('RouteId' in x for x in objects):
                    raise ValueError('missing route IDs')
                row['route_records'] = len(objects)
            elif endpoint == 'GetRouteStops':
                if len(objects) != 1 or objects[0].get('Route', {}).get('RouteId') != payload['RouteId']:
                    raise ValueError('wrong route')
                row['direction_point_counts'] = [len(objects[0][key]) for key in ['StopsA', 'StopsB']]
            else:
                if len(objects) != 1 or objects[0].get('Id') != payload or not isinstance(objects[0].get('Items'), list):
                    raise ValueError('wrong schedule identity')
                row['day_record_counts'] = dict(Counter(x['Days'] for x in objects[0]['Items']))
                row['date_keys'] = [key for key in objects[0] if any(word in key.lower() for word in ['date', 'valid', 'version'])]
            row['structurally_valid'] = True
        except HTTPError as error:
            row.update(status=error.code, structurally_valid=False, error='HTTP error; no retry')
            blocked = error.code in (401, 403, 429)
        except Exception as error:
            row.update(structurally_valid=False, error=str(error))
        reports.append(row)
        print(json.dumps(row), flush=True)
        if blocked:
            break
        time.sleep(1)
    result = {'purpose': 'manual host-access diagnostic only', 'requests': reports,
              'all_expected_requests_valid': len(reports) == len(queries) and all(x.get('structurally_valid') for x in reports),
              'source_data_date_verified': False, 'calendar_validity_verified': False,
              'redistribution_terms_verified': False, 'complete_snapshot_verified': False,
              'raw_schedules_published': False, 'production_ready': False}
    (output / 'report.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
    # A diagnostic result must not be confused with validation of a full feed.
    return 0 if result['all_expected_requests_valid'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
