"""Independent evidence checks for a saved OpenShot project and rendered movie."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import subprocess
from typing import Any

from .model import CutList, FPS


class VerificationError(RuntimeError):
    """Raised when native output is missing required, current evidence."""


def hash_file(path: Path) -> str:
    """Stream a file into SHA-256 without loading user media into memory."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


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
    probe = subprocess.run(
        [ffprobe, "-v", "error", "-count_frames", "-show_streams", "-of", "json", str(mp4_path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    streams = json.loads(probe.stdout).get("streams", [])
    video = [stream for stream in streams if stream.get("codec_type") == "video"]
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
    channels = int(audio[0].get("channels", 0))
    layout = str(audio[0].get("channel_layout", ""))
    if channels != 2 or layout != "stereo":
        raise VerificationError(f"Expected stereo audio, found channels={channels} layout={layout!r}.")
    detected = subprocess.run(
        [ffmpeg, "-v", "info", "-nostdin", "-i", str(mp4_path), "-vn", "-af",
         "silencedetect=n=-45dB:d=0.05,astats=reset=0", "-f", "null", "-"],
        check=True,
        capture_output=True,
        text=True,
        timeout=180,
    )
    silence_intervals = _silence_intervals(detected.stderr)
    tolerance = 1 / cut_list.fps
    for scene in cut_list.scenes:
        if scene.has_audio:
            continue
        start, end = scene.timeline_in_frame / cut_list.fps, scene.timeline_out_frame / cut_list.fps
        if not any(left <= start + tolerance and right >= end - tolerance for left, right in silence_intervals):
            raise VerificationError(f"No decoded silent interval covers frames {scene.timeline_in_frame}:{scene.timeline_out_frame}.")
    audio_checks = []
    for scene in cut_list.scenes:
        if not scene.has_audio:
            continue
        duration = scene.duration_frames / cut_list.fps
        original = _channel_rms(ffmpeg, Path(scene.source_path), scene.source_in_frame / cut_list.fps, duration)
        rendered = _channel_rms(ffmpeg, mp4_path, scene.timeline_in_frame / cut_list.fps, duration)
        for channel, level in original.items():
            # Compare with the actual source, allowing normal codec and downmix differences.
            if level > -80 and rendered.get(channel, float("-inf")) < level - 30:
                raise VerificationError(
                    f"Lost audio in channel {channel} at frame {scene.timeline_in_frame}."
                )
        audio_checks.append({"start_frame": scene.timeline_in_frame, "source_db": original, "output_db": rendered})
    boundaries, dark, still = _boundary_observations(ffmpeg, mp4_path, actual_frames / cut_list.fps)
    return {
        "actual_frames": actual_frames,
        "audio_channels": channels,
        "audio_layout": layout,
        "silence_intervals": [{"start_seconds": left, "end_seconds": right} for left, right in silence_intervals],
        "audio_rms_db": _parse_rms(detected.stderr, mp4_path, 0),
        "audio_checks": audio_checks,
        "boundary_observations": boundaries,
        "dark_intervals": dark,
        "still_intervals": still,
    }


def verify_freshness(osp_path: Path, mp4_path: Path, report: dict[str, Any]) -> None:
    """Ensure a report is bound to the exact, current pair of output files."""
    if report.get("status") != "verified":
        raise VerificationError("Only a verified report can be fresh.")
    if report.get("osp_path") != str(osp_path.resolve()) or report.get("mp4_path") != str(mp4_path.resolve()):
        raise VerificationError("Report paths do not identify the current output pair.")
    if report.get("osp_sha256") != hash_file(osp_path) or report.get("mp4_sha256") != hash_file(mp4_path):
        raise VerificationError("Report hashes are stale for the current output pair.")
    verified_at = report.get("verified_at_ns")
    if not isinstance(verified_at, int) or verified_at < max(osp_path.stat().st_mtime_ns, mp4_path.stat().st_mtime_ns):
        raise VerificationError("Report verification timestamp predates its output pair.")


def _silence_intervals(stderr: str) -> list[tuple[float, float]]:
    starts = [float(value) for value in re.findall(r"silence_start: ([0-9.]+)", stderr)]
    ends = [float(value) for value in re.findall(r"silence_end: ([0-9.]+)", stderr)]
    return list(zip(starts, ends))


def _channel_rms(ffmpeg: str, path: Path, start: float, duration: float) -> dict[str, float]:
    """Compare entire intervals in the same stereo layout, including mono sources."""
    measured = subprocess.run(
        [ffmpeg, "-v", "info", "-nostdin", "-ss", f"{start:.9f}", "-t", f"{duration:.9f}",
         "-i", str(path), "-map", "0:a:0", "-vn", "-af",
         "aformat=channel_layouts=stereo,astats=reset=0", "-f", "null", "-"],
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return _parse_rms(measured.stderr, path, start)


def _parse_rms(stderr, path, start):
    levels = dict(re.findall(r"Channel: (\d+).*?RMS level dB: (-?(?:inf|[0-9.]+))", stderr, re.DOTALL))
    if set(levels) != {"1", "2"}:
        raise VerificationError(f"Missing audio measurements for {path} at {start} seconds.")
    return {channel: float(value) for channel, value in levels.items() if value != "-inf"}


def _boundary_observations(ffmpeg: str, mp4_path: Path, duration: float):
    """Collect advisory picture warnings during the existing full decode."""
    observed = subprocess.run(
        [ffmpeg, "-v", "info", "-nostdin", "-nostats", "-i", str(mp4_path), "-an", "-vf",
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
