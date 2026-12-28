"""Confirmed source ranges, independent of filenames and movie positions."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from fractions import Fraction

from .model import FPS


@dataclass(frozen=True)
class Moment:
    sha256: str
    start: int
    end: int


def parse_moments(data):
    rows = data.get("moments") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError("Expected a nonempty moments array.")
    result = []
    for number, row in enumerate(rows, 1):
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("sha256"), str)
            or not re.fullmatch("[0-9a-f]{64}", row["sha256"])
        ):
            raise ValueError(f"Missing or invalid source SHA-256 in moment {number}.")
        a, b = row.get("start_s"), row.get("end_s")
        if (
            not all(type(t) is int or (type(t) is float and math.isfinite(t)) for t in (a, b))
            or not 0 <= a < b
        ):
            raise ValueError(f"Invalid start_s or end_s in moment {number}.")
        # Round outwards so a fractional boundary cannot drop part of the event.
        start = math.floor(Fraction(str(a)) * FPS)
        end = math.ceil(Fraction(str(b)) * FPS)
        result.append(Moment(row["sha256"], start, end))
    return tuple(result)


def merged(ranges):
    """Union half-open intervals, including adjacent sections."""
    result = []
    for start, end in sorted(ranges):
        if result and start <= result[-1][1]:
            result[-1] = (result[-1][0], max(end, result[-1][1]))
        else:
            result.append((start, end))
    return result


def gaps(start, end, used):
    for a, b in sorted(used):
        if a >= end:
            break
        if start < a:
            yield start, a
        start = max(start, b)
    if start < end:
        yield start, end


def protected_windows(catalog, moments):
    """Map verified content to the trip's concatenated source clock."""
    offsets = {}
    offset = 0
    for source in catalog:
        offsets[source.sha256] = offset, source.duration_frames
        offset += source.duration_frames
    windows = []
    for number, moment in enumerate(moments, 1):
        if moment.sha256 not in offsets:
            raise ValueError(f"Source for moment {number} is missing or changed.")
        at, length = offsets[moment.sha256]
        if moment.end > length:
            raise ValueError(f"Moment {number} extends beyond the indexed video.")
        windows.append((at + moment.start, at + moment.end))
    return merged(windows)


def sample_windows(total, target, protected=()):
    """Reserve complete events, then sample evenly from the unused footage."""
    remaining = target - sum(b - a for a, b in protected)
    if remaining < 0:
        raise ValueError(f"Protected moments exceed the target by {-remaining} frames.")
    if not remaining:
        return list(protected)
    # Lay out the free ranges end to end. Distribute the slack independently
    # when a reservation leaves as little as one extra frame in the archive.
    free = list(gaps(0, total, protected))
    available = sum(b - a for a, b in free)
    if available < remaining:
        raise ValueError("Not enough available frames.")
    bins = max(1, remaining // (10 * FPS))
    windows = list(protected)
    for i in range(bins):
        left, right = i * available // bins, (i + 1) * available // bins
        length = (i + 1) * remaining // bins - i * remaining // bins
        start = left + (right - left - length) // 2
        if protected:
            start = i * remaining // bins + (2 * i + 1) * (available - remaining) // (2 * bins)
        offset = 0
        for a, b in free:
            lo = max(0, start - offset)
            hi = min(b - a, start + length - offset)
            if lo < hi:
                windows.append((a + lo, a + hi))
            offset += b - a
    return merged(windows)
