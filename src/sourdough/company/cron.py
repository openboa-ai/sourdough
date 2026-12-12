"""Pure stateless 5-field cron & DST-safe IANA timezone schedule evaluator for L4 Triggers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sourdough.foundation.clock import format_utc, next_utc_midnight
from sourdough.foundation.errors import ValidationError

if TYPE_CHECKING:
    from collections.abc import Mapping


@dataclass(frozen=True, slots=True)
class CronSchedule:
    """Validated parsed 5-field cron schedule (`min hour dom month dow`)."""

    minutes: tuple[int, ...]
    hours: tuple[int, ...]
    doms: frozenset[int]
    dom_wild: bool
    months: tuple[int, ...]
    dows: frozenset[int]
    dow_wild: bool


def _is_ascii_digits(raw: str) -> bool:
    return bool(raw) and raw.isascii() and raw.isdigit()


def _parse_cron_int(raw: str, *, label: str, part: str) -> int:
    if not _is_ascii_digits(raw) or len(raw) > 6:
        raise ValidationError("invalid_cron_expression", f"Invalid cron {label}: {part!r}")
    return int(raw)


def _require_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValidationError("naive_datetime", "Cron schedule timestamps must be timezone-aware.")
    return dt.astimezone(UTC)


def resolve_iana_timezone(tz_name: str) -> ZoneInfo:
    """Resolve an IANA timezone name or fail closed with `invalid_timezone`."""
    try:
        return ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError, KeyError) as exc:
        raise ValidationError("invalid_timezone", f"Unknown IANA timezone: {tz_name!r}") from exc


def _parse_cron_bounds(
    base: str,
    *,
    has_step: bool,
    min_v: int,
    max_v: int,
    allow_seven_as_zero: bool,
    part: str,
) -> tuple[int, int, bool]:
    upper_limit = 7 if allow_seven_as_zero else max_v
    if base == "*":
        return min_v, max_v, True
    if "-" in base:
        bounds = base.split("-")
        if len(bounds) != 2:
            raise ValidationError("invalid_cron_expression", f"Invalid cron range: {part!r}")
        lo = _parse_cron_int(bounds[0], label="range", part=part)
        hi = _parse_cron_int(bounds[1], label="range", part=part)
        if lo < min_v or hi > upper_limit or lo > hi:
            raise ValidationError("invalid_cron_expression", f"Cron range out of bounds: {part!r}")
        return lo, hi, False
    val = _parse_cron_int(base, label="value", part=part)
    if val < min_v or val > upper_limit:
        raise ValidationError("invalid_cron_expression", f"Cron value out of bounds: {part!r}")
    if has_step:
        lo = 0 if (allow_seven_as_zero and val == 7) else val
        return lo, max_v, False
    return val, val, False


def _parse_cron_part(
    part: str,
    *,
    min_v: int,
    max_v: int,
    allow_seven_as_zero: bool,
) -> tuple[set[int], bool]:
    has_step = "/" in part
    if has_step:
        pieces = part.split("/")
        if len(pieces) != 2:
            raise ValidationError("invalid_cron_expression", f"Invalid cron step: {part!r}")
        step = _parse_cron_int(pieces[1], label="step", part=part)
        if step <= 0:
            raise ValidationError("invalid_cron_expression", f"Invalid cron step: {part!r}")
        base = pieces[0]
    else:
        base, step = part, 1

    lo, hi, is_wildcard_origin = _parse_cron_bounds(
        base,
        has_step=has_step,
        min_v=min_v,
        max_v=max_v,
        allow_seven_as_zero=allow_seven_as_zero,
        part=part,
    )
    vals = {(x % 7 if allow_seven_as_zero and x == 7 else x) for x in range(lo, hi + 1, step)}
    if not vals:
        raise ValidationError("invalid_cron_expression", f"Empty cron field part: {part!r}")
    return vals, is_wildcard_origin


def _parse_cron_field(
    raw: str,
    *,
    min_v: int,
    max_v: int,
    allow_seven_as_zero: bool = False,
) -> tuple[frozenset[int], bool]:
    cleaned = raw.strip()
    if not cleaned:
        raise ValidationError("invalid_cron_expression", "Empty cron field.")
    values: set[int] = set()
    all_wildcard = True
    for part in cleaned.split(","):
        part_vals, part_wild = _parse_cron_part(
            part.strip(),
            min_v=min_v,
            max_v=max_v,
            allow_seven_as_zero=allow_seven_as_zero,
        )
        values.update(part_vals)
        all_wildcard = all_wildcard and part_wild
    return frozenset(values), all_wildcard


def parse_cron_expression(expr: str) -> CronSchedule:
    """Parse and validate a standard 5-field cron expression (`min hour dom month dow`)."""
    fields = expr.strip().split()
    if len(fields) != 5:
        raise ValidationError(
            "invalid_cron_expression",
            f"Cron expression must have exactly 5 fields: {expr!r}",
        )
    mins, _ = _parse_cron_field(fields[0], min_v=0, max_v=59)
    hrs, _ = _parse_cron_field(fields[1], min_v=0, max_v=23)
    doms, dom_wild = _parse_cron_field(fields[2], min_v=1, max_v=31)
    months, _ = _parse_cron_field(fields[3], min_v=1, max_v=12)
    dows, dow_wild = _parse_cron_field(fields[4], min_v=0, max_v=6, allow_seven_as_zero=True)
    return CronSchedule(
        minutes=tuple(sorted(mins)),
        hours=tuple(sorted(hrs)),
        doms=doms,
        dom_wild=dom_wild,
        months=tuple(sorted(months)),
        dows=dows,
        dow_wild=dow_wild,
    )


def validate_cron_spec(spec: Mapping[str, object]) -> None:
    """Validate optional `cron` expression and `timezone` IANA identifier on a trigger spec."""
    cron_raw = spec.get("cron")
    if cron_raw is not None:
        if not isinstance(cron_raw, str) or not cron_raw.strip():
            raise ValidationError(
                "invalid_cron_expression", "spec.cron must be a non-empty string."
            )
        parse_cron_expression(cron_raw)
    tz_raw = spec.get("timezone")
    if tz_raw is not None:
        if not isinstance(tz_raw, str) or not tz_raw.strip():
            raise ValidationError(
                "invalid_timezone", "spec.timezone must be a non-empty IANA name."
            )
        resolve_iana_timezone(tz_raw.strip())


def _cron_day_matches(sched: CronSchedule, day: date) -> bool:
    cron_dow = (day.weekday() + 1) % 7
    if sched.dom_wild or sched.dow_wild:
        return day.day in sched.doms and cron_dow in sched.dows
    return day.day in sched.doms or cron_dow in sched.dows


def _matching_cron_utc_for_wall_time(
    *,
    year: int,
    month: int,
    day: int,
    hour: int,
    minute: int,
    tz: ZoneInfo,
    base_utc: datetime,
) -> datetime | None:
    """Return earliest real UTC instant for wall time strictly after `base_utc` (DST-safe)."""
    matches: list[datetime] = []
    for fold in (0, 1):
        cand_local = datetime(year, month, day, hour, minute, tzinfo=tz, fold=fold)
        cand_utc = cand_local.astimezone(UTC)
        roundtrip = cand_utc.astimezone(tz)
        if (
            cand_utc > base_utc
            and roundtrip.year == year
            and roundtrip.month == month
            and roundtrip.day == day
            and roundtrip.hour == hour
            and roundtrip.minute == minute
        ):
            matches.append(cand_utc)
    return min(matches) if matches else None


def _collect_cron_day_matches(
    sched: CronSchedule,
    cur_date: date,
    *,
    tz: ZoneInfo,
    base_utc: datetime,
) -> list[datetime]:
    if cur_date.month not in sched.months or not _cron_day_matches(sched, cur_date):
        return []
    day_matches: list[datetime] = []
    for hr in sched.hours:
        max_hr_utc = max(
            datetime(
                cur_date.year, cur_date.month, cur_date.day, hr, 59, tzinfo=tz, fold=fold
            ).astimezone(UTC)
            for fold in (0, 1)
        )
        if max_hr_utc <= base_utc:
            continue
        for mn in sched.minutes:
            matched = _matching_cron_utc_for_wall_time(
                year=cur_date.year,
                month=cur_date.month,
                day=cur_date.day,
                hour=hr,
                minute=mn,
                tz=tz,
                base_utc=base_utc,
            )
            if matched is not None:
                day_matches.append(matched)
    return day_matches


def next_cron_utc(expr: str, tz_name: str, *, after_utc: datetime) -> datetime:
    """Compute next real UTC firing instant strictly after `after_utc` for `expr` in `tz_name`."""
    sched = parse_cron_expression(expr)
    tz = resolve_iana_timezone(tz_name)
    base_utc = _require_utc(after_utc)
    start_local = base_utc.astimezone(tz)
    cur_date = start_local.date() - timedelta(days=1)
    max_year = start_local.year + 8
    while cur_date.year <= max_year:
        if cur_date.month not in sched.months:
            cur_date = (
                date(cur_date.year + 1, 1, 1)
                if cur_date.month == 12
                else date(cur_date.year, cur_date.month + 1, 1)
            )
            continue
        if not _cron_day_matches(sched, cur_date):
            cur_date += timedelta(days=1)
            continue
        day_matches = _collect_cron_day_matches(sched, cur_date, tz=tz, base_utc=base_utc)
        if day_matches:
            # Midnight DST rollbacks can cause local date D+1 to precede D in UTC; check D+1 too.
            next_day_matches = _collect_cron_day_matches(
                sched, cur_date + timedelta(days=1), tz=tz, base_utc=base_utc
            )
            return min((*day_matches, *next_day_matches))
        cur_date += timedelta(days=1)
    raise ValidationError(
        "cron_unreachable",
        f"Cron expression '{expr}' has no valid occurrence within 8 years.",
    )


def _interval_seconds_for_spec(
    *,
    spec: Mapping[str, object],
    pace_limits: Mapping[str, object],
    is_learning: bool,
) -> int:
    spec_int = spec.get("interval_seconds")
    pace_min = pace_limits.get("min_interval_seconds")
    candidates: list[int] = []
    if isinstance(spec_int, int) and not isinstance(spec_int, bool) and spec_int >= 60:
        candidates.append(spec_int)
    if isinstance(pace_min, int) and not isinstance(pace_min, bool) and pace_min >= 60:
        candidates.append(pace_min)
    default_int = 86_400 if is_learning else 3600
    return max(60, max(candidates) if candidates else default_int)


def _cron_floor_seconds(pace_limits: Mapping[str, object], *, is_learning: bool) -> int:
    min_pace = pace_limits.get("min_interval_seconds")
    if isinstance(min_pace, int) and not isinstance(min_pace, bool):
        return max(60, min_pace)
    return 3600 if is_learning else 0


def compute_next_cron_from_spec(
    *,
    spec: Mapping[str, object],
    pace_limits: Mapping[str, object],
    is_learning: bool,
    now: datetime,
) -> str:
    """Compute next canonical UTC fire timestamp honoring `spec.cron`, `timezone`, and pace."""
    now_utc = _require_utc(now)
    cron_raw = spec.get("cron")
    if isinstance(cron_raw, str) and cron_raw.strip():
        tz_raw = spec.get("timezone")
        tz_name = tz_raw.strip() if isinstance(tz_raw, str) and tz_raw.strip() else "UTC"
        floor_s = _cron_floor_seconds(pace_limits, is_learning=is_learning)
        if floor_s > 0:
            earliest = now_utc + timedelta(seconds=floor_s)
            after_bound = (
                earliest - timedelta(microseconds=1)
                if earliest.second == 0 and earliest.microsecond == 0
                else earliest
            )
        else:
            after_bound = now_utc
        return format_utc(next_cron_utc(cron_raw.strip(), tz_name, after_utc=after_bound))

    interval_s = _interval_seconds_for_spec(
        spec=spec, pace_limits=pace_limits, is_learning=is_learning
    )
    return format_utc(now_utc + timedelta(seconds=interval_s))


def compute_next_cron_on_or_after_utc_day(
    *,
    spec: Mapping[str, object],
    pace_limits: Mapping[str, object],
    is_learning: bool,
    now: datetime,
) -> str:
    """Compute next eligible cron fire on or after the next UTC midnight while respecting pace."""
    now_utc = _require_utc(now)
    midnight = next_utc_midnight(now_utc)
    cron_raw = spec.get("cron")
    if isinstance(cron_raw, str) and cron_raw.strip():
        tz_raw = spec.get("timezone")
        tz_name = tz_raw.strip() if isinstance(tz_raw, str) and tz_raw.strip() else "UTC"
        floor_s = _cron_floor_seconds(pace_limits, is_learning=is_learning)
        earliest = max(midnight, now_utc + timedelta(seconds=floor_s)) if floor_s > 0 else midnight
        after_bound = (
            earliest - timedelta(microseconds=1)
            if earliest.second == 0 and earliest.microsecond == 0
            else earliest
        )
        return format_utc(next_cron_utc(cron_raw.strip(), tz_name, after_utc=after_bound))

    interval_s = _interval_seconds_for_spec(
        spec=spec, pace_limits=pace_limits, is_learning=is_learning
    )
    return format_utc(max(midnight, now_utc + timedelta(seconds=interval_s)))


def compute_next_cron_fire(now: datetime, interval_seconds: int) -> str:
    """Return canonical UTC timestamp strictly after `now` by `max(60, interval_seconds)`."""
    now_utc = _require_utc(now)
    return format_utc(now_utc + timedelta(seconds=max(60, interval_seconds)))
