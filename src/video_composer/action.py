"""Check confirmed action against a cut list and optionally review nearby movement."""

from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from .archive import read
from .model import FPS, CutList
from .moments import parse_moments
from .motion import scan
from .preflight import DEFAULT_FFMPEG, DEFAULT_FFPROBE


@dataclass(frozen=True)
class Take:
    path: Path
    sha256: str
    start: int
    end: int
    changed_speed: tuple = ()


def _frame(value):
    if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
        raise ValueError("Invalid source time.")
    return round(value * FPS)


def _speed_changes(plan, scene, start, end):
    # Prepared split-screen projects describe trims on the original source clock.
    if "speed_segments" in scene:
        position, count, changed = start, 0, []
        for part in scene["speed_segments"]:
            a, b, step = part["src_frame"], part["source_end_exclusive"], part["step"]
            if a != position or b <= a or step < 1:
                raise ValueError("Invalid speed map.")
            position = b
            count += len(range(a, b, step))
            if step != 1:
                changed.append((a, b))
        if count != scene["frames"] or position != end:
            raise ValueError("Speed map does not match trim.")
        return tuple(changed)
    slow = plan.get("half_speed", {})
    if slow and slow["clip"] == scene["number"]:
        return ((_frame(slow["original_start"]), _frame(slow["original_end"])),)
    if abs(end - start - scene["frames"]) > 1:
        raise ValueError("Cannot verify an unexplained change of speed.")
    return ()


def takes(plan):
    """Read native cut lists and the short montage's explicit per-angle trims."""
    if plan.get("fps") != FPS or not plan.get("scenes"):
        raise ValueError("Expected a 30 fps cut list with scenes.")
    if "sources" in plan:
        cut = CutList.from_dict(plan)
        keys = {s.resolved_path: s.sha256 for s in cut.sources}
        for scene in cut.scenes:
            yield Take(
                Path(scene.source_path),
                keys[scene.source_path],
                scene.source_in_frame,
                scene.source_out_frame,
            )
        return
    for scene in plan["scenes"]:
        for source in scene["sources"]:
            if source["kind"] == "photo":
                continue
            if source["kind"] != "video" or not {"hash", "end"} <= source.keys():
                raise ValueError("Expected a native cut list or video angles with hash, offset and end.")
            a, b = _frame(source["offset"]), _frame(source["end"])
            if b <= a:
                raise ValueError("Empty source trim.")
            yield Take(Path(source["src"]), source["hash"], a, b, _speed_changes(plan, scene, a, b))


def coverage(clips, moment):
    """Require one continuous normal-speed take. Fragments can be reordered."""
    matching = [t for t in clips if t.sha256 == moment.sha256]
    overlaps = [t for t in matching if t.start < moment.end and moment.start < t.end]
    complete = [t for t in overlaps if t.start <= moment.start and moment.end <= t.end]
    if not overlaps:
        return "missing"
    if not complete:
        return "partial"
    for take in complete:
        if not any(a < moment.end and b > moment.start for a, b in take.changed_speed):
            return "covered"
    return "retimed"


def check(plan, moments=(), *, cache=None, ffmpeg=DEFAULT_FFMPEG, ffprobe=DEFAULT_FFPROBE):
    clips = list(takes(plan))
    groups = defaultdict(list)
    for clip in clips:
        if not clip.path.is_absolute() or not re.fullmatch("[0-9a-f]{64}", clip.sha256 or ""):
            raise ValueError("Expected absolute original paths and complete source hashes.")
        groups[clip.path, clip.sha256].append((clip.start, clip.end))
    results = [
        {"sha256": m.sha256, "start_frame": m.start, "end_frame": m.end, "status": coverage(clips, m)}
        for m in moments
    ]
    report = {"schema_version": 1, "fps": FPS, "videos": len(groups), "moments": results}
    if cache is not None:
        if cache.is_symlink():
            raise ValueError("Choose a private local cache folder.")
        cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        report["motion"] = [
            scan(path, key, used, cache, ffmpeg, ffprobe) for (path, key), used in groups.items()
        ]
        ranges = [span for row in report["motion"] for span in row["review_s"]]
        report["summary"] = {
            "scanned_s": round(sum(row["scanned_s"] for row in report["motion"]), 3),
            "reused_windows": sum(row["reused_windows"] for row in report["motion"]),
            "review_ranges": len(ranges),
            "review_s": round(sum(b - a for a, b in ranges), 3),
        }
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cut_list", type=Path)
    parser.add_argument("--keep", type=Path, help="same local moments file as scripts/trip --keep")
    parser.add_argument(
        "--motion", action="store_true", help="scan the original videos around the selected trims"
    )
    parser.add_argument("--cache", type=Path, default=Path.home() / "Movies/video-composer/action-cache")
    parser.add_argument("--ffmpeg", default=DEFAULT_FFMPEG)
    parser.add_argument("--ffprobe", default=DEFAULT_FFPROBE)
    args = parser.parse_args(argv)
    if not args.keep and not args.motion:
        parser.error("Choose --keep, --motion or both.")
    try:
        moments = parse_moments(read(args.keep)) if args.keep else ()
        result = check(
            read(args.cut_list),
            moments,
            cache=args.cache if args.motion else None,
            ffmpeg=args.ffmpeg,
            ffprobe=args.ffprobe,
        )
        print(json.dumps(result, indent=2))
        return 2 if any(m["status"] != "covered" for m in result["moments"]) else 0
    except ImportError:
        print("Motion review needs local opencv-python-headless and numpy.", file=sys.stderr)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        OverflowError,
        RuntimeError,
        subprocess.SubprocessError,
    ) as error:
        print(f"Cannot check action. {error}", file=sys.stderr)
    return 1
