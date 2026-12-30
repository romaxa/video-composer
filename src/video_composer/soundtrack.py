"""Choose music from a private folder, audition matched excerpts and export a separate copy."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import subprocess
import sys
from collections import Counter
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from .finish import NTSC, _sound, check_mix_start, check_picture_start, finish, probe
from .music_analysis import analyze, score
from .music_gallery import gallery
from .preflight import DEFAULT_FFMPEG, DEFAULT_FFPROBE
from .verify import hash_file

THEMES = ("auto", "calm", "cinematic", "playful", "energetic", "balanced")
AUDIO = {".mp3", ".m4a", ".aac", ".wav", ".ogg", ".opus", ".flac", ".aiff", ".aif"}
EXCERPT = 24


def _save(path, data):
    with path.open("x", encoding="utf-8") as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump(data, stream, indent=2, allow_nan=False)
        stream.write("\n")


def _read(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 1048576:
        raise ValueError("Invalid local metadata file.")
    return json.loads(path.read_bytes())


def _topics(movie, sha, report):
    """Use the rendered copy's receipt first, then an exact source plan."""
    notes = movie.with_name("annotations.json")
    if report is None:
        try:
            report = _read(movie.with_name("result.json"))
        except (OSError, ValueError, RecursionError):
            report = None
    expected = sha
    if isinstance(report, dict) and report.get("status") == "verified" and report.get("sha256") == sha:
        expected = report["source_sha256"]
        if "topics" in report:
            topics = report["topics"]
            if not isinstance(topics, list) or not all(isinstance(t, str) for t in topics):
                return []
            return topics
        # Older receipts contain only the path passed to the annotation command.
        # Never substitute a different plan when that explicit file is missing.
        if "plan" in report:
            notes = Path(report["plan"])
            if not notes.is_absolute() and not notes.is_file():
                notes = movie.parent / notes
    plan = _read(notes)
    if plan["source_sha256"] != expected:
        return []
    return [row.get("emoji") for row in plan["cues"]]


def _theme(movie, sha, cues=None):
    """Only trust cues associated with this exact movie. Never use its filename."""
    try:
        topics = _topics(movie, sha, cues)
        groups = {
            "energetic": ("🎆", "🎇", "🎉", "🎿", "🏂", "🏅", "🚲"),
            "calm": ("🌊", "🛶", "🌲", "⛵", "🌅", "🏖️", "🌿", "🌧️", "🏊"),
            "playful": ("🏡", "🏘️", "🛠️", "🚗", "🐾", "🍽️", "🌸"),
            "cinematic": ("🏔️", "🏙️", "✈️", "🏛️", "🚆", "☁️", "🏕️"),
        }
        counts = Counter(key for topic in topics for key, icons in groups.items() if topic in icons)
        return counts.most_common(1)[0][0] if counts else "balanced"
    except (OSError, KeyError, ValueError, TypeError, AttributeError, RecursionError):
        return "balanced"


def _identity(path):
    s = path.stat()
    values = [str(path), s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns]
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def _cached_features(data):
    """Ignore invalid measurements instead of dropping a playable recording."""
    if not isinstance(data, dict) or data.get("version") != 1:
        return None
    f = data.get("features")
    if not isinstance(f, dict) or len(f) != 12:
        return None
    if not all(isinstance(f.get(k), str) and len(f[k]) <= 200 for k in ("title", "artist", "genre")):
        return None
    if "instrumental" not in f or (f["instrumental"] is not None and type(f["instrumental"]) is not bool):
        return None
    if f.get("bpm_source") not in ("unknown", "estimate", "tag"):
        return None

    def valid(key, low, high):
        x = f.get(key)
        return type(x) in (int, float) and low <= x <= high and math.isfinite(x)

    if not valid("duration", 0, sys.float_info.max) or not f["duration"] or not valid("db", -65, 0):
        return None
    if not all(valid(k, 0, 1) for k in ("energy", "brightness", "dynamics", "bpm_confidence")):
        return None
    if "bpm" not in f or (f["bpm"] is not None and not valid("bpm", 30, 300)):
        return None
    return f


def _measure(path, cache, ffmpeg, ffprobe):
    key = _identity(path)
    dest = cache / (key + ".json") if cache else None
    if dest and dest.is_file():
        try:
            features = _cached_features(_read(dest))
        except (ValueError, OSError, RecursionError):
            features = None
        if features is not None:
            return features, key, True
    data = analyze(path, ffmpeg, ffprobe)
    if key != _identity(path):
        raise ValueError("Music changed during analysis.")
    if dest:
        with TemporaryDirectory(dir=cache, prefix="cache-") as tmp:
            entry = Path(tmp) / "features.json"
            _save(entry, {"version": 1, "features": data})
            os.replace(entry, dest)
    return data, key, False


def _pool(root, limit):
    items = []
    for base, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in names:
            path = Path(base) / name
            if (
                not name.startswith(".")
                and path.suffix.lower() in AUDIO
                and not path.is_symlink()
                and path.is_file()
            ):
                items.append(path)
    # Distribute a bounded sample across folders, including small collections.
    items.sort(key=lambda p: hashlib.sha256(os.fsencode(p.relative_to(root))).digest())
    return items[:limit] if limit else items


def _playable_intro(path, duration, seconds, preview_seconds, ffmpeg):
    """Check the opening separately from the interior sample used for ranking."""
    ratio = duration / seconds
    speed = ratio if 0.9 <= ratio <= 1.1 else 1
    # A short track loops. Decode at most one pass, before any tempo change.
    span = min(duration, preview_seconds * speed)
    try:
        pcm = subprocess.check_output(
            [str(ffmpeg), "-v", "error", "-nostdin", "-xerror", "-protocol_whitelist", "file",
             "-threads", "1", "-vn", "-sn", "-dn", "-i", str(path), "-map", "0:a:0",
             "-t", f"{span:.6f}", "-ar", "8000", "-ac", "1", "-f", "s16le", "-"],
            stderr=subprocess.DEVNULL, timeout=20,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return False
    # Compressed audio can include a small amount of encoder padding.
    return len(pcm) >= 2 * 8000 * max(span - 0.06, span * 0.9)


def _choose(paths, theme, seconds, count, instrumental, cache, ffmpeg, ffprobe, *, preview_seconds=0):
    if cache:
        cache.mkdir(mode=0o700, exist_ok=True, parents=True)
    ranked = []
    reused = skipped = 0
    for path in paths:
        try:
            f, key, hit = _measure(path, cache, ffmpeg, ffprobe)
            reused += int(hit)
            if instrumental and f["instrumental"] is not True:
                continue
            rank = score(f, theme, seconds)
        except (OSError, KeyError, ValueError, TypeError):
            skipped += 1
            continue
        ranked.append((rank, path, key, f))
    chosen, artists, seen, labels = [], set(), set(), set()
    # Prefer different artists, then fill remaining seats with other recordings.
    for pass_no in (1, 2):
        for rank, path, key, f in sorted(ranked, key=lambda r: (-r[0], r[1])):
            artist = f["artist"].casefold()
            label = (artist, f["title"].casefold())
            if pass_no == 1 and artist and artist in artists:
                continue
            if label[1] and label in labels:
                continue
            digest = hash_file(path)
            if _identity(path) != key:
                raise ValueError("A selected recording changed. Refresh the library.")
            if digest in seen:
                continue
            seen.add(digest)
            if preview_seconds and not _playable_intro(path, f["duration"], seconds, preview_seconds, ffmpeg):
                if _identity(path) != key:
                    raise ValueError("A selected recording changed. Refresh the library.")
                skipped += 1
                continue
            labels.add(label)
            artists.add(artist)
            number = len(chosen) + 1
            # Match approximate excerpt levels while leaving headroom for peaks.
            gain = round(max(-18, min(6, -20 - f["db"])), 2)
            chosen.append(
                {
                    **f,
                    "music": str(path),
                    "music_sha256": digest,
                    "music_db": gain,
                    "score": rank,
                    "number": number,
                    "preview": f"preview-{number:02d}.mp4",
                }
            )
            if len(chosen) == count:
                break
        if len(chosen) == count:
            break
    if not chosen:
        raise ValueError("No usable tracks. Check the library, scan limit and instrumental tags.")
    return chosen, {"examined": len(paths), "cached": reused, "skipped": skipped}


def _duration(info):
    v = next((s for s in info["streams"] if s["codec_type"] == "video"), {})
    if (
        v.get("avg_frame_rate") not in ("30/1", str(NTSC))
        or v.get("r_frame_rate") != v["avg_frame_rate"]
        or not v.get("nb_frames")
    ):
        raise ValueError("Choose a 30 fps or 30000/1001 fps constant-rate movie.")
    frames, rate = int(v["nb_frames"]), Fraction(v["avg_frame_rate"])
    if frames <= 0:
        raise ValueError("Movie has no frames.")
    check_picture_start(info, v)
    return frames, rate


def _preview(movie, work, choices, frames, fps, ffmpeg, ffprobe):
    """Encode the picture once. Every option uses the tempo of the full-length mix."""
    n = min(frames, round(EXCERPT * fps))
    length = float(n / fps)
    cmd = [str(ffmpeg), "-v", "error", "-nostdin", "-n", "-xerror", "-protocol_whitelist", "file"]
    with TemporaryDirectory(dir=work, prefix="compare-") as scratch:
        proxy = Path(scratch) / "picture.mp4"
        subprocess.run(
            cmd
            + [
                "-threads",
                "6",
                "-i",
                str(movie),
                "-map",
                "0:v:0",
                "-an",
                "-frames:v",
                str(n),
                "-vf",
                (
                    "scale=w='min(1280,iw)':h='min(720,ih)':"
                    "force_original_aspect_ratio=decrease:force_divisible_by=2"
                ),
                "-map_metadata",
                "-1",
                "-map_chapters",
                "-1",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "18",
                "-pix_fmt",
                "yuv420p",
                str(proxy),
            ],
            check=True,
            stderr=subprocess.PIPE,
        )
        for option in choices:
            track = Path(option["music"])
            temp = Path(scratch) / option["preview"]
            ratio = option["duration"] / float(frames / fps)
            graph = []
            _sound(graph, [], True, ratio if 0.9 <= ratio <= 1.1 else 1, length, option["music_db"])
            loop = ["-stream_loop", "-1"] if ratio < 0.9 else []
            subprocess.run(
                cmd
                + [
                    "-i",
                    str(proxy),
                    *loop,
                    "-threads",
                    "1",
                    "-protocol_whitelist",
                    "file",
                    "-vn",
                    "-sn",
                    "-dn",
                    "-i",
                    str(track),
                    "-filter_complex",
                    ";".join(graph),
                    "-map",
                    "0:v:0",
                    "-map",
                    "[audio]",
                    "-map_metadata",
                    "-1",
                    "-map_chapters",
                    "-1",
                    "-c:v",
                    "copy",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "192k",
                    "-ar",
                    "48000",
                    "-ac",
                    "2",
                    "-movflags",
                    "+faststart",
                    str(temp),
                ],
                check=True,
                stderr=subprocess.PIPE,
            )
            info = probe(ffprobe, temp)
            if (
                _duration(info) != (n, fps)
                or len(info["streams"]) != 2
                or info["streams"][1]["codec_type"] != "audio"
                or abs(float(info["streams"][1]["duration"]) - length) > 0.04
                or hash_file(track) != option["music_sha256"]
            ):
                raise ValueError("Preview timing or soundtrack verification failed.")
            check_mix_start(*info["streams"])
            temp.chmod(0o600)
            option["preview_sha256"] = hash_file(temp)
            os.link(temp, work / option["preview"])


def select(work, number, ffmpeg=DEFAULT_FFMPEG, ffprobe=DEFAULT_FFPROBE):
    root = Path(work).expanduser().resolve(strict=True)
    plan = _read(root / "choices.json")
    if (
        not isinstance(plan, dict)
        or plan.get("version") != 1
        or type(number) is not int
        or not isinstance(plan.get("choices"), list)
        or not 1 <= number <= len(plan["choices"]) <= 6
    ):
        raise ValueError("Choose an available track number.")
    item = plan["choices"][number - 1]
    if not isinstance(item, dict) or type(item.get("number")) is not int or item["number"] != number:
        raise ValueError("Unexpected track number.")
    preview = root / f"preview-{number:02d}.mp4"
    if (
        item.get("preview") != preview.name
        or not item.get("preview_sha256")
        or preview.is_symlink()
        or not preview.is_file()
        or hash_file(preview) != item["preview_sha256"]
    ):
        raise ValueError("The preview changed. Make a new comparison.")
    return _render(root, plan, item, ffmpeg, ffprobe)


def _render(root, plan, item, ffmpeg, ffprobe):
    number = item["number"]
    output = root / f"scored-{number:02d}.mp4"
    recipe = {
        "source_sha256": plan["source_sha256"],
        "music": item["music"],
        "music_sha256": item["music_sha256"],
        "music_db": item["music_db"],
    }
    with TemporaryDirectory(dir=root, prefix="mix-") as folder:
        p = Path(folder) / "finish.json"
        _save(p, recipe)
        result = finish(plan["movie"], output, p, ffmpeg, ffprobe)
    return {
        "status": "verified",
        "selected": number,
        "output": result["output"],
        "frames": result["frames"],
        "sha256": hash_file(output),
    }


def add_options(parser):
    parser.add_argument("--music", help="auto for a local library or a single authorized audio file")
    parser.add_argument("--music-library", type=Path, help="local or mounted audio folder for --music auto")
    parser.add_argument(
        "--music-theme", choices=THEMES, default="auto", help="default uses matching annotation cues"
    )
    parser.add_argument("--music-preview", type=int, choices=range(7), help="1–6 excerpts or 0 for a full mix")
    parser.add_argument("--music-instrumental", action="store_true", help="require an explicit instrumental tag")
    parser.add_argument("--music-limit", type=int, default=120, help="limit tracks examined, 0 for all")
    parser.add_argument("--music-cache", type=Path, help="optional private directory for reusing measurements")


def check_options(args):
    if not args.music:
        if (
            args.music_library
            or args.music_theme != "auto"
            or args.music_preview is not None
            or args.music_instrumental
            or args.music_limit != 120
            or args.music_cache
        ):
            raise ValueError("Specify --music auto or --music FILE.")
        return
    if (args.music == "auto") != bool(args.music_library):
        raise ValueError("Use --music auto with --music-library DIR, or --music FILE alone.")
    if args.music_limit < 0:
        raise ValueError("Use a nonnegative music limit.")
    if getattr(args, "finish", None):
        raise ValueError("Use scripts/soundtrack separately after finishing. A score replaces the camera mix.")


def deliver(args, movie, work, ffmpeg=DEFAULT_FFMPEG, ffprobe=DEFAULT_FFPROBE, *, cues=None):
    check_options(args)
    movie = Path(movie).expanduser().resolve(strict=True)
    root = Path(work).expanduser().absolute()
    if os.path.lexists(root):
        raise ValueError("Use a fresh soundtrack folder or --select on a saved comparison.")
    cache = args.music_cache.expanduser().resolve() if args.music_cache else None
    if cache and (cache == root.resolve() or root.resolve() in cache.parents):
        raise ValueError("Choose a cache outside the new soundtrack folder.")
    frames, fps = _duration(probe(ffprobe, movie))
    sha = hash_file(movie)
    theme = _theme(movie, sha, cues) if args.music_theme == "auto" else args.music_theme
    count = args.music_preview
    if args.music == "auto":
        library = args.music_library.expanduser().resolve(strict=True)
        if (
            not library.is_dir()
            or library in root.resolve().parents
            or (cache and (library == cache or library in cache.parents))
        ):
            raise ValueError("Choose a music folder separate from the output and cache.")
        paths = _pool(library, args.music_limit)
        if count is None:
            count = 3
    else:
        paths = [Path(args.music).expanduser().resolve(strict=True)]
    # Only library previews can substitute a recording. Keep single-track and
    # full-length exports strict, and never hide errors from the shared encoder.
    preview_frames = min(frames, round(EXCERPT * fps)) if count and args.music == "auto" else 0
    choices, stats = _choose(
        paths, theme, float(frames / fps), count or 1, args.music_instrumental, cache, ffmpeg, ffprobe,
        preview_seconds=float(preview_frames / fps),
    )
    root.mkdir(mode=0o700, parents=True)
    if count:
        _preview(movie, root, choices, frames, fps, ffmpeg, ffprobe)
    if hash_file(movie) != sha:
        raise ValueError("The movie changed during comparison.")
    plan = {"version": 1, "movie": str(movie), "source_sha256": sha, "theme": theme, "choices": choices, **stats}
    _save(root / "choices.json", plan)
    if not count:
        return _render(root, plan, choices[0], ffmpeg, ffprobe)
    index = root / "index.html"
    with index.open("x", encoding="utf-8") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(gallery(choices, theme))
    return {"status": "previewed", "previews": len(choices), "theme": theme, "output": str(index), **stats}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("movie", nargs="?", type=Path)
    parser.add_argument("--work", required=True, type=Path)
    parser.add_argument("--select", type=int, choices=range(1, 7), help="render one reviewed option")
    parser.add_argument("--ffmpeg", default=DEFAULT_FFMPEG)
    parser.add_argument("--ffprobe", default=DEFAULT_FFPROBE)
    add_options(parser)
    args = parser.parse_args(argv)
    try:
        check_options(args)
        if args.select is not None:
            if args.movie or args.music:
                parser.error("--select reads the movie and music from the saved comparison.")
            result = select(args.work, args.select, args.ffmpeg, args.ffprobe)
        else:
            if not args.music or not args.movie:
                parser.error("Supply a movie and --music, or use --select N.")
            result = deliver(args, args.movie, args.work, args.ffmpeg, args.ffprobe)
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f"Soundtrack error: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0
