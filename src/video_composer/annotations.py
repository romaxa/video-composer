"""Opt-in, local movie annotations. Keep the cut, plan and viewing copy separate."""

from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
import unicodedata
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from .finish import CORNERS, probe
from .preflight import DEFAULT_FFMPEG, DEFAULT_FFPROBE
from .verify import hash_file
from .vision_provider import parse_json

MODES = ("off", "titles", "emoji", "both")
STYLES = ("minimal", "cinematic", "playful", "travel")
MAX_CUES = 100


def _text(value, limit):
    if (
        not isinstance(value, str)
        or len(value) > limit
        or any(unicodedata.category(c)[0] == "C" for c in value)
    ):
        raise ValueError(f"Use a single line of up to {limit} printable characters.")
    return value.strip()


def _number(value):
    if type(value) not in (float, int) or not 0 <= value <= 86400 or not math.isfinite(value):
        raise ValueError("Use finite, nonnegative cue times in seconds.")
    return value


def validate_plan(plan, sha, frames, fps, mode):
    """Validate the entire plan even when rendering only one of its layers."""
    from .annotation_vision import EMOJI

    if (
        not isinstance(plan, dict)
        or set(plan) != {"schema_version", "source_sha256", "style", "cues"}
        or type(plan["schema_version"]) is not int
        or plan["schema_version"] != 1
        or plan["style"] not in STYLES
        or mode not in MODES[1:]
    ):
        raise ValueError("Invalid annotation plan, style or mode.")
    if plan["source_sha256"] != sha:
        raise ValueError("This annotation plan belongs to a different movie.")
    if not isinstance(plan["cues"], list) or not 1 <= len(plan["cues"]) <= MAX_CUES:
        raise ValueError(f"Expected 1 to {MAX_CUES} confident cues. Review the footage or supply a plan.")
    result = []
    last = 0
    for row in plan["cues"]:
        if not isinstance(row, dict) or row.keys() - {
            "at",
            "duration",
            "corner",
            "title",
            "emoji",
            "subtitle",
        }:
            raise ValueError("Unknown annotation fields.")
        at = _number(row.get("at"))
        duration = _number(row.get("duration", 3))
        start, end = round(at * fps), round((at + duration) * fps)
        if start < last or end > frames or not 0.5 <= duration <= 15 or end - start < 3:
            raise ValueError("Cues must be ordered, disjoint, inside the film and 0.5 to 15 seconds long.")
        last = end
        corner = row.get("corner", "bottom-left")
        title = _text(row.get("title", ""), 56)
        subtitle = _text(row.get("subtitle", ""), 70)
        emoji = row.get("emoji", "")
        if corner not in CORNERS or not isinstance(emoji, str) or (emoji and emoji not in EMOJI):
            raise ValueError("Choose a supported emoji and corner.")
        if (not title and not emoji) or (subtitle and not title):
            raise ValueError("A cue needs a title or emoji. Subtitles require a title.")
        if mode == "titles":
            emoji = ""
        elif mode == "emoji":
            title = subtitle = ""
        if title or emoji:
            result.append(
                {
                    "start": start,
                    "end": end,
                    "title": title,
                    "emoji": emoji,
                    "subtitle": subtitle,
                    "corner": corner,
                }
            )
    if not result:
        raise ValueError("No cues match this annotation mode.")
    return result


def _media(info):
    video = [s for s in info["streams"] if s["codec_type"] == "video"]
    if len(video) != 1 or not video[0].get("nb_frames"):
        raise ValueError("Use a constant-rate MP4 with one video track and a known frame count.")
    v = video[0]
    try:
        rate = Fraction(v["avg_frame_rate"])
        frames = int(v["nb_frames"])
        same_rate = rate == Fraction(v["r_frame_rate"])
    except (KeyError, ValueError, ZeroDivisionError):
        raise ValueError("Invalid video frame rate or count.") from None
    if not same_rate or not 12 <= rate <= 120 or frames <= 0:
        raise ValueError("Use a constant frame rate between 12 and 120 fps.")
    # The overlay clock starts at frame zero. Copied audio retains its offset
    # from the container start, so a delayed first picture would lose sync.
    origin = float(info.get("format", {}).get("start_time", 0))
    if not abs(float(v.get("start_time", origin)) - origin) <= 1 / rate:
        raise ValueError("Use a movie whose video starts on the movie clock.")
    if (
        v["width"] % 2
        or v["height"] % 2
        or v.get("pix_fmt") not in ("yuv420p", "yuvj420p")
        or v.get("color_transfer") in ("smpte2084", "arib-std-b67")
        or any(d.get("rotation") for d in v.get("side_data_list", []))
    ):
        raise ValueError("Use an upright SDR 8-bit 4:2:0 export with even dimensions.")
    audio = [
        (s["codec_name"], s.get("channels"), s.get("sample_rate"))
        for s in info["streams"]
        if s["codec_type"] == "audio"
    ]
    return frames, rate, v["width"], v["height"], audio


def _audio_clock(info):
    video = next(s for s in info["streams"] if s["codec_type"] == "video")
    start = float(video.get("start_time", 0))
    for s in info["streams"]:
        if s["codec_type"] == "audio":
            yield float(s.get("start_time", 0)) - start, float(s.get("duration", 0))


def _render(source, movie, media, cues, style, ffmpeg, encoder):
    from .annotation_tile import render_tile

    _frames, fps, width, height, _ = media
    args = [
        str(ffmpeg),
        "-nostdin",
        "-v",
        "error",
        "-xerror",
        "-n",
        "-threads",
        "5",
        "-protocol_whitelist",
        "file",
        "-i",
        str(source),
    ]
    # All times derive from one frame clock, including for 30000/1001 exports.
    graph = [f"[0:v]settb={fps.denominator}/{fps.numerator},setpts=N[base0]"]
    for i, cue in enumerate(cues):
        tile = movie.parent / f"cue-{i:03}.png"
        render_tile(tile, width, height, cue["title"], cue["emoji"], style, cue["subtitle"])
        args.extend(["-framerate", str(fps), "-i", str(tile)])
        start, end = cue["start"], cue["end"]
        count = end - start
        fade = min(round(fps * 0.25), count // 3)
        corner = cue["corner"]
        x = "W*0.05" if corner.endswith("left") else "W*0.95-w"
        y = "H*0.05" if corner.startswith("top") else "H*0.95-h"
        graph.extend(
            [
                (
                    f"[{i + 1}:v]format=rgba,tpad=stop_mode=clone:stop={count - 1},"
                    f"fade=t=in:s=0:n={fade}:alpha=1,fade=t=out:s={count - fade}:n={fade}:alpha=1,"
                    f"setpts=N+{start}[cue{i}]"
                ),
                (
                    f"[base{i}][cue{i}]overlay=x={x}:y={y}:eof_action=pass:repeatlast=0:"
                    f"enable='between(n,{start},{end - 1})'[base{i + 1}]"
                ),
            ]
        )
    args.extend(
        [
            "-filter_complex_threads",
            "3",
            "-filter_complex",
            ";".join(graph),
            "-map",
            f"[base{len(cues)}]",
            "-map",
            "0:a?",
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-c:a",
            "copy",
            "-c:v",
            encoder,
            "-pix_fmt",
            "yuv420p",
        ]
    )
    if encoder == "libx264":
        args.extend(["-preset", "veryfast", "-crf", "17", "-threads", "8"])
    else:
        args.extend(["-b:v", str(round(width * height * fps / 5))])
    args.extend(["-movflags", "+faststart", str(movie)])
    subprocess.run(args, check=True, stderr=subprocess.PIPE)


def _save_plan(dest, plan):
    with TemporaryDirectory(dir=dest.parent, prefix="plan-") as folder:
        tmp = Path(folder) / "annotations.json"
        tmp.write_text(json.dumps(plan, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.chmod(0o600)
        os.link(tmp, dest)


def annotate(
    source,
    output,
    *,
    mode,
    style=None,
    profile=None,
    plan_path=None,
    plan_only=False,
    places=None,
    max_calls=30,
    encoder="libx264",
    ffmpeg=DEFAULT_FFMPEG,
    ffprobe=DEFAULT_FFPROBE,
):
    """Generate or reuse a hash-bound plan and publish only a verified, new copy."""
    if mode == "off":
        return {"status": "off"}
    if (
        mode not in MODES
        or (style is not None and style not in STYLES)
        or encoder not in ("libx264", "h264_videotoolbox")
    ):
        raise ValueError("Invalid mode, style or encoder.")
    if (profile is None) == (plan_path is None) or (plan_path and (plan_only or places)):
        raise ValueError("Choose one local annotation profile or an existing plan.")
    if places and (style != "travel" or mode == "emoji"):
        raise ValueError("Use --places only with travel titles.")
    source = Path(source).expanduser().resolve(strict=True)
    output = Path(output).expanduser().absolute()
    if output.suffix.lower() != ".mp4" or (not plan_only and os.path.lexists(output)):
        raise ValueError("Choose a fresh MP4 output.")
    plan_file = Path(plan_path).expanduser() if plan_path else output.with_name("annotations.json")
    if not plan_path and os.path.lexists(plan_file):
        raise ValueError("Preserve annotations.json. Reuse it with --plan or choose another output folder.")
    info = probe(ffprobe, source)
    media = _media(info)
    frames, fps, width, height, _ = media
    sha = hash_file(source)
    if plan_path:
        if plan_file.stat().st_size > 131072:
            raise ValueError("Oversized annotation plan.")
        plan = parse_json(plan_file.read_bytes())
    else:
        from .annotation_travel import travel_subtitle
        from .annotation_vision import generate_cues

        style = style or "cinematic"
        sub = travel_subtitle(info, places) if style == "travel" and mode != "emoji" else ""
        cues = generate_cues(source, float(frames / fps), style, profile, str(ffmpeg), max_calls)
        if sub and cues:
            cues[0]["subtitle"] = sub
        plan = {"schema_version": 1, "source_sha256": sha, "style": style, "cues": cues}
    cues = validate_plan(plan, sha, frames, fps, mode)
    output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not plan_path:
        if hash_file(source) != sha:
            raise ValueError("Movie changed during analysis.")
        _save_plan(plan_file, plan)
    summary = {
        "status": "planned",
        "plan": str(plan_file.absolute()),
        # Keep the actual plan's topics even if the user edits the plan later.
        # A titles-only render can still use its underlying topic suggestions.
        "topics": [row["emoji"] for row in plan["cues"] if row.get("emoji")],
        "cues": len(cues),
        "style": style or plan["style"],
        "mode": mode,
        "source_sha256": sha,
        "frames": frames,
        "fps": str(fps),
        "width": width,
        "height": height,
    }
    if plan_only:
        return summary
    with TemporaryDirectory(dir=output.parent, prefix="render-") as folder:
        movie = Path(folder) / "copy.mp4"
        _render(source, movie, media, cues, summary["style"], ffmpeg, encoder)
        result = probe(ffprobe, movie)
        if _media(result) != media or hash_file(source) != sha:
            raise ValueError("Movie changed, or output timing, dimensions or audio differ.")
        for (at, length), (new_at, new_length) in zip(_audio_clock(info), _audio_clock(result)):
            if not (abs(at - new_at) <= 0.01 and abs(length - new_length) <= 0.04):
                raise ValueError("The copied audio timing changed.")
        movie.chmod(0o600)
        summary.update(status="verified", mp4_path=str(output), sha256=hash_file(movie))
        os.link(movie, output)
    return summary


def add_options(parser, standalone=False):
    parser.add_argument(
        "--annotations",
        choices=MODES,
        default="both" if standalone else "off",
        help="separate viewing copy with scene annotations",
    )
    parser.add_argument(
        "--annotation-style", choices=STYLES, help="default cinematic or the style in a saved plan"
    )
    parser.add_argument(
        "--annotation-profile", type=Path, help="local Ollama vision profile for generating cues"
    )
    parser.add_argument("--annotation-max-calls", type=int, default=30, help="includes two model checks")
    parser.add_argument("--places", type=Path, help="private list of named GPS areas for travel titles")
    if standalone:
        parser.add_argument("--plan", type=Path, help="render from a saved annotations.json without a model")
        parser.add_argument(
            "--plan-only", action="store_true", help="write editable annotations.json without rendering"
        )
        parser.add_argument("--encoder", choices=("libx264", "h264_videotoolbox"), default="libx264")


def check_options(args):
    if args.annotations == "off":
        return
    plan = getattr(args, "plan", None)
    if bool(args.annotation_profile) == bool(plan):
        raise ValueError("Specify --annotation-profile for generation or use scripts/annotate with --plan.")
    if not plan and args.annotation_max_calls < 3:
        raise ValueError("Allow at least three annotation calls.")
    if args.places and (args.annotation_style != "travel" or args.annotations == "emoji" or plan):
        raise ValueError("Use --places only when generating travel titles.")


def deliver(args, source, output, ffmpeg=DEFAULT_FFMPEG, ffprobe=DEFAULT_FFPROBE):
    check_options(args)
    return annotate(
        source,
        output,
        mode=args.annotations,
        style=args.annotation_style,
        profile=args.annotation_profile,
        max_calls=args.annotation_max_calls,
        places=args.places,
        plan_path=getattr(args, "plan", None),
        plan_only=getattr(args, "plan_only", False),
        encoder=getattr(args, "encoder", "libx264"),
        ffmpeg=ffmpeg,
        ffprobe=ffprobe,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("movie", type=Path)
    parser.add_argument("--output", type=Path, help="new MP4, defaults to annotated.mp4 beside the input")
    parser.add_argument("--ffmpeg", default=DEFAULT_FFMPEG)
    parser.add_argument("--ffprobe", default=DEFAULT_FFPROBE)
    add_options(parser, standalone=True)
    args = parser.parse_args(argv)
    try:
        result = deliver(
            args, args.movie, args.output or args.movie.with_name("annotated.mp4"), args.ffmpeg, args.ffprobe
        )
    except (ValueError, OSError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Annotation error: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0
