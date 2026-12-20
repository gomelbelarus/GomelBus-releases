"""Owner-approved HTTP-500 fallback; no network, interpolation or identity guessing.

Historical times are assumptions about the requested day, not a successful current
source check. Callers must supply a previously established provider/route/direction/
platform identity and the applicable service class. Holiday classification is not
inferred from a weekday number and never changes a successful source response.
"""
from __future__ import annotations
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Iterable

CLASSES = frozenset({'weekday', 'weekend_holiday'})
DAYS = frozenset(range(1, 8))


class FallbackError(ValueError):
    pass


def require(condition: bool, message: str) -> None:
    if not condition:
        raise FallbackError(message)


def timestamp(value: str) -> datetime:
    require(isinstance(value, str), 'timestamp must be a string')
    try:
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError as error:
        raise FallbackError('invalid timestamp') from error
    require(result.tzinfo is not None, 'timestamp requires timezone')
    return result


def minutes(values: Any) -> tuple[int, ...]:
    require(isinstance(values, (list, tuple)), 'times array required; null is not an empty timetable')
    require(all(type(v) is int and 0 <= v <= 2879 for v in values), 'invalid service-day minute')
    return tuple(sorted(set(values)))


@dataclass(frozen=True)
class Identity:
    provider: str
    route_id: str
    mode: str
    direction: str
    stop_id: str
    occurrence: int = 1

    def __post_init__(self):
        require(all(isinstance(v, str) and bool(v.strip()) for v in
                    (self.provider, self.route_id, self.mode, self.direction, self.stop_id)),
                'complete provider/route/mode/direction/platform identity required')
        require(self.mode in {'bus', 'trolleybus', 'minibus', 'suburban'}, 'unknown mode')
        require(type(self.occurrence) is int and self.occurrence > 0, 'invalid platform occurrence')

    def as_dict(self) -> dict[str, Any]:
        return {'provider': self.provider, 'route_id': self.route_id, 'mode': self.mode,
                'direction': self.direction, 'stop_id': self.stop_id, 'occurrence': self.occurrence}

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> 'Identity':
        require(isinstance(value, dict), 'identity object required')
        return cls(**value)


@dataclass(frozen=True)
class HistoricalDay:
    identity: Identity
    day: int
    service_class: str
    times: tuple[int, ...]
    original_observed_at: str
    original_source: str
    source_data_date: str | None = None
    was_estimated: bool = False
    original_day: int | None = None
    estimated_at: str | None = None

    def __post_init__(self):
        require(isinstance(self.identity, Identity), 'validated identity required')
        require(type(self.day) is int and self.day in DAYS, 'invalid historical day')
        require(self.service_class in CLASSES, 'unknown historical service class')
        object.__setattr__(self, 'times', minutes(self.times))
        timestamp(self.original_observed_at)
        require(isinstance(self.original_source, str) and bool(self.original_source), 'original source required')
        require(type(self.was_estimated) is bool, 'estimated flag must be boolean')
        require(self.original_day is None or (type(self.original_day) is int and self.original_day in DAYS),
                'invalid original day')
        if self.source_data_date is not None:
            require(isinstance(self.source_data_date, str), 'source date must be ISO date or null')
            try:
                date.fromisoformat(self.source_data_date)
            except ValueError as error:
                raise FallbackError('invalid original source date') from error
        if self.estimated_at is not None:
            timestamp(self.estimated_at)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> 'HistoricalDay':
        require(isinstance(value, dict), 'historical day object required')
        fields = dict(value)
        fields['identity'] = Identity.from_dict(fields['identity'])
        fields['times'] = minutes(fields['times'])
        return cls(**fields)


def resolve_day(*, identity: Identity, day: int, service_class: str,
                http_status: int, source_times: list[int] | None,
                history: Iterable[HistoricalDay], checked_at: str) -> dict[str, Any]:
    """Use exact history first, then ONE suitable historical day, only for HTTP500.

    An explicitly empty valid timetable is data. A missing/unknown timetable is
    represented by times=null, never by times=[]. Day sets are never unioned or
    interpolated. Original freshness does not reset when inferred times are reused.
    """
    require(type(day) is int and day in DAYS, 'invalid requested day')
    require(service_class in CLASSES, 'unknown requested service class')
    require(type(http_status) is int, 'HTTP status must be integer')
    checked = timestamp(checked_at)
    common = {'identity': identity.as_dict(), 'day': day, 'service_class': service_class,
              'last_attempt_at': checked_at, 'http_status': http_status}
    if http_status == 200:
        current = minutes(source_times)
        return {**common, 'status': 'source_response', 'times': list(current),
                'estimated': False, 'current_response_verified': True,
                'date_or_calendar_validity_verified': False,
                'last_successful_source_check_at': checked_at,
                'source_data_date': None,
                'ui_label': None}
    require(source_times is None, 'do not use partial/error-body times')
    if http_status != 500:
        return {**common, 'status': 'unavailable', 'times': None, 'estimated': False,
                'current_response_verified': False, 'reason': 'fallback_not_authorized_for_this_error',
                'last_successful_source_check_at': None,
                'ui_label': 'Не удалось проверить расписание'}
    candidates = [h for h in history if h.identity == identity and h.service_class == service_class
                  and timestamp(h.original_observed_at) <= checked]
    exact = [h for h in candidates if h.day == day]
    pool = exact or candidates
    if not pool:
        return {**common, 'status': 'unavailable', 'times': None, 'estimated': False,
                'current_response_verified': False, 'reason': 'no_matching_history',
                'last_successful_source_check_at': None,
                'ui_label': 'Нет сохранённого расписания для подстановки'}
    # Prefer genuinely more recent source observations, not the timestamp of an
    # earlier reconstruction. Within the same snapshot, pick a deterministic day;
    # never union all weekdays/weekends into an inflated departure list.
    canonical = 1 if service_class == 'weekday' else 6
    def priority(h):
        return (-timestamp(h.original_observed_at).timestamp(), h.was_estimated,
                0 if h.day == canonical else 1, h.day)
    best_priority = min(map(priority, pool))
    best = [h for h in pool if priority(h) == best_priority]
    if len({h.times for h in best}) > 1:
        return {**common, 'status': 'unavailable', 'times': None, 'estimated': False,
                'current_response_verified': False, 'reason': 'conflicting_history',
                'last_successful_source_check_at': None,
                'ui_label': 'Сохранённые расписания противоречат друг другу'}
    # Equal times may have several original sources: preserve one deterministically.
    chosen = min(best, key=lambda h: (h.original_source, h.source_data_date or '',
                                     h.original_day or h.day, h.estimated_at or '',
                                     h.original_observed_at))
    return {**common, 'status': 'estimated_from_history', 'times': list(chosen.times),
            'estimated': True, 'current_response_verified': False,
            'date_or_calendar_validity_verified': False,
            'reason': 'http_500', 'selection': 'same_day' if exact else 'same_service_class',
            'historical_day_used': chosen.day,
            'original_day': chosen.original_day if chosen.original_day is not None else chosen.day,
            'original_source': chosen.original_source,
            'original_observed_at': chosen.original_observed_at,
            'source_data_date': chosen.source_data_date,
            'estimated_at': checked_at,
            'last_successful_source_check_at': None,
            'history_was_already_estimated': chosen.was_estimated,
            'ui_label': 'По сохранённому расписанию — возможны изменения'}


def snapshot_quality(results: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate availability separately from current-source verification."""
    rows = list(results)
    unavailable = sum(r.get('times') is None for r in rows)
    estimated = sum(r.get('estimated') is True for r in rows)
    return {'record_count': len(rows), 'unavailable_count': unavailable,
            'estimated_count': estimated, 'all_records_available': bool(rows) and unavailable == 0,
            'all_records_current_source_verified': bool(rows) and all(
                r.get('current_response_verified') is True for r in rows),
            'source_data_date': None, 'calendar_validity_verified': False,
            'whole_pipeline_release_ready': False}
