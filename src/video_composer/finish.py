"""Optional delivery pass. The editing master is never altered."""

from __future__ import annotations

import csv
import json
import math
import os
import re
import subprocess
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from .model import FPS
from .preflight import DEFAULT_FFMPEG, DEFAULT_FFPROBE
from .verify import _channel_rms, hash_file

RATE = 48000
NTSC = Fraction(30000, 1001)
# Only positive or scenic cues. A fall by itself is deliberately not a reaction.
GLYPHS = {
    "landing": "😎",
    "snowfall": "❄️",
    "recovery": "🙌",
    "summit": "🏔️",
    "sunshine": "☀️",
    "celebration": "🎉",
    "sparkles": "✨",
}
# Curated shot labels and relative offsets. An unrecognized label stays clean.
LABELS = {
    "over the box": ("landing", 0.72),
    "snowfall": ("snowfall", 0.12),
    "back on skis": ("recovery", 0.32),
    "summit": ("summit", 0.18),
    "at the summit": ("summit", 0.12),
    "sunshine": ("sunshine", 0.10),
}
CORNERS = ("top-left", "top-right", "bottom-left", "bottom-right")


def number(x):
    if type(x) not in (float, int) or not math.isfinite(x):
        raise ValueError("Expected a finite number in seconds")
    return float(x)


def _shot_labels(source):
    sheet = source.with_name("shots.csv")
    if sheet.is_file():
        with sheet.open(encoding="utf-8-sig", newline="") as file:
            for row in csv.DictReader(file):
                yield row["name"], float(row["timeline_seconds"]), float(row["duration_seconds"])
        return
    # The basic composer writes a frame-based cut list, without a shot-name CSV.
    cut_list = json.loads(source.with_name("cut-list.json").read_text(encoding="utf-8"))
    for scene in cut_list["scenes"]:
        start, end = scene["timeline_in_frame"], scene["timeline_out_frame"]
        yield Path(scene["source_path"]).stem, start / FPS, (end - start) / FPS


def auto_reactions(source, seconds):
    cues = []
    for name, start, span in _shot_labels(source):
        label = name.lower().replace("-", " ").replace("_", " ").strip()
        if label not in LABELS:
            continue
        action, fraction = LABELS[label]
        if span < 1.6 or start < 0 or start + span > seconds + 0.001:
            continue
        at = start + min(span - 1.5, span * fraction)
        if not cues or at - cues[-1]["at"] >= 20:
            cues.append({"at": round(at, 3), "activity": action})
    return cues


def _cue_list(value, message):
    if isinstance(value, list):
        return value
    raise ValueError(message)


def parse_recipe(recipe, seconds, source):
    if not isinstance(recipe, dict) or not recipe:
        raise ValueError("A nonempty JSON object is required")
    unknown = recipe.keys() - {
        "music", "original", "transitions", "reactions", "music_db", "source_sha256", "music_sha256", "level_audio"
    }
    if unknown:
        raise ValueError("Unknown finishing option " + ", ".join(sorted(unknown)))
    if "source_sha256" in recipe and hash_file(source) != recipe["source_sha256"]:
        raise ValueError("This recipe belongs to another cut. Review the sound windows before reusing it.")
    if "level_audio" in recipe and type(recipe["level_audio"]) is not bool:
        raise ValueError("level_audio must be a boolean")
    if not recipe.get("level_audio") and not recipe.keys() & {"music", "original", "transitions", "reactions"}:
        raise ValueError("Choose a soundtrack, sound windows, transitions or reactions")
    # A score is an allowlist mode. With visuals alone leave the camera mix alone.
    windows = recipe.get("original", [] if "music" in recipe else None)
    if windows is None and "original" not in recipe and recipe.get("level_audio"):
        windows = [[0, seconds]]
    if "original" in recipe and not isinstance(windows, list):
        raise ValueError("original must be an array of approved [start, end] ranges")
    previous = 0
    for pair in windows or []:
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError("Expected [start, end] in seconds")
        start, stop = map(number, pair)
        if not previous <= start < stop <= seconds or stop - start < 0.05:
            raise ValueError("Original sound ranges must be ordered, disjoint and inside the film")
        previous = stop
    if "music" in recipe and (not isinstance(recipe["music"], str) or not recipe["music"]):
        raise ValueError("music must name a local file")
    if "music_db" in recipe and ("music" not in recipe or not -60 <= number(recipe["music_db"]) <= 18):
        raise ValueError("music_db requires a score and a gain from -60 to +18 dB")
    if "music_sha256" in recipe and (
        "music" not in recipe or not isinstance(recipe["music_sha256"], str)
        or not re.fullmatch("[0-9a-f]{64}", recipe["music_sha256"])
    ):
        raise ValueError("music_sha256 requires a soundtrack and a lowercase SHA-256 digest")
    transitions = _cue_list(recipe.get("transitions", []), "transitions must be an array of cut times")
    cuts = [round(number(at) * FPS) for at in transitions]
    for i, cut in enumerate(cuts):
        if cut < 1 or cut + 10 > seconds * FPS or (i and cut - cuts[i - 1] < 10):
            raise ValueError("Give ordered cut times with room for each 10-frame dissolve")
    events = recipe.get("reactions", [])
    if events == "auto":
        events = auto_reactions(source, seconds)
    events = _cue_list(events, "reactions must be an array or auto")
    for event in events:
        if not isinstance(event, dict) or event.keys() - {"at", "activity", "corner"}:
            raise ValueError("Each reaction needs an activity, a time and optionally a corner")
        if event.get("activity") not in tuple(GLYPHS) or event.get("corner", "top-right") not in CORNERS:
            raise ValueError("Unknown reaction activity or corner")
        if not 0 <= number(event.get("at")) <= seconds - 1.5:
            raise ValueError("Leave 1.5 seconds for each reaction")
    return windows, cuts, events


def probe(tool, path):
    info = subprocess.check_output(
        [
            tool,
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            str(path),
        ],
        stderr=subprocess.PIPE,
    )
    return json.loads(info)


def check_picture_start(info, video):
    """An audio mix starts at container time zero. A copied picture must too."""
    origin = float(info.get("format", {}).get("start_time", 0))
    if not abs(float(video.get("start_time", origin)) - origin) <= 1 / RATE:
        raise ValueError("Use a movie whose first picture starts at the beginning of the movie.")


def check_mix_start(video, audio):
    if not abs(float(audio["start_time"]) - float(video["start_time"])) <= 1 / RATE:
        raise ValueError("The mix and the first picture start at different times.")


def _level_segments(ffmpeg, source, frames, windows):
    """Intersect cuts with approved sound before measuring or applying gain."""
    data = json.loads(source.with_name("cut-list.json").read_text())
    scenes = data.get("scenes")
    if data.get("fps") != FPS or not isinstance(scenes, list) or not scenes:
        raise ValueError("Leveling requires the 30 fps cut list alongside the movie")
    segments = []
    at = 0
    for scene in scenes:
        end = scene["timeline_out_frame"]
        if scene["timeline_in_frame"] != at or type(end) is not int or not at < end <= frames:
            raise ValueError("Cut list does not match the movie")
        for start, stop in windows:
            first = max(math.ceil(start * RATE), at * RATE // FPS)
            last = min(math.floor(stop * RATE), end * RATE // FPS)
            if last - first < 3:
                continue
            levels = _channel_rms(ffmpeg, source, first / RATE, (last - first) / RATE)
            loudest = max(levels.values(), default=-100)
            # Limit boost for wind and quiet backgrounds. Never amplify a noise floor.
            gain = 0 if loudest < -55 else min(9, max(-12, -24 - loudest))
            segments.append((first, last, round(gain, 3)))
        at = end
    if at != frames:
        raise ValueError("Cut list does not match the movie")
    return segments


def _sound(graph, windows, music, speed, seconds, gain, segments=None):
    """Trim before mixing so even a fade cannot bleed across the approved boundary."""
    length = round(seconds * RATE)
    stereo = "aformat=sample_fmts=fltp:channel_layouts=stereo"
    tracks = []
    if segments is None:
        segments = [(math.ceil(a * RATE), math.floor(b * RATE), 0) for a, b in windows or []]
        fade_limit = 9600
    else:
        fade_limit = RATE // 20
    if segments:
        # Approved windows use the movie clock, not the first decoded sample.
        # Insert silence for a delayed camera track before counting samples.
        graph.append(
            f"[0:a:0]aresample={RATE}:first_pts=0:async=1,{stereo},asplit={len(segments)}"
            + "".join(f"[take{i}]" for i in range(len(segments)))
        )
    dips = []
    for i, (first, last, db) in enumerate(segments):
        fade = min(fade_limit, (last - first) // 3)
        graph.append(
            f"[take{i}]atrim=start_sample={first}:end_sample={last},asetpts=PTS-STARTPTS,"
            f"volume={db}dB,"
            f"afade=t=in:ss=0:ns={fade},afade=t=out:ss={last - first - fade}:ns={fade},"
            f"adelay={first}S:all=1[keep{i}]"
        )
        tracks.append(f"[keep{i}]")
    for start, stop in windows or []:
        dips.append(f"0.73*clip(min((t-{start}+0.22)/0.35,({stop}+0.32-t)/0.45),0,1)")
    # Flush the limiter's 5 ms lookahead. FFmpeg 4.4 has no latency switch.
    delay = RATE * 5 // 1000 - 1
    if music:
        envelope = "1" if not dips else "1-min(0.73," + "+".join(dips) + ")"
        fade_in = min(round(0.12 * RATE), length // 4)
        fade_out = min(round(1.4 * RATE), length - fade_in)
        tempo = f"atempo={speed:.9f}," if speed != 1 else ""
        graph.append(
            f"[1:a:0]aresample={RATE},{stereo},{tempo}atrim=end_sample={length},"
            f"asetpts=N/SR/TB,volume={gain}dB,volume='{envelope}':eval=frame,"
            f"afade=t=in:ss=0:ns={fade_in},afade=t=out:ss={length - fade_out}:ns={fade_out},"
            f"apad=pad_len={delay + RATE // 20}[score]"
        )
        # Let decoded music set the duration. Allow 50 ms of codec/tempo
        # rounding so a truncated recording still fails the length check.
        tracks.insert(0, "[score]")
    else:
        graph.append(f"anullsrc=r=48000:cl=stereo,atrim=end_sample={length + delay}[clock]")
        tracks.insert(0, "[clock]")
    graph.append(
        "".join(tracks) + f"amix=inputs={len(tracks)}:duration=first:normalize=0,"
        f"alimiter=limit=0.84:level=false:attack=5,atrim=start_sample={delay}:end_sample={length + delay},"
        "asetpts=N/SR/TB[audio]"
    )


def _picture(args, graph, source, folder, cuts, events, height, first_input):
    current = "0:v:0"
    index = first_input
    for cut in cuts:
        # Let the last outgoing frame dissolve over incoming motion without shifting sync.
        args += ["-ss", f"{(cut - 1) / FPS:.9f}", "-threads", "1", "-i", str(source)]
        graph.append(
            f"[{index}:v:0]trim=end_frame=1,tpad=stop_mode=clone:stop=10,"
            f"format=yuva420p,fade=t=out:s=0:n=10:alpha=1,"
            f"setpts=PTS-STARTPTS+{cut}/{FPS}/TB[tail{index}]"
        )
        graph.append(f"[{current}][tail{index}]overlay=eof_action=pass:repeatlast=0[v{index}]")
        current = f"v{index}"
        index += 1
    for event in events:
        action = event["activity"]
        corner = event.get("corner", "top-right")
        icon = folder / (action + ".png")
        if not icon.exists():
            subprocess.run(
                ["swift", str(Path(__file__).with_name("reaction.swift")), GLYPHS[action], str(icon)],
                check=True,
            )
        args += ["-loop", "1", "-framerate", str(FPS), "-t", "1.5", "-i", str(icon)]
        at = round(event["at"] * FPS)
        size = max(28, round(height * 0.15))
        pad = round(height * 0.045)
        x = str(pad) if corner.endswith("left") else f"W-w-{pad}"
        y = str(pad) if corner.startswith("top") else f"H-h-{pad}"
        motion = f"(t-{at}/{FPS})"
        graph.append(
            f"[{index}:v]scale={size}:{size}:flags=lanczos,format=rgba,"
            "rotate='0.16*sin(7*t)*exp(-1.5*t)':c=none,"
            "fade=t=in:s=0:n=5:alpha=1,fade=t=out:s=33:n=11:alpha=1,"
            f"setpts=PTS-STARTPTS+{at}/{FPS}/TB[icon{index}]"
        )
        graph.append(
            f"[{current}][icon{index}]overlay=x={x}:"
            f"y='{y}+{size * 0.2}*cos(13*{motion})*exp(-4*{motion})':"
            f"eof_action=pass:repeatlast=0[v{index}]"
        )
        current = f"v{index}"
        index += 1
    return f"[{current}]" if current != "0:v:0" else current


def finish(source, output, recipe_path, ffmpeg=DEFAULT_FFMPEG, ffprobe=DEFAULT_FFPROBE):
    source = Path(source).expanduser().resolve(strict=True)
    recipe_path = Path(recipe_path).expanduser().resolve(strict=True)
    output = Path(output).expanduser().absolute()
    if os.path.lexists(output):
        raise FileExistsError(f"Choose a fresh output path. Already exists at {output}")
    if output.suffix.lower() != ".mp4":
        raise ValueError("The output must be an MP4")
    recipe = json.loads(recipe_path.read_text(encoding="utf-8"))
    info = probe(ffprobe, source)
    streams = info["streams"]
    video = next((s for s in streams if s["codec_type"] == "video"), None)
    if not video or video.get("avg_frame_rate") not in ("30/1", str(NTSC)) or not video.get("nb_frames"):
        raise ValueError("Use a 30 fps Video Composer export or a 30000/1001 fps movie")
    fps = Fraction(video["avg_frame_rate"])
    frames = int(video["nb_frames"])
    if frames <= 0 or (fps == NTSC and video.get("r_frame_rate", str(NTSC)) != str(NTSC)):
        raise ValueError("Use a constant-rate movie with a positive frame count")
    if fps != FPS and isinstance(recipe, dict) and any(
        recipe.get(field) for field in ("transitions", "reactions", "level_audio")
    ):
        raise ValueError("Transitions, reactions and scene leveling require a 30 fps export")
    seconds = float(frames / fps)
    windows, cuts, events = parse_recipe(recipe, seconds, source)
    if windows is not None:
        check_picture_start(info, video)
    if windows and not any(s["codec_type"] == "audio" for s in streams):
        raise ValueError("This film has no camera audio to restore")
    args = [
        str(ffmpeg),
        "-v",
        "error",
        "-nostdin",
        "-n",
        "-xerror",
        "-threads",
        "4",
        "-protocol_whitelist",
        "file",
        "-i",
        str(source),
    ]
    graph = []
    music = "music" in recipe
    speed = 1
    music_digest = recipe.get("music_sha256")
    if music:
        track = (recipe_path.parent / Path(recipe["music"]).expanduser()).resolve(strict=True)
        if not track.is_file():
            raise ValueError("Choose a local soundtrack")
        if music_digest and hash_file(track) != music_digest:
            raise ValueError("The soundtrack does not match music_sha256")
        meta = probe(ffprobe, track)
        audio = next((s for s in meta["streams"] if s["codec_type"] == "audio"), None)
        if audio is None:
            raise ValueError("Soundtrack contains no audio")
        duration = float(audio.get("duration") or meta["format"].get("duration") or 0)
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("Soundtrack needs a known positive duration")
        ratio = duration / seconds
        if 0.9 <= ratio <= 1.1:
            speed = ratio
        elif ratio < 0.9:
            args += ["-stream_loop", "-1"]
        # Exclude embedded cover art from the score input, including on loops.
        # FFmpeg 4.4 can silently skip broken FLAC frames with frame threading.
        args += ["-protocol_whitelist", "file", "-threads", "1", "-vn", "-sn", "-dn", "-i", str(track)]
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent, prefix=".finish-") as scratch:
        folder = Path(scratch)
        # Publication uses a hard link so even a late collision cannot
        # overwrite another movie. Test the destination volume before rendering.
        test_file = folder / "link-test"
        test_file.touch(mode=0o600)
        try:
            os.link(test_file, folder / "link-copy")
        except OSError as exc:
            raise ValueError(
                "Cannot create hard links here. Choose a local output folder that supports hard links."
            ) from exc
        video_map = _picture(args, graph, source, folder, cuts, events, video["height"], 1 + int(music))
        segments = None
        if windows and recipe.get("level_audio"):
            segments = _level_segments(ffmpeg, source, frames, windows)
        if windows is not None:
            _sound(graph, windows, music, speed, seconds, recipe.get("music_db", 0), segments)
        if graph:
            args += ["-filter_complex_threads", "4", "-filter_complex", ";".join(graph)]
        args += [
            "-map",
            video_map,
            "-map",
            "[audio]" if windows is not None else "0:a:0?",
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
        ]
        if cuts or events:
            args += [
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "17",
                "-pix_fmt",
                "yuv420p",
                "-threads",
                "9",
                "-maxrate",
                "32M",
                "-bufsize",
                "45M",
            ]
        else:
            args += ["-c:v", "copy"]
        if windows is not None:
            args += ["-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "256k"]
        else:
            args += ["-c:a", "copy"]
        temp = folder / "movie.mp4"
        subprocess.run([*args, "-movflags", "+faststart", str(temp)], check=True, stderr=subprocess.PIPE)
        result = probe(ffprobe, temp)["streams"]
        if (not result or int(result[0].get("nb_frames", 0)) != frames
                or result[0].get("avg_frame_rate") != video["avg_frame_rate"]
                or abs(float(result[0].get("duration", 0)) - seconds) > 0.001):
            raise ValueError("Finishing changed the picture duration or frame rate")
        if windows is not None and (
            len(result) != 2
            or result[1]["codec_type"] != "audio"
            or abs(float(result[1]["duration"]) - seconds) > 0.04
        ):
            raise ValueError("Final mix length mismatch")
        if windows is not None:
            check_mix_start(result[0], result[1])
        if music_digest and hash_file(track) != music_digest:
            raise ValueError("The soundtrack changed during finishing")
        if "source_sha256" in recipe and hash_file(source) != recipe["source_sha256"]:
            raise ValueError("The movie changed during finishing")
        temp.chmod(0o600)
        os.link(temp, output)
    return {
        "output": str(output.resolve()),
        "frames": frames,
        "original": windows,
        "level_audio": bool(recipe.get("level_audio")),
        "scene_gains_db": [db for _, _, db in segments or []],
        "music": music,
        "transitions": [c / FPS for c in cuts],
        "reactions": events,
    }
