"""Independent evidence checks for a saved OpenShot project and rendered movie."""

from __future__ import annotations

from fractions import Fraction
import json
from pathlib import Path
import re
import subprocess
from typing import Any, Callable, NamedTuple, TypeVar

from .model import CutList, FPS, Scene
from .recovery import progress, source_hash


class VerificationError(RuntimeError):
    """Raised when native output is missing required, current evidence."""


def hash_file(path: Path) -> str:
    """Stream a file into SHA-256 without loading user media into memory."""
    return source_hash(path)


def verify_source_integrity(cut_list: CutList) -> list[dict[str, Any]]:
    """Re-hash exactly the selected, distinct source paths immediately before publish."""
    evidence: list[dict[str, Any]] = []
    for source in cut_list.sources:
        if source.sha256 is None:
            raise VerificationError(f"Missing baseline SHA-256 for selected source: {source.path}")
        before = source.path.stat()
        digest = hash_file(source.path)
        after = source.path.stat()
        if (
            before.st_size != source.size
            or before.st_mtime_ns != source.mtime_ns
            or after.st_size != source.size
            or after.st_mtime_ns != source.mtime_ns
            or digest != source.sha256
        ):
            raise VerificationError(f"Selected source changed after its baseline: {source.path}")
        evidence.append(
            {
                "path": str(source.path.resolve()),
                "size": source.size,
                "mtime_ns": source.mtime_ns,
                "sha256": digest,
            }
        )
    return evidence


def verify_project(
    openshot: Any, osp_path: Path, cut_list: CutList, *, readback: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """Reopen the project and compare each public clip observation to the cut list."""
    readback = openshot.read_timeline(osp_path) if readback is None else readback
    overview = readback.get("overview", {})
    overview_data = overview.get("data", overview) if isinstance(overview, dict) else {}
    clips = overview_data.get("items", []) if isinstance(overview_data, dict) else []
    clips = [clip for clip in clips if isinstance(clip, dict) and clip.get("kind") == "clip"]
    clips.sort(key=lambda clip: (clip.get("sequence", 0), clip.get("id", "")))
    files = {
        item.get("id"): str(Path(item["path"]).resolve())
        for item in readback.get("files", [])
        if isinstance(item, dict) and item.get("id") and item.get("path")
    }
    if (len(clips) != len(cut_list.scenes) or any(not clip.get("id") for clip in clips)
            or len({clip.get("id") for clip in clips}) != len(clips)):
        raise VerificationError("Fresh OpenShot readback did not expose one distinct clip ID per scene.")
    observations: list[dict[str, Any]] = []
    for scene, clip in zip(cut_list.scenes, clips):
        timeline = clip.get("timeline", {})
        trim = clip.get("source", {}).get("trim", {})
        observed = {
            "clip_id": clip.get("id"),
            "source_path": files.get(clip.get("file_id")),
            "timeline_start_frame": round(float(timeline.get("start", -1)) * FPS),
            "timeline_end_frame": round(float(timeline.get("end", -1)) * FPS),
            "source_start_frame": round(float(trim.get("start", -1)) * FPS),
            "source_end_frame": round(float(trim.get("end", -1)) * FPS),
        }
        expected = {
            "source_path": scene.source_path,
            "timeline_start_frame": scene.timeline_in_frame,
            "timeline_end_frame": scene.timeline_out_frame,
            "source_start_frame": scene.source_in_frame,
            "source_end_frame": scene.source_out_frame,
        }
        if any(observed[key] != value for key, value in expected.items()):
            raise VerificationError(f"Fresh OpenShot timeline mismatch: observed={observed!r} expected={expected!r}")
        observations.append(observed)
    return observations


def verify_movie(ffmpeg: str, ffprobe: str, mp4_path: Path, cut_list: CutList) -> dict[str, Any]:
    """Inspect decoded stream metadata and silent-scene coverage without fixed footage values."""
    try:
        probe = subprocess.run(
            [ffprobe, "-v", "error", "-count_frames", "-show_streams", "-of", "json", str(mp4_path)],
            check=True, capture_output=True, text=True, timeout=120,
        )
        streams = json.loads(probe.stdout)["streams"]
    except (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError) as error:
        raise VerificationError("Video clock unavailable for exported movie.") from error
    video = [stream for stream in streams if stream.get("codec_type") == "video"
             and not stream.get("disposition", {}).get("attached_pic")]
    audio = [stream for stream in streams if stream.get("codec_type") == "audio"]
    if len(video) != 1:
        raise VerificationError(f"Expected exactly one video stream, found {len(video)}.")
    if len(audio) != 1:
        raise VerificationError(f"Expected exactly one audio stream, found {len(audio)}.")
    try:
        actual_frames = int(video[0]["nb_read_frames"])
    except (KeyError, TypeError, ValueError) as error:
        raise VerificationError("ffprobe did not provide decoded video frame count.") from error
    if actual_frames != cut_list.target_frames:
        raise VerificationError(f"Decoded frame count {actual_frames} != {cut_list.target_frames}.")
    end_time = _verify_video_clock(ffprobe, mp4_path, cut_list, video[0])
    try:
        channels = int(audio[0]["channels"])
    except (KeyError, TypeError, ValueError, OverflowError) as error:
        raise VerificationError("ffprobe audio channel count unavailable at frame 0.") from error
    layout = str(audio[0].get("channel_layout", ""))
    if channels != 2 or layout != "stereo":
        raise VerificationError(f"Expected stereo audio, found channels={channels} layout={layout!r}.")
    _verify_audio_coverage(ffprobe, mp4_path, cut_list, audio[0])
    progress()
    rate = int(audio[0]["sample_rate"])
    spans = {path: _source_audio_span(ffprobe, Path(path))
             for path in dict.fromkeys(s.source_path for s in cut_list.scenes if s.has_audio)}
    _verify_audio_pauses(ffmpeg, mp4_path, cut_list, rate, spans)
    progress()
    detected = _run_audio_measurement(
        [ffmpeg, "-v", "info", "-nostdin", "-i", str(mp4_path), "-vn", "-af",
         "silencedetect=n=-45dB:d=0.05,astats=reset=0", "-f", "null", "-"],
        timeout=180, position="movie silence and RMS at frame 0",
    )
    movie_rms = _parse_levels(detected.stderr, "RMS", "frame 0")
    silence_intervals = _silence_intervals(detected.stderr, per_channel=False)["both"]
    short_intervals = []
    tolerance = 1 / cut_list.fps
    for scene in cut_list.scenes:
        if scene.has_audio:
            continue
        start, end = scene.timeline_in_frame / cut_list.fps, scene.timeline_out_frame / cut_list.fps
        if scene.duration_frames <= 2 or scene.duration_frames * 20 < cut_list.fps:
            # The usual one-frame tolerance on either side eats the entire
            # window, or the scene is shorter than silencedetect's 50 ms.
            first = scene.timeline_in_frame * rate // cut_list.fps
            last = scene.timeline_out_frame * rate // cut_list.fps
            _verify_short_silence(ffmpeg, mp4_path, first, last)
            short_intervals.append((start, end))
        elif not any(left <= start + tolerance and right >= end - tolerance for left, right in silence_intervals):
            raise VerificationError(f"No decoded silent interval covers frames {scene.timeline_in_frame}:{scene.timeline_out_frame}.")
    if short_intervals:
        # A two-frame scene can also trigger silencedetect. Report its union
        # with the measured windows once, excluding any AAC tail padding.
        merged = []
        for left, right in sorted(silence_intervals + short_intervals):
            right = min(right, cut_list.target_frames / cut_list.fps)
            if left >= right:
                continue
            if merged and left <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], right))
            else:
                merged.append((left, right))
        silence_intervals = merged
    audio_checks = []
    for scene in cut_list.scenes:
        if not scene.has_audio:
            continue
        duration = scene.duration_frames / cut_list.fps
        start = scene.timeline_in_frame / cut_list.fps
        window = _audio_window(scene, start, duration, spans[scene.source_path])
        if window is None:
            # The selected part of this video has no source audio samples.
            original = {}
            rendered = _channel_rms(ffmpeg, mp4_path, start, duration)
            if any(level > -45 for level in rendered.values()):
                raise VerificationError(f"Unexpected audio at frame {scene.timeline_in_frame}.")
        else:
            source, output, length = window
            original = _channel_rms(ffmpeg, Path(scene.source_path), source, length)
            rendered = _channel_rms(ffmpeg, mp4_path, output, length)
        for channel, level in original.items():
            # Compare with the actual source, allowing normal codec and downmix differences.
            if level > -80 and rendered.get(channel, float("-inf")) < level - 30:
                raise VerificationError(
                    f"Lost audio in channel {channel} at frame {scene.timeline_in_frame}."
                )
        audio_checks.append({"start_frame": scene.timeline_in_frame, "source_db": original, "output_db": rendered})
        progress()
    _verify_scene_frames(ffmpeg, mp4_path, cut_list, ffprobe=ffprobe, stream=video[0])
    boundaries, dark, still = _boundary_observations(ffmpeg, mp4_path, float(end_time))
    return {
        "actual_frames": actual_frames,
        "audio_channels": channels,
        "audio_layout": layout,
        "silence_intervals": [{"start_seconds": left, "end_seconds": right} for left, right in silence_intervals],
        "audio_rms_db": movie_rms,
        "audio_checks": audio_checks,
        "boundary_observations": boundaries,
        "dark_intervals": dark,
        "still_intervals": still,
    }


class _OutputIdentity(NamedTuple):
    device: int
    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int


def _output_identity(path: Path) -> _OutputIdentity:
    info = path.stat()
    return _OutputIdentity(info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


_T = TypeVar("_T")


def verify_freshness(osp_path: Path, mp4_path: Path, report: dict[str, Any]) -> None:
    """Ensure a report is bound to the exact, current pair of output files."""
    def resolve_output(path: Path) -> str:
        try:
            return str(path.resolve())
        except (OSError, RuntimeError) as error:
            raise VerificationError(f"Cannot resolve output during verification: {path}") from error

    def read_pair(stage: str, operation: Callable[[Path], _T]) -> tuple[_T, ...]:
        results = []
        for path in (osp_path, mp4_path):
            try:
                results.append(operation(path))
            except OSError as error:
                raise VerificationError(f"Cannot {stage} output during verification: {path}") from error
        return tuple(results)

    if report.get("status") != "verified":
        raise VerificationError("Only a verified report can be fresh.")
    resolved = (resolve_output(osp_path), resolve_output(mp4_path))
    if resolved != (report.get("osp_path"), report.get("mp4_path")):
        raise VerificationError("Report paths do not identify the current output pair.")
    # Check both paths across the entire read, including the time spent hashing the other file.
    before = read_pair("stat", _output_identity)
    digests = read_pair("read", hash_file)
    after = read_pair("stat", _output_identity)
    if before != after:
        raise VerificationError("Output pair changed during verification.")
    if digests != (report.get("osp_sha256"), report.get("mp4_sha256")):
        raise VerificationError("Report hashes are stale for the current output pair.")
    verified_at = report.get("verified_at_ns")
    if not isinstance(verified_at, int) or verified_at < max(output.mtime_ns for output in after):
        raise VerificationError("Report verification timestamp predates its output pair.")


def _verify_video_clock(ffprobe: str, mp4_path: Path, cut_list: CutList, stream: dict[str, Any]) -> Fraction:
    """Compare absolute presentation timestamps, including the exclusive end, to the edit grid."""
    try:
        probe = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "V:0", "-show_frames", "-show_entries",
             "frame=best_effort_timestamp,pts,duration,pkt_duration", "-of", "json", str(mp4_path)],
            check=True, capture_output=True, text=True, timeout=180,
        )
        frames = json.loads(probe.stdout)["frames"]
        tick = Fraction(stream["time_base"])
        if tick <= 0 or not frames or probe.stderr.strip() or len(frames) != cut_list.target_frames:
            raise ValueError

        def check_time(index: int, observed: Fraction) -> None:
            difference = abs(observed - Fraction(index, cut_list.fps))
            if difference > tick or difference * 2 * cut_list.fps >= 1:
                raise VerificationError(f"Video clock mismatch at frame {index}.")

        previous = None
        for index, frame in enumerate(frames):
            current = int(frame.get("best_effort_timestamp", frame.get("pts"))) * tick
            if previous is not None and current <= previous:
                raise VerificationError(f"Video clock did not advance at frame {index}.")
            check_time(index, current)
            previous = current
        duration = frames[-1].get("duration", frames[-1].get("pkt_duration"))
        if duration is None:
            start = int(stream["start_pts"]) * tick
            check_time(0, start)
            end = start + int(stream["duration_ts"]) * tick
        else:
            end = current + int(duration) * tick
        check_time(len(frames), end)
        return end
    except (OSError, subprocess.SubprocessError, AttributeError, KeyError, TypeError, ValueError,
            ZeroDivisionError) as error:
        raise VerificationError("Video clock unavailable or incomplete.") from error


def _run_audio_measurement(command: list[str], *, timeout: int, position: str) -> subprocess.CompletedProcess:
    """Keep tool failures in verification and keep raw logs out of the CLI."""
    try:
        return subprocess.run(command, check=True, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError, UnicodeError) as error:
        raise VerificationError(f"{Path(command[0]).name} audio {position} failed ({type(error).__name__}).") from error


def _verify_audio_coverage(ffprobe: str, mp4_path: Path, cut_list: CutList, stream: dict[str, Any]) -> None:
    """Require continuous decoded samples on the movie clock, even in silent scenes."""
    probe = _run_audio_measurement(
        [ffprobe, "-v", "error", "-select_streams", "a:0", "-show_frames", "-show_entries",
         "frame=pts,best_effort_timestamp,duration,pkt_duration,nb_samples:frame_side_data=skip_samples,discard_padding",
         "-of", "json", str(mp4_path)],
        timeout=120, position="coverage at frame 0",
    )
    try:
        rate = int(stream["sample_rate"])
        tick = Fraction(stream["time_base"]) * rate
        frames = json.loads(probe.stdout)["frames"]
        if rate <= 0 or tick <= 0 or not frames or probe.stderr.strip():
            raise ValueError
        first = end = None
        # One timestamp tick for the entire track. Never reset this budget at a cut.
        remaining = tick
        for frame in frames:
            pts = int(frame.get("best_effort_timestamp", frame.get("pts")))
            samples = int(frame["nb_samples"])
            start = pts * tick
            stop = start + samples
            for side in frame.get("side_data_list", []):
                start += int(side.get("skip_samples", 0))
                stop -= int(side.get("discard_padding", 0))
            # A long packet duration cannot fill a hole. A short final AAC
            # packet can contain 1024 decoded samples but only 512 for playback.
            duration = frame.get("duration", frame.get("pkt_duration"))
            if duration is not None:
                stop = min(stop, (pts + int(duration)) * tick)
            if stop <= start:
                raise ValueError
            if first is None:
                first = start
                end = stop
                continue
            if start > end:
                remaining -= start - end
                if remaining < 0:
                    raise VerificationError(f"Audio coverage gap at frame {end * cut_list.fps // rate}.")
            end = max(end, stop)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, ZeroDivisionError) as error:
        raise VerificationError("Audio coverage unavailable from ffprobe at frame 0.") from error

    # Only the two external edges may differ by one AAC block (priming/padding).
    # The continuous span above must cover every internal scene boundary exactly.
    alignment = 1024 if stream.get("codec_name") == "aac" else tick
    target = cut_list.target_frames * rate // cut_list.fps
    if abs(first) > alignment:
        raise VerificationError("Audio coverage mismatch at frame 0.")
    if abs(end - target) > alignment:
        raise VerificationError(f"Audio coverage mismatch at frame {min(end, target) * cut_list.fps // rate}.")
    for scene in cut_list.scenes:
        left = scene.timeline_in_frame * rate // cut_list.fps
        right = scene.timeline_out_frame * rate // cut_list.fps
        if first >= right or end <= left or (left > 0 and first > left) or (right < target and end < right):
            raise VerificationError(f"Audio coverage missing at frame {scene.timeline_in_frame}.")


def _source_audio_span(ffprobe: str, path: Path) -> tuple[float, float]:
    """Return audio bounds on the same file-relative clock as FFmpeg input -ss."""
    probe = _run_audio_measurement(
        [ffprobe, "-v", "error", "-select_streams", "a:0", "-show_entries",
         "stream=start_pts,time_base,duration_ts:format=start_time", "-of", "json", str(path)],
        timeout=120, position="source coverage at frame 0",
    )
    try:
        data = json.loads(probe.stdout)
        stream = data["streams"][0]
        if probe.stderr.strip():
            raise ValueError
        # Some containers omit the stream duration. Never infer an early
        # audio end from a missing field or the duration of the video.
        if "start_pts" not in stream or "start_time" not in data.get("format", {}):
            return 0.0, float("inf")
        tick = Fraction(stream["time_base"])
        start = int(stream["start_pts"]) * tick - Fraction(data["format"]["start_time"])
        if tick <= 0:
            raise ValueError
        if "duration_ts" not in stream:
            return float(start), float("inf")
        end = start + int(stream["duration_ts"]) * tick
        if end <= start:
            raise ValueError
        return float(start), float(end)
    except (IndexError, KeyError, TypeError, ValueError, OverflowError, ZeroDivisionError) as error:
        raise VerificationError("Source audio coverage unavailable from ffprobe at frame 0.") from error


def _audio_window(scene: Scene, start: float, duration: float,
                  span: tuple[float, float]) -> tuple[float, float, float] | None:
    """Clip a movie interval to the source track and keep both seeks aligned."""
    offset = (scene.source_in_frame - scene.timeline_in_frame) / FPS
    left = max(start + offset, span[0])
    right = min(start + offset + duration, span[1])
    if right <= left:
        return None
    return left, left - offset, right - left


def _channel_silences(ffmpeg: str, path: Path) -> dict[str, list[tuple[float, float]]]:
    """Read interleaved zero-based events on the movie clock, keyed like astats."""
    measured = _run_audio_measurement(
        [ffmpeg, "-v", "info", "-nostdin", "-copyts", "-i", str(path), "-map", "0:a:0", "-af",
         "silencedetect=n=-45dB:d=0.05:mono=1,astats=reset=0:measure_perchannel=none:measure_overall=Number_of_samples",
         "-f", "null", "-"],
        timeout=180, position="channel silence at frame 0",
    )
    return _silence_intervals(measured.stderr, per_channel=True)


def _silence_intervals(stderr: str, *, per_channel: bool) -> dict[str, list[tuple[float, float]]]:
    """No events means continuous sound only when FFmpeg actually measured samples."""
    intervals = {"1": [], "2": []} if per_channel else {"both": []}
    starts = {}
    try:
        if not stderr or not re.search(r"Number of samples: [1-9]\d*(?=\s|$)", stderr):
            raise ValueError
        for line in stderr.splitlines():
            # Input filenames are also logged to stderr. Only the filter
            # emits silence measurements, regardless of the directory name.
            event = re.match(r"^\[(?:Parsed_)?silencedetect(?:_\d+)? @ [^]]+\]\s+(.*)", line)
            if not event:
                continue
            match = re.match(r"(?:channel: ([01]) \| )?silence_(start|end): (\S+)", event[1])
            if not match or bool(match[1]) != per_channel:
                raise ValueError
            channel = str(int(match[1]) + 1) if per_channel else "both"
            seconds = float(Fraction(match[3]))
            if match[2] == "start" and channel not in starts:
                starts[channel] = seconds
            elif match[2] == "end" and seconds > starts[channel]:
                intervals[channel].append((starts.pop(channel), seconds))
            else:
                raise ValueError
        if starts:
            raise ValueError
    except (KeyError, ValueError, OverflowError, ZeroDivisionError) as error:
        raise VerificationError("Invalid FFmpeg silence measurements at frame 0.") from error
    return intervals


def _verify_audio_pauses(ffmpeg: str, mp4_path: Path, cut_list: CutList, rate: int,
                         spans: dict[str, tuple[float, float]]) -> None:
    """Compare only the inside of each output pause with the corresponding source audio."""
    if not any(scene.has_audio for scene in cut_list.scenes):
        return
    pauses = _channel_silences(ffmpeg, mp4_path)
    fps = cut_list.fps
    for scene in cut_list.scenes:
        if not scene.has_audio:
            continue
        first = scene.timeline_in_frame * rate // fps
        last = scene.timeline_out_frame * rate // fps
        windows = {}
        for channel, intervals in pauses.items():
            for start, end in intervals:
                start_sample, end_sample = round(start * rate), round(end * rate)
                left = max(first, start_sample)
                right = min(last, end_sample)
                # AAC ringing and a zero crossing can extend a pause slightly
                # into the neighboring scene. Ignore only the edge overlap.
                clipped = left != start_sample or right != end_sample
                if left >= right or (clipped and right - left <= 1024):
                    continue
                windows.setdefault((left, right), []).append(channel)
        for (left, right), channels in sorted(windows.items()):
            margin = min(1024, (right - left) // 4)
            duration = (right - left - 2 * margin) / rate
            window = _audio_window(scene, (left + margin) / rate, duration, spans[scene.source_path])
            if window is None:
                continue
            source, output, duration = window
            original = _channel_rms(ffmpeg, Path(scene.source_path), source, duration)
            rendered = _channel_rms(ffmpeg, mp4_path, output, duration)
            for channel in channels:
                level = original.get(channel, float("-inf"))
                if level > -80 and rendered.get(channel, float("-inf")) < level - 30:
                    frame = min(scene.timeline_out_frame - 1, round(left * fps / rate))
                    raise VerificationError(f"Lost audio in channel {channel} at frame {frame}.")


def _verify_short_silence(ffmpeg: str, mp4_path: Path, start_sample: int, end_sample: int) -> None:
    """Measure the center of a short mute, allowing AAC ringing at both joins."""
    margin = (end_sample - start_sample) // 4
    # Use sample timestamps with the original clock so an offset in the first
    # audio packet cannot move the measurement onto a neighboring scene.
    measured = _run_audio_measurement(
        [ffmpeg, "-v", "info", "-nostdin", "-copyts", "-i", str(mp4_path), "-map", "0:a:0", "-af",
         f"atrim=start_pts={start_sample + margin}:end_pts={end_sample - margin},"
         "astats=reset=0:measure_perchannel=Peak_level:measure_overall=Number_of_samples",
         "-f", "null", "-"],
        timeout=120, position=f"silent interval at sample {start_sample}",
    )
    peaks = _parse_levels(measured.stderr, "Peak", f"sample {start_sample}")
    for channel, peak in peaks.items():
        if peak > -45:
            raise VerificationError(f"Channel {channel} exceeds -45 dB in silent interval at sample {start_sample}.")


def _channel_rms(ffmpeg: str, path: Path, start: float, duration: float) -> dict[str, float]:
    """Compare entire intervals in the same stereo layout, including mono sources."""
    measured = _run_audio_measurement(
        [ffmpeg, "-v", "info", "-nostdin", "-ss", f"{start:.9f}", "-t", f"{duration:.9f}",
         "-i", str(path), "-map", "0:a:0", "-vn", "-af",
         "aformat=channel_layouts=stereo,astats=reset=0:measure_perchannel=RMS_level:measure_overall=Number_of_samples",
         "-f", "null", "-"],
        timeout=120, position=f"RMS at {start} seconds",
    )
    return _parse_levels(measured.stderr, "RMS", f"{start} seconds")


def _parse_levels(stderr: str, metric: str, position: str) -> dict[str, float]:
    """Require both channels, then omit explicit negative infinity from JSON."""
    levels = {}
    for channel, block in re.findall(r"Channel: (\d+)(.*?)(?=Channel:|Overall|$)", stderr or "", re.DOTALL):
        match = re.search(rf"{metric} level dB: (-inf|-?\d+(?:\.\d+)?)(?=\s|$)", block)
        if match:
            levels[channel] = float(match[1])
    if set(levels) != {"1", "2"} or not re.search(r"Number of samples: [1-9]\d*(?=\s|$)", stderr):
        raise VerificationError(f"Missing FFmpeg {metric} measurements at {position}.")
    return {channel: value for channel, value in levels.items() if value != float("-inf")}


def _picture_sample(ffmpeg: str, path: Path, canvas: tuple[int, int], positions: list[int],
                    *, source_time: Fraction | None = None,
                    source_clock: tuple[int, Fraction] | None = None) -> list[bytes]:
    """Read exact output indices in one pass, or one source picture at its presentation time."""
    width, height = canvas
    size = width * height * 3
    command = [ffmpeg, "-v", "error", "-nostdin", "-xerror"]
    if source_time is None:
        # Keep the FFmpeg expression tree shallow for films with many cuts.
        terms = [f"eq(n,{index})" for index in positions]
        while len(terms) > 20:
            terms = ["(" + "+".join(terms[i:i + 20]) + ")" for i in range(0, len(terms), 20)]
        sample = f"select='{'+'.join(terms)}'"
    else:
        # Seek to a keyframe before the requested instant. Rounding each source
        # PTS up to the grid retains the last picture already on screen, even
        # at the tail of a 24 fps or variable-rate clip.
        if source_clock is None:
            raise VerificationError(f"Scene image clock unavailable at frame {positions[0]}.")
        start_pts, tick = source_clock
        if tick <= 0:
            raise VerificationError(f"Scene image clock invalid at frame {positions[0]}.")
        absolute = start_pts * tick + source_time
        command += ["-copyts"]
        if source_time > 1:
            command += ["-seek_timestamp", "1", "-noaccurate_seek", "-ss", f"{float(absolute - 1):.9f}"]
        # Rebase on an integer tick before fps. Passing a decimal start_time
        # can round the cut backwards by a microsecond. Honor rounded container
        # timestamps, but never round forward a whole picture on a coarse clock.
        ticks = absolute / tick
        offset = ticks // 1 if tick >= Fraction(1, 2 * FPS) else round(ticks)
        sample = f"setpts=PTS-({offset}),fps={FPS}:start_time=0:round=up"
    # FFmpeg autorotates input before filtering. Fit the display aspect ratio
    # into a square-pixel canvas and keep OpenShot's black letter/pillar boxes.
    fit = (f"scale=w='min({width},round({height}*dar))':h='min({height},round({width}/dar))':flags=area,"
           f"setsar=1,format=rgb24,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2")
    result = subprocess.run(
        [*command, "-i", str(path), "-map", "0:V:0", "-vf", f"{sample},{fit}",
         "-frames:v", str(len(positions)), "-fps_mode", "passthrough", "-f", "rawvideo", "-"],
        check=True, capture_output=True, timeout=180,
    )
    if len(result.stdout) != size * len(positions):
        index = min(len(result.stdout) // size, len(positions) - 1)
        raise VerificationError(f"Scene image missing at frame {positions[index]}.")
    progress()
    return [result.stdout[i:i + size] for i in range(0, len(result.stdout), size)]


def _picture_scores(ffmpeg: str, canvas: tuple[int, int], pairs: bytes) -> list[float]:
    """Feed alternating render/reference RGB pictures to FFmpeg's per-pair PSNR."""
    graph = ("format=gbrp,split[a][b];[a]select='not(mod(n,2))',setpts=N[render];"
             "[b]select='mod(n,2)',setpts=N[source];[render][source]psnr=stats_file=-:shortest=1")
    result = subprocess.run(
        [ffmpeg, "-v", "error", "-nostdin", "-f", "rawvideo", "-pixel_format", "rgb24",
         "-video_size", f"{canvas[0]}x{canvas[1]}", "-i", "-", "-vf", graph, "-f", "null", "-"],
        input=pairs, check=True, capture_output=True, timeout=120,
    )
    return [float(value) for value in re.findall(rb"psnr_avg:(inf|[0-9.]+)", result.stdout)]


def _region_error(rendered: bytes, reference: bytes, canvas: tuple[int, int]) -> list[float]:
    """Mean absolute difference of RGB channel means in overlapping 8x8 windows."""
    width, height = canvas

    def origins(length: int) -> list[int]:
        last = max(0, length - 8)
        return [*range(0, last, 4), last]

    errors = []
    stride = width * 3
    row_size = min(width, 8) * 3
    rows = min(height, 8)
    for y in origins(height):
        for x in origins(width):
            start = y * stride + x * 3
            offsets = range(start, start + rows * stride, stride)
            left = b"".join(rendered[i:i + row_size] for i in offsets)
            right = b"".join(reference[i:i + row_size] for i in offsets)
            errors.append(sum(abs(sum(left[c::3]) - sum(right[c::3])) for c in range(3)) / len(left))
    return errors


def _check_cut_neighbors(index: int, picture: bytes, own: bytes, opposite: bytes,
                         canvas: tuple[int, int]) -> None:
    """Require a preference for this side only where the references differ above codec noise."""
    separation = _region_error(own, opposite, canvas)
    margins = [other - current for gap, current, other in zip(
        separation, _region_error(picture, own, canvas), _region_error(picture, opposite, canvas)
    ) if gap >= 10]
    if margins and sum(margins) < 2 * len(margins):
        raise VerificationError(f"Scene image mismatch at frame {index} (wrong side of cut).")


def _source_candidates(ffprobe: str, scene: Scene, index: int, clock: tuple[int, Fraction],
                       video: dict[str, Any]) -> tuple[Fraction, ...]:
    """Keep one reference at cuts and allow two only for proven interior 24 fps samples."""
    time = Fraction(scene.source_in_frame + index - scene.timeline_in_frame, FPS)
    strict = (time,)
    if index == scene.timeline_in_frame or (time * 24).denominator == 1:
        return strict
    start_pts, tick = clock
    try:
        if Fraction(video["r_frame_rate"]) != 24 or tick <= 0:
            return strict
        # A rounded final timestamp can make a constant-rate MP4's average
        # slightly different from its nominal rate. Allow one tick in total.
        average = Fraction(video["avg_frame_rate"])
        if average != 24 and abs(int(video["nb_frames"]) * (1 / average - Fraction(1, 24))) > tick:
            return strict
        start = start_pts * tick
        lower, upper = start + max(0, time - 1), start + time + 1
        probe = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "V:0", "-read_intervals",
             f"{float(lower):.9f}%{float(upper):.9f}", "-show_entries", "frame=pts",
             "-of", "json", scene.source_path],
            check=True, capture_output=True, text=True, timeout=30,
        )
        if probe.stderr.strip():
            return strict
        times = [(int(row["pts"]) - start_pts) * tick for row in json.loads(probe.stdout)["frames"]]
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError, ZeroDivisionError):
        return strict

    # Check the actual cadence, including the 41/42 ms alternation of MKV.
    # Missing frames or a VFR stretch invalidate the extra candidate.
    previous = None
    for stamp in times:
        frame = round(stamp * 24)
        if (previous is not None and frame != previous + 1) or abs(stamp - Fraction(frame, 24)) > tick / 2:
            return strict
        previous = frame
    for left, right in zip(times, times[1:]):
        if Fraction(scene.source_in_frame, FPS) <= left < time < right < Fraction(scene.source_out_frame, FPS):
            if index == scene.timeline_out_frame - 1:
                # OpenShot maps four pictures to five frames as 0,1,2,3,3.
                # Take the last picture strictly before the cut on both clocks.
                # A coarse PTS can round a picture at the cut back into the clip.
                last = (scene.source_out_frame * 24 - 1) // FPS
                return (right,) if round(right * 24) == last else strict
            return time, right
    return strict


def _verify_scene_frames(ffmpeg: str, mp4_path: Path, cut_list: CutList, *,
                         ffprobe: str, stream: dict[str, Any]) -> None:
    """Match both sides of every cut and each scene's midpoint, even without a visible transition."""
    samples = []
    for scene in cut_list.scenes:
        start, stop = scene.timeline_in_frame, scene.timeline_out_frame
        for index in sorted({start, (start + stop) // 2, stop - 1}):
            samples.append((index, scene))
    if not samples:
        raise VerificationError("Scene image missing at frame 0.")
    index = 0
    try:
        aspect = int(stream["width"]) / int(stream["height"])
        ratio = stream.get("sample_aspect_ratio")
        if ratio and ratio not in ("N/A", "0:1"):
            aspect *= Fraction(ratio.replace(":", "/"))
        if any(int(side.get("rotation", 0)) % 180 == 90 for side in stream.get("side_data_list", [])):
            aspect = 1 / aspect
        canvas = (64, max(1, round(64 / aspect))) if aspect >= 1 else (max(1, round(64 * aspect)), 64)
        rendered = _picture_sample(ffmpeg, mp4_path, canvas, [row[0] for row in samples])
        clocks = {}
        references = {}
        pairs = bytearray()
        for (index, scene), picture in zip(samples, rendered):
            path = scene.source_path
            if path not in clocks:
                probe = subprocess.run(
                    [ffprobe, "-v", "error", "-select_streams", "V:0", "-show_entries",
                     "stream=start_pts,time_base,r_frame_rate,avg_frame_rate,nb_frames", "-of", "json", str(path)],
                    check=True, capture_output=True, text=True, timeout=30,
                )
                video = json.loads(probe.stdout)["streams"][0]
                clocks[path] = (int(video["start_pts"]), Fraction(video["time_base"])), video
            clock, video = clocks[path]
            references[index] = []
            for time in _source_candidates(ffprobe, scene, index, clock, video):
                reference, = _picture_sample(ffmpeg, Path(path), canvas, [index], source_time=time, source_clock=clock)
                references[index].append(reference)
                pairs.extend(picture)
                pairs.extend(reference)
        scores = _picture_scores(ffmpeg, canvas, bytes(pairs))
        if len(scores) != sum(map(len, references.values())):
            raise ValueError
    except (OSError, subprocess.SubprocessError, KeyError, IndexError, TypeError, ValueError,
            ZeroDivisionError) as error:
        raise VerificationError(f"Scene image unavailable at frame {index}.") from error
    # RGB PSNR preserves equal-luma color changes. The synthetic swaps peak
    # below 4 dB. Leave room for resampling, encoding and frame-rate conversion.
    offset = 0
    for (index, scene), picture in zip(samples, rendered):
        candidates = references[index]
        group = scores[offset:offset + len(candidates)]
        offset += len(candidates)
        # A lost object can leave the full-frame score above 18 dB. Compare
        # channel means to tolerate small shifts in fine detail and codec noise.
        if not any(score >= 18 and max(_region_error(picture, reference, canvas)) <= 48
                   for score, reference in zip(group, candidates)):
            raise VerificationError(f"Scene image mismatch at frame {index} ({max(group):.2f} dB).")
        if index == scene.timeline_in_frame and index > 0:
            _check_cut_neighbors(index, picture, candidates[0], references[index - 1][0], canvas)
        if index == scene.timeline_out_frame - 1 and index + 1 < cut_list.target_frames:
            _check_cut_neighbors(index, picture, candidates[0], references[index + 1][0], canvas)


def _boundary_observations(ffmpeg: str, mp4_path: Path, duration: float):
    """Collect advisory picture warnings during the existing full decode."""
    observed = subprocess.run(
        [ffmpeg, "-v", "info", "-nostdin", "-nostats", "-i", str(mp4_path), "-map", "0:V:0", "-vf",
         "scdet=threshold=1,metadata=print,blackdetect=d=0.5:pix_th=0.16:pic_th=0.8,"
         "freezedetect=n=-50dB:d=1", "-f", "null", "-"],
        check=True,
        capture_output=True,
        text=True,
        timeout=180,
    )
    boundaries = [
        {"frame": int(frame), "score": float(score)}
        for frame, score in re.findall(r"frame:\s*(\d+).*?lavfi\.scd\.score=([0-9.]+)", observed.stderr, re.DOTALL)
        if float(score) >= 1.0
    ]
    dark = [{"start_seconds": float(a), "end_seconds": float(b)}
            for a, b in re.findall(r"black_start:([\d.]+) black_end:([\d.]+)", observed.stderr)]
    starts = re.findall(r"lavfi\.freezedetect\.freeze_start: ([\d.]+)", observed.stderr)
    ends = re.findall(r"lavfi\.freezedetect\.freeze_end: ([\d.]+)", observed.stderr)
    still = [{"start_seconds": float(a), "end_seconds": float(b)}
             for a, b in zip(starts, [*ends, duration])]
    return boundaries, dark, still
