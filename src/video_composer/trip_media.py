"""Group local footage by recording dates and prepare selected JPEGs for OpenShot."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from bisect import bisect_left, bisect_right
from dataclasses import replace
from datetime import datetime

from .model import FPS, SCHEMA_VERSION, CutList, Scene, Source, validate_cut_list
from .verify import hash_file

PHOTO_FRAMES = FPS * 3
JPEG = {".jpg", ".jpeg"}


def probe_photo(tool, path):
    # Ask for one decoded frame. Do not interpret % in a filename as a sequence.
    raw = subprocess.check_output(
        [
            tool,
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-f",
            "image2",
            "-pattern_type",
            "none",
            "-c:v",
            "mjpeg",
            "-show_entries",
            "frame=width,height:frame_tags=DateTimeOriginal,DateTime",
            "-of",
            "json",
            str(path),
        ],
        stderr=subprocess.PIPE,
        timeout=30,
    )
    frames = json.loads(raw).get("frames", [])
    if len(frames) != 1 or not frames[0].get("width") or not frames[0].get("height"):
        raise ValueError("Unreadable JPEG")
    tags = frames[0].get("tags", {})
    day = None
    for key in ("DateTimeOriginal", "DateTime"):
        try:
            value = datetime.strptime(tags.get(key, ""), "%Y:%m:%d %H:%M:%S")
            if 1990 <= value.year <= datetime.now().year + 1:
                day = value.date().toordinal()
                break
        except ValueError:
            pass
    stat = path.stat()
    return Source(path, stat.st_size, stat.st_mtime_ns, PHOTO_FRAMES, False, capture_day=day)


def groups(media, choice, moments, target):
    """Group by day gaps without inventing corrected dates. Keep undated files separate."""
    if choice is None or not media:
        return media, {}
    days = sorted({s.capture_day for s in media if s.capture_day is not None})
    buckets = {}
    part = 1
    gaps = [b - a for a, b in zip(days, days[1:])]
    for i, day in enumerate(days):
        if i and gaps[i - 1] > 7:
            part += 1
        buckets[day] = part
    buckets[None] = part + 1 if days else 1
    by_group = {}
    for item in media:
        by_group.setdefault(buckets[item.capture_day], []).append(item)
    required = {m.sha256 for m in moments}
    pinned = {k for k, rows in by_group.items() if any(s.sha256 in required for s in rows)}
    sizes = {k: sum(s.duration_frames for s in rows) for k, rows in by_group.items()}
    if choice == "auto":
        # Keep every explicitly reserved event even when camera clocks disagree.
        selected = pinned or {max(sizes, key=lambda k: (sizes[k] >= target, sizes[k], -k))}
    elif choice == "all":
        selected = set(sizes)
    elif choice.isascii() and choice.isdigit() and int(choice) in sizes:
        selected = {int(choice)}
    else:
        raise ValueError("Unknown trip group. Choose a group number from the index or use --group all.")
    if not pinned.issubset(selected):
        raise ValueError("A protected moment falls outside this group. Use --group all.")
    included = [s for s in media if buckets[s.capture_day] in selected]
    if len(sizes) == 1:
        return included, {}
    summary = []
    for k in sorted(sizes):
        photos = sum(s.path.suffix.lower() in JPEG for s in by_group[k])
        summary.append(
            dict(
                group=k,
                videos=len(by_group[k]) - photos,
                photos=photos,
                frames=sizes[k],
                selected=k in selected,
                undated=by_group[k][0].capture_day is None,
            )
        )
    return included, dict(groups=summary, check_clock=any(gap >= 365 for gap in gaps))


def photo_plan(photos, target, available, protected):
    """Prefer a three-second picture every twenty seconds. Fill shortfalls if possible."""
    if not photos or protected >= target:
        return []
    room = target - protected
    normal = min(room // PHOTO_FRAMES, max(1, target // (20 * FPS)))
    needed = max(0, target - available)
    count = min(len(photos), max(normal, (needed + PHOTO_FRAMES - 1) // PHOTO_FRAMES))
    ordered = sorted(photos, key=lambda s: (s.capture_day or 0, s.resolved_path))
    return [
        (ordered[(2 * i + 1) * len(ordered) // (2 * count)], min(PHOTO_FRAMES, room - i * PHOTO_FRAMES))
        for i in range(count)
    ]


def render_photo(ffmpeg, photo, dest, motion, length):
    if hash_file(photo.path) != photo.sha256:
        raise ValueError("JPEG changed after indexing")
    size = "2560:1440" if motion else "1280:720"
    filters = (
        f"scale={size}:force_original_aspect_ratio=decrease:flags=lanczos,"
        f"pad={size}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p"
    )
    if motion:
        filters += (
            f",zoompan=z='1+0.04*on/{length}':x='(iw-iw/zoom)*0.55':"
            f"y='(ih-ih/zoom)/2':d={length}:s=1280x720:fps={FPS}"
        )
    else:
        filters += f",loop=loop={length - 1}:size=1:start=0,setpts=N/({FPS}*TB)"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-nostdin",
            "-n",
            "-protocol_whitelist",
            "file",
            "-f",
            "image2",
            "-pattern_type",
            "none",
            "-framerate",
            str(FPS),
            "-c:v",
            "mjpeg",
            "-i",
            str(photo.path),
            "-vf",
            filters,
            "-frames:v",
            str(length),
            "-an",
            "-map_metadata",
            "-1",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "16",
            "-pix_fmt",
            "yuv420p",
            str(dest),
        ],
        check=True,
        timeout=90,
    )
    if hash_file(photo.path) != photo.sha256:
        raise ValueError("JPEG changed during rendering")
    return Source(
        dest,
        dest.stat().st_size,
        dest.stat().st_mtime_ns,
        length,
        False,
        hash_file(dest),
        photo.capture_day,
    )


def restore_photo_clips(archive, folder, work, evidence):
    """Validate each original and local derivative. Copy into a fresh attempt only."""
    expected = archive._photo_plan()
    if len(evidence) != len(expected) or (folder / "photos").is_symlink():
        raise ValueError("invalid_pending_cut")
    if work:
        (work / "photos").mkdir(mode=0o700)
    clips, copies, updated = {}, {}, []
    for number, ((photo, length), row) in enumerate(zip(expected, evidence), 1):
        old = folder / "photos" / f"photo-{number:03d}.mp4"
        clip = Source.from_dict(row["clip"])
        if (clip.path != old or old.is_symlink() or not old.is_file()
                or row != dict(original=photo.to_dict(), clip=clip.to_dict(), mode=archive.photo_mode)
                or clip.has_audio or clip.duration_frames != length or clip.capture_day != photo.capture_day
                or old.stat().st_size != clip.size or old.stat().st_mtime_ns != clip.mtime_ns
                or hash_file(old) != clip.sha256
                or archive.guard.read_source(lambda: hash_file(photo.path)) != photo.sha256):
            raise ValueError("invalid_pending_cut")
        clips[str(old)] = clip
        if work:
            dest = work / "photos" / old.name
            with old.open("rb") as source, dest.open("xb") as target:
                shutil.copyfileobj(source, target)
            if hash_file(dest) != clip.sha256 or dest.stat().st_size != clip.size:
                raise ValueError("invalid_pending_cut")
            copy = replace(clip, path=dest, mtime_ns=dest.stat().st_mtime_ns)
            updated.append(dict(row, clip=copy.to_dict()))
            copies[str(old)] = copy
            archive.note_source(photo.path, "photo")
    return clips, copies, updated


def insert_photos(cut, plan, target, folder, ffmpeg, mode, *, guard=None):
    """Insert separate silent clips at shot boundaries, preserving reserved ranges."""
    folder.mkdir(mode=0o700)
    scenes = list(cut.scenes) if cut else []
    sources = list(cut.sources) if cut else []
    day = {s.resolved_path: s.capture_day for s in sources}
    dates = [day[s.source_path] or 10**9 for s in scenes]
    slots = {}
    evidence = []
    for i, (photo, length) in enumerate(plan, 1):
        dest = folder / f"photo-{i:03d}.mp4"
        if guard:
            with tempfile.TemporaryDirectory(dir=folder) as stage:
                temporary = Path(stage) / dest.name

                def render():
                    temporary.unlink(missing_ok=True)
                    return render_photo(ffmpeg, photo, temporary, mode == "motion", length)

                source = replace(guard.read_source(render, paths=(photo.path,)), path=dest)
                temporary.replace(dest)
        else:
            source = render_photo(ffmpeg, photo, dest, mode == "motion", length)
        sources.append(source)
        pos = round(i * len(scenes) / (len(plan) + 1))
        if photo.capture_day and dates == sorted(dates):
            pos = max(
                bisect_left(dates, photo.capture_day), min(pos, bisect_right(dates, photo.capture_day))
            )
        slots.setdefault(pos, []).append(Scene(str(dest), 0, length, 0, length, False))
        evidence.append(dict(original=photo.to_dict(), clip=source.to_dict(), mode=mode))
    result = []
    at = 0
    for i in range(len(scenes) + 1):
        for scene in slots.get(i, []) + scenes[i : i + 1]:
            result.append(
                replace(scene, timeline_in_frame=at, timeline_out_frame=at + scene.duration_frames)
            )
            at += scene.duration_frames
    combined = CutList(SCHEMA_VERSION, FPS, target, tuple(result), tuple(sources))
    validate_cut_list(combined)
    return combined, evidence
