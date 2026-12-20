#!/usr/bin/env python3
"""Bounded local, read-only source audit. NOT a publishing collector.

Captures ordinary endpoints used by the public web client, one request at a time.
No credentials, challenge handling, proxy rotation or automatic retries. Responses
are locally quarantined gzip files; a complete capture is NOT a release-ready feed.
Re-running explicitly reuses saved responses, marks reuse, and does not silently
claim a single-date snapshot. No executable code is downloaded or executed.
"""
from __future__ import annotations
import argparse
import gzip
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request
from source_http import SourceHttpClient
from historical_fallback import HistoricalDay, Identity, resolve_day, snapshot_quality

BASE = 'https://transport-by.app/api/'
RECTANGLE = {'Point1': {'Latitude': 52.32, 'Longitude': 30.84},
             'Point2': {'Latitude': 52.55, 'Longitude': 31.16}}


class AuditError(ValueError):
    pass


class SourceHttpError(AuditError):
    def __init__(self, status):
        self.status = status
        super().__init__('HTTP ' + str(status) + '; no retry or bypass')


def require(ok, why):
    if not ok:
        raise AuditError(why)


def rows(raw):
    text = raw.decode('utf-8', errors='strict')
    result = []
    for line in text.splitlines():
        if not line.strip():
            continue
        obj = json.loads(line)
        require(isinstance(obj, dict), 'response object expected')
        if 'result' in obj:
            require(set(obj) == {'result'}, 'unexpected NDJSON envelope')
            obj = obj['result']
        require(isinstance(obj, dict), 'invalid result')
        result.append(obj)
    require(bool(result), 'empty response (not proof of cancelled service)')
    return result


def unique(rows_, key):
    ids = [str(x[key]) for x in rows_]
    require(all(x.isascii() and x.isdigit() for x in ids), 'invalid provider ID')
    require(len(set(ids)) == len(ids), 'duplicate ' + key)
    return {str(x[key]): x for x in rows_}


def is_city_route(route):
    return route.get('Type') in (0, 1) and route.get('RouteCategory') == 1


def validate_route(obj, expected_route):
    require(str(obj.get('Route', {}).get('RouteId')) == expected_route, 'route ID mismatch')
    points = []
    for direction in ['StopsA', 'StopsB']:
        items = obj.get(direction)
        require(isinstance(items, list), 'missing ' + direction)
        for stop in items:
            require(isinstance(stop, dict) and str(stop.get('StopId', '')).isascii()
                    and str(stop.get('StopId', '')).isdigit(), 'missing platform ID')
            require(isinstance(stop.get('Point'), dict), 'missing platform coordinates')
            lat, lon = stop['Point'].get('Latitude'), stop['Point'].get('Longitude')
            require(isinstance(lat, (int, float)) and isinstance(lon, (int, float))
                    and -90 <= lat <= 90 and -180 <= lon <= 180, 'invalid coordinates')
            points.append(str(stop['StopId']))
    return set(points)


def validate_schedule_group(group, stop_id):
    ident = group.get('Id', {})
    require(str(ident.get('StopId')) == stop_id, 'foreign platform group')
    rid = str(ident.get('RouteId', ''))
    require(rid.isascii() and rid.isdigit(), 'invalid route group ID')
    items = group.get('Items')
    require(isinstance(items, list), 'missing Items')
    for item in items:
        require(str(item.get('StopId')) == stop_id, 'foreign platform item')
        require(item.get('Days') in {'1', '2', '3', '4', '5', '6', '7'}, 'unrecognized day format')
        h, m = item.get('Hour'), item.get('Minutes')
        require(isinstance(h, str) and h.isascii() and h.isdigit(), 'invalid Hour')
        require(isinstance(m, str) and m.isascii() and m.isdigit(), 'invalid Minutes')
        require(0 <= int(h) <= 47 and 0 <= int(m) <= 59, 'invalid time')
        for field in ['TripId', 'StopIdFirst', 'StopIdLast']:
            ident_ = str(item.get(field, ''))
            require(ident_.isascii() and ident_.isdigit(), 'invalid ' + field)
        require(type(item.get('Arrivals')) is bool and type(item.get('IsDirect')) is bool,
                'missing direction/event semantics')
    return rid, len(items)


def recover_http500_pair(route, stop_id, history, day_classes, checked_at):
    """Return separately marked day records; never invent provider TripIds/Items."""
    rid = str(route['Route']['RouteId'])
    mode = 'trolleybus' if route['Route']['Type'] == 1 else 'bus'
    result = []
    for direction in ['StopsA', 'StopsB']:
        occurrence = 0
        for stop in route[direction]:
            if str(stop['StopId']) != stop_id:
                continue
            occurrence += 1
            identity = Identity('transportby', rid, mode, direction, stop_id, occurrence)
            for day in range(1, 8):
                result.append(resolve_day(identity=identity, day=day,
                    service_class=day_classes[str(day)], http_status=500,
                    source_times=None, history=history, checked_at=checked_at))
    require(bool(result), 'cannot reconstruct unknown platform identity')
    return result


def utcnow():
    return datetime.now(timezone.utc).isoformat()


class Capture:
    def __init__(self, root, interval, max_requests):
        self.root = root
        (root / 'responses').mkdir(parents=True, exist_ok=True)
        self.interval = interval
        self.max_requests = max_requests
        self.last_request = 0.0
        self.requests = 0
        self.used_saved_responses = False
        self.log = root / 'request-log.jsonl'
        self.http = SourceHttpClient()

    def get(self, name, endpoint, payload, force=False):
        path = self.root / 'responses' / (name + '.json.gz')
        if path.exists() and not force:
            self.used_saved_responses = True
            return gzip.decompress(path.read_bytes())
        require(self.requests < self.max_requests, 'request budget exhausted')
        delay = self.interval - (time.monotonic() - self.last_request)
        if delay > 0:
            time.sleep(delay)
        request = Request(BASE + endpoint, data=json.dumps(payload).encode(), headers={
            'User-Agent': 'GomelBusSourceAudit/1.0',
            'Content-Type': 'application/json', 'Accept-Language': '0'})
        self.requests += 1
        self.last_request = time.monotonic()
        record = {'name': name, 'endpoint': endpoint, 'payload': payload,
                  'audit_machine_observed_at': utcnow()}
        try:
            with self.http.open(request, timeout=25) as response:
                raw = response.read(8_000_001)
                require(len(raw) <= 8_000_000, 'oversized response')
                record.update(status=response.status, bytes=len(raw),
                              server_date=response.headers.get('Date'))
            # Parse before accepting the response; a challenge or truncated JSON fails.
            rows(raw)
            temp = path.with_suffix('.part')
            temp.write_bytes(gzip.compress(raw, compresslevel=6, mtime=0))
            temp.replace(path)
            return raw
        except HTTPError as error:
            record.update(status=error.code, error='HTTP error; audit stopped, no retry')
            raise SourceHttpError(error.code) from error
        except Exception as error:
            record['error'] = str(error)
            raise
        finally:
            with self.log.open('a') as file:
                file.write(json.dumps(record, ensure_ascii=False) + '\n')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--interval', type=float, default=1.1)
    parser.add_argument('--max-requests', type=int, default=1300)
    parser.add_argument('--max-routes', type=int)
    parser.add_argument('--metadata-only', action='store_true')
    parser.add_argument('--history', type=Path, help='Explicit opt-in: identity-keyed historical day records for HTTP500 only')
    parser.add_argument('--day-service-classes', type=Path, help='Optional explicit day-number to weekday/weekend_holiday mapping; not inferred from server clocks')
    args = parser.parse_args()
    require(args.interval >= 1, 'minimum one second between request starts')
    require(1 <= args.max_requests <= 1300, 'bounded request budget required')
    historical = []
    if args.history:
        require(args.history.stat().st_size <= 64_000_000, 'oversized historical input')
        raw_history = json.loads(args.history.read_text())
        require(raw_history.get('schema_version') == 1 and isinstance(raw_history.get('days'), list),
                'unknown historical input schema')
        historical = [HistoricalDay.from_dict(record) for record in raw_history['days']]
    day_classes = {str(day): 'weekday' if day <= 5 else 'weekend_holiday' for day in range(1, 8)}
    if args.day_service_classes:
        require(args.history is not None, 'calendar override requires explicit history opt-in')
        day_classes = json.loads(args.day_service_classes.read_text())
        require(set(day_classes) == set('1234567') and all(value in
                {'weekday', 'weekend_holiday'} for value in day_classes.values()), 'invalid day service classes')
    capture = Capture(args.output, args.interval, args.max_requests)
    manifest = {'state': 'in progress', 'audit_machine_started_at': utcnow(),
                'source': 'Transport BY', 'source_timezone': 'Europe/Minsk',
                'scope': 'Spatial catalog, Type 0/1 and RouteCategory 1; not an independent active-route census',
                'rectangle': RECTANGLE, 'source_data_date': None,
                'valid_from': None, 'valid_until': None,
                'redistribution_terms_verified': False, 'holiday_calendar_verified': False,
                'complete_snapshot_verified': False, 'safe_to_publish': False,
                'android_modified': False, 'metadata_only': args.metadata_only,
                'http500_history_fallback_enabled': args.history is not None,
                'fallback_service_classes': day_classes if args.history else None,
                'estimated_data_is_not_source_verified': True}
    def save():
        manifest['network_requests_this_run'] = capture.requests
        manifest['saved_responses_reused'] = capture.used_saved_responses
        (args.output / 'CAPTURE-MANIFEST.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n')
    save()
    try:
        catalog = unique(rows(capture.get('catalog-before', 'GetRectangleRoutes', RECTANGLE)), 'RouteId')
        city = {rid: r for rid, r in catalog.items() if is_city_route(r)}
        expected_city = set(city)
        if args.max_routes:
            city = dict(sorted(city.items())[:args.max_routes])
        manifest.update(all_catalog_routes=len(catalog), target_city_routes=len(expected_city),
                        requested_route_limit=args.max_routes,
                        processed_routes=0, unique_route_platform_pairs=0)
        expected = {}
        empty_routes = []
        repeated_route_platforms = []
        route_records = {}
        for rid, route in sorted(city.items()):
            obj_list = rows(capture.get('route-' + rid, 'GetRouteStops', {'RouteId': rid}))
            require(len(obj_list) == 1, 'unexpected multiple route objects')
            obj = obj_list[0]
            platforms = validate_route(obj, rid)
            route_records[rid] = obj
            if not platforms:
                empty_routes.append(rid)
            for direction in ['StopsA', 'StopsB']:
                ids = [str(s['StopId']) for s in obj[direction]]
                if len(ids) != len(set(ids)):
                    repeated_route_platforms.append({'route_id': rid, 'direction': direction})
            for stop_id in platforms:
                expected.setdefault(stop_id, set()).add(rid)
            manifest['processed_routes'] += 1
            manifest['unique_route_platform_pairs'] += len(platforms)
            manifest['required_platforms'] = len(expected)
            save()
            if manifest['processed_routes'] % 20 == 0:
                print('ROUTES', manifest['processed_routes'], '/', len(city), 'PLATFORMS', len(expected), flush=True)
        manifest.update(empty_route_ids=empty_routes,
                        repeated_platforms_within_direction=repeated_route_platforms,
                        metadata_complete_relative_to_catalog=set(city) == expected_city)
        (args.output / 'EXPECTED-ROUTE-PLATFORMS.json').write_text(
            json.dumps({stop: sorted(rids) for stop, rids in sorted(expected.items())}, indent=2) + '\n')
        if not args.metadata_only:
            missing = []
            empty_groups = []
            observed_groups = 0
            item_count = 0
            manifest['processed_platforms'] = 0
            fallback_records = []
            # This file describes this audit only, never append stale prior-run estimates.
            (args.output / 'HISTORY-RECOVERY.jsonl').write_text('')
            recovered_pairs = set()
            source_missing_pairs = []
            for stop_id, expected_routes in sorted(expected.items()):
                try:
                    groups = rows(capture.get('schedule-' + stop_id, 'GetStopSchedule',
                                             {'StopId': stop_id, 'Types': [0, 1]}))
                except SourceHttpError as error:
                    if args.history is None or error.status != 500:
                        raise
                    # Verify each expected pair separately; no assumptions for unknown routes.
                    groups = []
                found = set()
                for group in groups:
                    rid, count = validate_schedule_group(group, stop_id)
                    require(rid not in found, 'duplicate route group at platform')
                    found.add(rid)
                    item_count += count
                    if count == 0 and rid in expected_routes:
                        empty_groups.append({'route_id': rid, 'stop_id': stop_id})
                observed_groups += len(groups)
                for rid in sorted(expected_routes - found):
                    source_missing_pairs.append({'route_id': rid, 'stop_id': stop_id})
                    if args.history is None:
                        continue
                    # A missing bulk group alone is NOT permission to reconstruct.
                    # First request that exact route/platform; only HTTP500 activates history.
                    try:
                        single = rows(capture.get('pair-' + rid + '-' + stop_id, 'GetSchedule',
                                                  {'StopId': stop_id, 'RouteId': rid}))
                        require(len(single) == 1, 'unexpected single-schedule response')
                        actual_rid, count = validate_schedule_group(single[0], stop_id)
                        require(actual_rid == rid, 'individual route group mismatch')
                        found.add(rid)
                        observed_groups += 1
                        item_count += count
                        if count == 0:
                            empty_groups.append({'route_id': rid, 'stop_id': stop_id})
                    except SourceHttpError as error:
                        if error.status != 500:
                            raise
                        reconstructed = recover_http500_pair(route_records[rid], stop_id,
                                                             historical, day_classes, utcnow())
                        fallback_records.extend(reconstructed)
                        with (args.output / 'HISTORY-RECOVERY.jsonl').open('a') as file:
                            for record in reconstructed:
                                file.write(json.dumps(record, ensure_ascii=False) + '\n')
                        if snapshot_quality(reconstructed)['all_records_available']:
                            recovered_pairs.add((rid, stop_id))
                missing += [{'route_id': rid, 'stop_id': stop_id}
                            for rid in sorted(expected_routes - found)
                            if (rid, stop_id) not in recovered_pairs]
                manifest.update(processed_platforms=manifest['processed_platforms'] + 1,
                                observed_schedule_groups=observed_groups,
                                schedule_items=item_count, missing_group_count=len(missing),
                                source_bulk_missing_groups=len(source_missing_pairs),
                                recovered_route_platform_pairs=len(recovered_pairs),
                                estimated_day_records=sum(record['estimated'] for record in fallback_records))
                save()
                if manifest['processed_platforms'] % 25 == 0:
                    print('PLATFORMS', manifest['processed_platforms'], '/', len(expected),
                          'MISSING_GROUPS', len(missing), flush=True)
            manifest.update(missing_expected_groups=missing, empty_expected_groups=empty_groups,
                            source_bulk_missing_pairs=source_missing_pairs,
                            recovery_quality=snapshot_quality(fallback_records),
                            all_captured_times_source_verified=not any(r['estimated'] for r in fallback_records),
                            all_expected_groups_current_source_verified=not missing and not fallback_records,
                            schedule_capture_complete_relative_to_catalog=(
                                set(city) == expected_city and not missing and not empty_routes))
        catalog_after = unique(rows(capture.get('catalog-after', 'GetRectangleRoutes', RECTANGLE)), 'RouteId')
        manifest['catalog_unchanged_during_audit'] = catalog == catalog_after
        # A structurally complete response set still lacks source calendar validity,
        # consistency version, permitted redistribution and cross-host verification.
        manifest.update(state='LOCAL QUARANTINED AUDIT — NOT A PUBLISHABLE SNAPSHOT',
                        audit_machine_finished_at=utcnow(), safe_to_publish=False)
        save()
        print(json.dumps({k: v for k, v in manifest.items() if k not in
                          ['missing_expected_groups', 'empty_expected_groups']}, ensure_ascii=False, indent=2), flush=True)
    except Exception as error:
        manifest.update(state='STOPPED — NO PUBLISHABLE SNAPSHOT', error=str(error),
                        audit_machine_finished_at=utcnow(), safe_to_publish=False)
        save()
        raise


if __name__ == '__main__':
    main()
