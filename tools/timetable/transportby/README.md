# Prepared Transport BY snapshot

## State

Local implementation and integration only. The public endpoint/workflow have NOT
been deployed or enabled, and no APK using this integration has been published.
Do not describe a passing parser test as proof of deployment, dated calendar
validity, data-redistribution permission, or device QA.

## Data path

1. `collect_snapshot.py` makes a fresh bounded central capture: ordinary public
   web-client endpoints, sequential >=1.1 s request starts, <=1300 requests, 25 s
   socket timeouts, 40 min collection budget. Access rejection (401/403/429), bad
   metadata, changed route inventory and exhausted budgets stop collection.
2. Raw responses remain a local quarantine directory. Missing bulk groups are
   checked using that exact route and provider platform; only individual HTTP500
   permits historical substitution. Other failures stay explicitly unavailable.
3. `build_snapshot.py` normalizes each actual platform/day, with source destination
   buckets and terminal-arrival flags. It does not invent TripIds or link arbitrary
   departures into vehicle trips. Unique provider-platform membership handles
   variants whose `IsDirect` does not match the main route's list. Identical loop
   sequences use the provider's own direction flag. Remaining ambiguous identities
   are unavailable, never empty or copied from a neighboring platform.
4. `historical_fallback.py` chooses the same historical day, then one day of the
   same weekday/weekend-holiday class, preserving original observations and any
   earlier inference chain. An empty successful source schedule wins over history.
   No phone/server-clock-based holiday rewrite is performed. Default historical
   day classification is explicitly an assumption from the weekday number; exact
   calendar validity remains unknown unless the source supplies it.
5. A complete route/platform attempt inventory is mandatory. Source availability
   below 95%, too many unavailable day records (>5%), or a large route-count drop
   prevents replacing a prior prepared feed. These thresholds are quarantine
   guards, not claims that every timetable is source-current.
6. `publish_snapshot.py` changes only `timetable/transportby-v1.json.gz` and
   `timetable/status.json` in a single non-forced Git commit. It uses a transient
   workflow token; no personal token is saved. Android source, keystores, mapping,
   local bookmark aliases and raw responses are not published.
7. Android downloads that one gzip document at most once per rolling 24 h for
   automatic checks, applies strict format/identity/coverage validation, and uses
   AtomicFile replacement. Errors retain the prior cache. Manual refresh remains
   explicit. Legacy GoTrans data is read-only offline compatibility, never a
   network fallback. Nearby timetable views read this same prepared document;
   real-time scoreboards remain a separate existing feature.

## Schema 1

Root: provider=`transportby`, schemaVersion=1, snapshotId, collectedAt,
sourceDataDate (nullable), calendar (source weekly pattern; validity nullable),
coverage, routes, geoStops. snapshotId is a deterministic content identity, not a
signature or proof that the upstream calendar is current.

Every route has its providerRouteId and exactly identified StopsA/StopsB point
sequences. Every point order has seven `days` records:

- `state=source`, `times=[...]`, source-destination buckets, optional original
  observation timestamp; an explicit empty list is valid data.
- `state=estimated`, historical `times`, reason=http_500, original source/check,
  inferredAt, historical/original day and service class. Prior inference is retained.
- `state=unavailable`, `times=null`; never interpreted as cancelled service.

Minutes are service-day minutes 0..2879, sorted and unique. More than 24 hours is
not wrapped in storage. The app renders a clock while retaining service-day ETA
semantics. Source-data date, observation time, client receipt/check, and inference
are separate fields.

## Local checks

Portable tests (60 tests at this checkpoint):

```sh
python -m unittest test_historical_fallback test_history_capture_integration \
  test_capture_event_audit test_build_snapshot test_collect_snapshot -v
```

The additional `test_capture_audit` has eight workspace-specific saved-fixture
checks and is not suitable for a fresh public CI checkout without those fixtures.
No tests use production credentials or make HTTP requests to the timetable source.

## Deployment gate

`transportby-daily-snapshot.yml` is a prepared workflow, not an active job.
Publishing requires repository variable `TRANSPORTBY_DATA_PUBLICATION_APPROVED=true`;
this variable is configured only after explicit owner authorization and feed verification. Verify permitted public feed use and explicitly
configure it before enabling publication. A manual dry run does not publish raw
responses. Scheduled runs retain the prior feed whenever collection/validation
fails. A prior snapshot is optional only for the first successfully validated run.

Android targets the public repository's `/main/timetable/transportby-v1.json.gz`.
Do not release the application until that endpoint is deployed, retrieved through
an ordinary client, and verified against the intended feed identity, and the
private Android changes/release QA have been saved and completed.

## Collection pacing and publication approval

Request starts are spaced by at least 1.6 seconds (previously 1.1), still within the 1300-request/40-minute bounds. A connection timeout aborts the attempt and retains the last complete published feed; no automatic per-request retry or access bypass is added.

The publication repository variable records the application owner's explicit authorization to publish this factual prepared feed. It is not a claim of a third-party data licence, a verified service-validity date, or fresh upstream observations. Initial feed metadata must disclose reused captures and unknown source validity; original observation/inference timestamps are preserved.

The source transport uses a single pooled Requests session with verified TLS, normal environment proxy settings, `max_retries=0`, no redirects and bounded streaming reads. This reduces repeated TCP/TLS handshakes; it does not bypass a rejection or retry failed source requests. Install the pinned client with `python -m pip install -r requirements.txt`. The portable command additionally runs `test_source_http` (65 tests total).
