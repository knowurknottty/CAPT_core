"""Nanosecond-exact RFC 3339 parsing for timestamp ordering.

The contract Timestamp schema permits 1-9 fractional digits, but
``datetime.fromisoformat`` truncates to microseconds: ``.0000002Z`` and
``.0000001Z`` both parse to microsecond 0, so strict orderings collapse
(Syn's precision objection to the edd8632f boundary fix, mesh 00:19:44
CST 2026-11-28). A grant validUntil 100ns past the approval expiry then
reads as equal and is issued; a deadline 100ns in the future reads as
expired. This module parses to integer nanoseconds since the Unix epoch
so every contract-valid timestamp orders exactly.

Precision policy (explicit, per the objection's second option being
rejected in favor of exact ordering):
  * Contract-valid forms (RFC 3339, 0-9 fractional digits, Z or numeric
    offset) order exactly to the nanosecond.
  * A fractional part longer than 9 digits is beyond the schema's ceiling
    and cannot be ordered exactly: it fails closed (None) instead of
    silently truncating, matching the codebase's fail-closed policy for
    malformed input.
  * Other ISO-8601 forms ``datetime.fromisoformat`` accepts (but the
    contract does not use) fall back to microsecond precision, the
    previous behavior. Naive values are read as UTC, as before.
  * A numeric offset is validated BEFORE arithmetic: RFC 3339
    time-numoffset is ±HH:MM with HH 00-23 and MM 00-59. An
    out-of-range offset (+99:00, +01:99, +24:00) is malformed and fails
    closed (None), never silently arithmetic'd into a bogus instant
    (Syn's review of f3c77934, mesh 02:33:19 CST 2026-11-28).
"""
from __future__ import annotations

import calendar
import re
from datetime import datetime, timezone
from typing import Optional

__all__ = ["parse_rfc3339_nanos", "datetime_to_nanos", "NANOS_PER_SECOND"]

NANOS_PER_SECOND = 1_000_000_000

_RFC3339_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[Tt ](\d{2}):(\d{2}):(\d{2})"
    r"(?:\.(\d+))?(Z|z|[+-]\d{2}:?\d{2}|[+-]\d{2})?$"
)


def _offset_seconds(offset):
    """Seconds east of UTC for a validated RFC 3339 offset, or None.

    RFC 3339 time-numoffset is ±HH:MM with HH 00-23 and MM 00-59. The
    range is validated BEFORE arithmetic: an out-of-range offset is
    malformed and fails closed (None) instead of being arithmetic'd
    into a bogus instant -- +99:00 previously returned 356400s and
    +01:99 returned 9540s, so a malformed expiry could read as
    unexpired and a malformed grant bound could read as on time
    (Syn's review of f3c77934, mesh 02:33:19 CST 2026-11-28).
    """
    if offset is None or offset in ("Z", "z"):
        return 0
    sign = 1 if offset[0] == "+" else -1
    digits = offset[1:].replace(":", "")
    if len(digits) == 2:
        hours, minutes = int(digits), 0
    else:
        hours, minutes = int(digits[:2]), int(digits[2:])
    if hours > 23 or minutes > 59:
        return None
    return sign * (hours * 3600 + minutes * 60)


def parse_rfc3339_nanos(value):
    # type: (object) -> Optional[int]
    """Parse an RFC 3339 timestamp to integer nanoseconds since the epoch.

    Returns None when the value is not a parseable timestamp string, when
    the date/time fields are out of range, when the fractional part
    carries more than 9 digits (beyond the contract Timestamp ceiling),
    or when the numeric offset is out of range (hours > 23 or
    minutes > 59).
    """
    if not isinstance(value, str) or not value:
        return None
    match = _RFC3339_RE.match(value)
    if match is not None:
        year, month, day, hour, minute, second, frac, offset = match.groups()
        if frac is not None and len(frac) > 9:
            return None
        nanos = int(frac.ljust(9, "0")) if frac else 0
        try:
            base = datetime(int(year), int(month), int(day),
                            int(hour), int(minute), int(second),
                            tzinfo=timezone.utc)
        except ValueError:
            return None
        epoch_seconds = calendar.timegm(base.utctimetuple())
        offset_seconds = _offset_seconds(offset)
        if offset_seconds is None:
            return None
        epoch_seconds -= offset_seconds
        return epoch_seconds * NANOS_PER_SECOND + nanos
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    epoch_seconds = calendar.timegm(parsed.utctimetuple())
    return epoch_seconds * NANOS_PER_SECOND + parsed.microsecond * 1000


def datetime_to_nanos(moment):
    # type: (datetime) -> int
    """Convert an aware (or naive-as-UTC) datetime to integer nanoseconds.

    Exact at the datetime's own precision: a microsecond-precision clock
    converts with trailing zeros below the microsecond. Lets callers that
    own their clock (the desktop projections, which freeze it in tests)
    compare in nanoseconds without routing the clock through this module.
    """
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    epoch_seconds = calendar.timegm(moment.utctimetuple())
    return epoch_seconds * NANOS_PER_SECOND + moment.microsecond * 1000
