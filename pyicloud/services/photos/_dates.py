"""Shared capture time normalization for listing and syncing."""

from datetime import date, datetime, timedelta, timezone
from datetime import time as dt_time


def _date_bound_utc(value: date | datetime | None) -> datetime | None:
    """Return a range bound as an aware UTC datetime, reading naive values as local."""

    if value is None:
        return None
    if not isinstance(value, datetime):
        value = datetime.combine(value, dt_time.min)
    if value.tzinfo is None:
        value = value.astimezone()
    try:
        return value.astimezone(timezone.utc)
    except OverflowError:
        # A bound outside the representable UTC range can be clamped safely.
        offset = value.utcoffset() or timedelta(0)
        limit = datetime.max if offset < timedelta(0) else datetime.min
        return limit.replace(tzinfo=timezone.utc)
