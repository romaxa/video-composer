"""Resolve an optional travel subtitle from movie tags and a private place list."""
from __future__ import annotations

import math
import re
from datetime import datetime
from pathlib import Path

from .vision_provider import parse_json

# QuickTime writes signed decimal degrees followed by an optional altitude.
_LOCATION = re.compile(r"([+-][0-9]{2}(?:\.[0-9]+)?)([+-][0-9]{3}(?:\.[0-9]+)?)(?:[+-][0-9]+(?:\.[0-9]+)?)?/?")


def _places(path):
    try:
        rows = parse_json(Path(path).read_bytes())
        if not isinstance(rows, list):
            raise TypeError
        for row in rows:
            if not isinstance(row, dict) or row.keys() != {"name", "lat", "lon", "radius_km"}:
                raise ValueError
            name = row["name"]
            if (not isinstance(name, str) or not name.isprintable() or not name.strip()
                    or len(name) > 55 or not any(char.isalpha() for char in name)):
                raise ValueError
            for value in (row["lat"], row["lon"], row["radius_km"]):
                if type(value) not in (int, float) or not math.isfinite(value):
                    raise ValueError
            if abs(row["lat"]) > 90 or abs(row["lon"]) > 180 or row["radius_km"] <= 0:
                raise ValueError
        return rows
    except (OSError, OverflowError, TypeError, ValueError):
        raise ValueError("Invalid places file. Use a JSON array of name, lat, lon and radius_km records.") from None


def _nearest(tags, rows):
    for key in ("com.apple.quicktime.location.iso6709", "location", "location-eng"):
        for tag in tags:
            match = _LOCATION.fullmatch(tag.get(key, ""))
            if not match:
                continue
            lat, lon = map(float, match.groups())
            if abs(lat) > 90 or abs(lon) > 180:
                continue
            best, name = math.inf, ""
            for row in rows:
                a = math.sin(math.radians(row["lat"] - lat) / 2) ** 2
                b = math.sin(math.radians(row["lon"] - lon) / 2) ** 2
                h = a + math.cos(math.radians(lat)) * math.cos(math.radians(row["lat"])) * b
                km = 2 * 6371.0088 * math.asin(math.sqrt(min(1.0, h)))
                if km <= row["radius_km"] and km < best:
                    best, name = km, row["name"].strip()
            return name
    return ""


def _day(tags):
    for key in ("com.apple.quicktime.creationdate", "datetimeoriginal", "creation_time"):
        for tag in tags:
            value = tag.get(key)
            if not value:
                continue
            try:
                if key == "datetimeoriginal":
                    stamp = datetime.strptime(value, "%Y:%m:%d %H:%M:%S")
                else:
                    value = re.sub(r"([+-][0-9]{2})([0-9]{2})$", r"\1:\2", value)
                    # Python 3.9 and 3.10 need the explicit UTC offset.
                    stamp = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
                    if key == "creation_time" and stamp.tzinfo is None:
                        continue
            except ValueError:
                continue
            if 1990 <= stamp.year <= datetime.now().year + 1:
                return stamp.date().isoformat()
    return ""


def travel_subtitle(metadata: dict, places: Path | None = None) -> str:
    """Keep the camera's calendar day and show a location only via a local match."""
    video = next((s for s in metadata.get("streams", []) if s.get("codec_type") == "video"
                  and not s.get("disposition", {}).get("attached_pic")), {})
    tags = [
        {k.lower(): v.strip() for k, v in item.get("tags", {}).items() if isinstance(v, str)}
        for item in (metadata.get("format", {}), video)
    ]
    place = _nearest(tags, _places(places)) if places is not None else ""
    return " · ".join(x for x in (place, _day(tags)) if x)
