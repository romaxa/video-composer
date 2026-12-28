"""Local movement cues for reviewing a cut. No frames are saved or transmitted."""

from __future__ import annotations

import math
import subprocess
import sys
from pathlib import Path
from statistics import median, median_low

from .archive import digest, read, stamp
from .model import FPS
from .moments import gaps, merged
from .pipeline import _probe_video, write_json_atomic
from .verify import hash_file

RATE = 6
SIDE = 384
CONTEXT = 30 * FPS


def _movement(previous, current):
    """Score clusters of features that move differently from the background."""
    import cv2 as cv
    import numpy as np

    features = cv.goodFeaturesToTrack(previous, 350, 0.004, 5, blockSize=5)
    if features is None or len(features) < 12:
        return [0.0, 0.0]
    points, ok, errors = cv.calcOpticalFlowPyrLK(
        previous, current, features, None, winSize=(19, 19), maxLevel=3
    )
    valid = (ok.ravel() == 1) & (errors.ravel() < 20)
    a, b = features[valid, 0], points[valid, 0]
    if len(a) < 10:
        return [0.0, 0.0]
    transform, inliers = cv.estimateAffinePartial2D(a, b, ransacReprojThreshold=2)
    if transform is None:
        return [0.0, 0.0]
    residual = np.linalg.norm(cv.transform(a[None], transform)[0] - b, axis=1)
    camera = np.median(np.linalg.norm(a - b, axis=1))
    # Reject small tracking errors and limit the vote of any single point.
    weights = np.where(residual > max(2, np.median(residual) * 3), np.minimum(residual, 36), 0)
    x, y = (a * 12 / SIDE).astype(int).T
    grid = np.zeros((12, 12))
    np.add.at(grid, (y, x), weights)
    peak = cv.boxFilter(grid, -1, (3, 3), normalize=False, borderType=cv.BORDER_CONSTANT).max()
    stability = float(inliers.mean() / (1 + camera / 12))
    return [round(float(peak * inliers.mean() * stability), 3), round(stability, 3)]


def _decode(path, start, end, ffmpeg, hardware):
    import cv2 as cv
    import numpy as np

    cv.setNumThreads(1)
    filters = (
        f"fps={RATE}:start_time=0,scale={SIDE}:{SIDE}:force_original_aspect_ratio=decrease:"
        f"flags=fast_bilinear,pad={SIDE}:{SIDE}:(ow-iw)/2:(oh-ih)/2,format=gray"
    )
    acceleration = ["-hwaccel", "videotoolbox"] if hardware else ["-threads", "4"]
    cmd = [
        ffmpeg,
        "-v",
        "error",
        "-xerror",
        "-nostdin",
        *acceleration,
        "-ss",
        str(start / FPS),
        "-i",
        str(path),
        "-t",
        str((end - start) / FPS),
        "-map",
        "0:v:0",
        "-an",
        "-sn",
        "-dn",
        "-vf",
        filters,
        "-f",
        "rawvideo",
        "pipe:1",
    ]
    scores = []
    previous = None
    with subprocess.Popen(cmd, stdout=subprocess.PIPE) as process:
        try:
            while data := process.stdout.read(SIDE * SIDE):
                if len(data) != SIDE * SIDE:
                    raise ValueError("Incomplete motion sample.")
                frame = np.frombuffer(data, dtype=np.uint8).reshape(SIDE, SIDE)
                if previous is not None:
                    scores.append(_movement(previous, frame))
                previous = frame
        finally:
            process.stdout.close()
        if process.wait():
            raise subprocess.CalledProcessError(process.returncode, cmd)
    if not _valid(scores, start, end):
        raise ValueError("Incomplete motion scan. Check the source and decoder.")
    return scores


def _valid(scores, start, end):
    return (
        isinstance(scores, list)
        and abs(len(scores) + 1 - (end - start) * RATE / FPS) <= 1.1
        and all(
            isinstance(pair, list)
            and len(pair) == 2
            and all(type(v) in (int, float) for v in pair)
            and 0 <= pair[0] <= 12600
            and 0 <= pair[1] <= 1
            for pair in scores
        )
    )


def contexts(duration, used):
    # Full short takes. On long runs only inspect the neighborhood of each cut.
    if duration <= 2 * CONTEXT:
        return [(0, duration)]
    return merged(
        (max(0, boundary - CONTEXT), min(duration, boundary + CONTEXT))
        for a, b in used
        for boundary in (a, b)
    )


def suggestions(scores, start, end, used):
    """Find up to two sustained bursts outside the edit and retain context."""
    step = FPS // RATE
    width = 4 * RATE
    if len(scores) < width:
        return []
    # Count movement only when that same sample has a trackable background.
    # A pan followed by stillness otherwise passes two independent medians.
    movement = [value if stable >= 0.5 else 0 for value, stable in scores]
    stability = [stable for _, stable in scores]
    threshold = max(12, 1.5 * median(movement))
    candidates = []
    for a, b in gaps(start, end, used):
        first = math.ceil((a - start) / step)
        last = min(len(scores), (b - start) // step)
        for i in range(first, last - width + 1):
            value = median_low(movement[i : i + width])
            confidence = median(stability[i : i + width])
            if value >= threshold:
                candidates.append((value * confidence, start + i * step))
    chosen = []
    for _, at in sorted(candidates, key=lambda item: -item[0]):
        if all(abs(at - other) >= 5 * FPS for other in chosen):
            chosen.append(at)
            if len(chosen) == 2:
                break
    return merged((max(start, t - 3 * FPS), min(end, t + 8 * FPS)) for t in chosen)


def scan(path: Path, expected: str, used, cache: Path, ffmpeg, ffprobe):
    """Cache numeric scores, independent of protected moments and crop settings."""
    import cv2 as cv

    before = stamp(path)
    duration = _probe_video(ffprobe, path).duration_frames
    used = merged(used)
    if used[-1][1] > duration + 1:
        raise ValueError(f"Cut beyond video bounds in {path.name}")
    windows = []
    reused = 0
    scanned = 0
    verified = False
    for start, end in contexts(duration, used):
        if not any(b - a >= 4 * FPS for a, b in gaps(start, end, used)):
            continue
        key = [2, expected, before, start, end, RATE, SIDE, cv.__version__, str(ffmpeg)]
        slot = cache / ("motion-" + digest(key) + ".json")
        data = read(slot)
        scores = data.get("scores")
        if data.get("key") == key and _valid(scores, start, end) and digest(scores) == data.get("digest"):
            reused += 1
        else:
            if not verified and hash_file(path) != expected:
                raise ValueError(f"Changed video file {path.name}")
            verified = True
            try:
                scores = _decode(path, start, end, ffmpeg, sys.platform == "darwin")
            except (subprocess.CalledProcessError, ValueError):
                if sys.platform != "darwin":
                    raise
                scores = _decode(path, start, end, ffmpeg, False)
            if stamp(path) != before:
                raise ValueError("Source changed during motion scan.")
            write_json_atomic(slot, {"key": key, "scores": scores, "digest": digest(scores)})
        scanned += end - start
        windows.extend(suggestions(scores, start, end, used))
    if stamp(path) != before:
        raise ValueError("Source changed during motion scan.")
    return {
        "source": path.name,
        "sha256": expected,
        "scanned_s": round(scanned / FPS, 3),
        "reused_windows": reused,
        "review_s": [[round(a / FPS, 3), round(b / FPS, 3)] for a, b in merged(windows)],
    }
