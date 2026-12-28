"""Local picture screening on bounded, low-resolution previews. Never retains frames."""

from __future__ import annotations

import subprocess
from bisect import bisect_right
from itertools import accumulate

from .archive import digest, read
from .model import FPS
from .pipeline import write_json_atomic

WIDTH, HEIGHT, RATE = 64, 36, 6
SIZE = WIDTH * HEIGHT
GRID = tuple(y * WIDTH + x for y in range(4, HEIGHT - 4, 4) for x in range(4, WIDTH - 4, 4))


def _shift(a, b):
    """Coarse whole-frame displacement. Discount steady pans and weak matches."""

    def cost(dx, dy):
        shift = dy * WIDTH + dx
        return sum(abs(a[i] - b[i + shift]) for i in GRID)

    base = cost(0, 0)
    if base < 4 * len(GRID):
        return 0, 0
    score, x, y = min((cost(x, y), x, y) for x in (-3, 0, 3) for y in (-3, 0, 3))
    return (x, y) if score < base * 0.72 else (0, 0)


def measure(raw):
    """Penalize sustained darkness, near-identical frames and repeated reversals."""
    n = len(raw) // SIZE
    if n < 1 or len(raw) % SIZE:
        raise ValueError("No usable picture samples")
    dark = frozen = soft = reversals = 0
    dark_run = still_run = longest_dark = longest_still = 0
    last, shift = None, (0, 0)
    for offset in range(0, len(raw), SIZE):
        frame = raw[offset : offset + SIZE]
        covered = sum(p < 40 for p in frame) >= 0.8 * SIZE
        dark += covered
        dark_run = dark_run + 1 if covered else 0
        longest_dark = max(longest_dark, dark_run)
        # A defocused image has little high-frequency detail at thumbnail scale.
        detail = sum(
            abs(4 * frame[i] - frame[i - 1] - frame[i + 1] - frame[i - WIDTH] - frame[i + WIDTH])
            for i in GRID
        ) / len(GRID)
        soft += detail < 6
        if last is not None:
            still = sum(abs(frame[i] - last[i]) for i in GRID) < 0.65 * len(GRID)
            frozen += still
            still_run = still_run + 1 if still else 0
            longest_still = max(longest_still, still_run)
            current = _shift(last, frame)
            if current[0] * shift[0] + current[1] * shift[1] < 0:
                reversals += 1
            shift = current
        last = frame
    flags = []
    if longest_dark >= RATE // 2 or dark > n / 2:
        flags.append("dark")
    if longest_still >= RATE:
        flags.append("frozen")
    if soft >= n * 0.75:
        flags.append("soft")
    if reversals >= max(3, n * 0.15):
        flags.append("shake")
    penalty = (
        100 * ("dark" in flags)
        + 60 * ("frozen" in flags)
        + 15 * ("soft" in flags)
        + 20 * ("shake" in flags)
        + (90 * dark + 35 * frozen + 6 * soft + 15 * reversals) / n
    )
    return dict(samples=n, flags=flags, penalty=round(penalty, 3))


def _inspect(ffmpeg, media, start, length, cache):
    key = digest([1, media.sha256, start, length, WIDTH, HEIGHT, RATE])
    slot = cache / ("screen-" + key + ".json")
    saved = read(slot)
    result = saved.get("result")
    if result and saved.get("digest") == digest([key, result]):
        return result
    raw = subprocess.check_output(
        [
            ffmpeg,
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-protocol_whitelist",
            "file",
            "-ss",
            f"{start / FPS:.9f}",
            "-t",
            f"{length / FPS:.9f}",
            "-i",
            str(media.path),
            "-map",
            "0:V:0",
            "-an",
            "-vf",
            f"fps={RATE},scale={WIDTH}:{HEIGHT}:flags=area,format=gray",
            "-f",
            "rawvideo",
            "-",
        ],
        stderr=subprocess.PIPE,
        timeout=60,
    )
    if len(raw) // SIZE + 1 < length * RATE // FPS:
        raise ValueError("Incomplete preview")
    result = measure(raw)
    write_json_atomic(slot, dict(result=result, digest=digest([key, result])))
    return result


def screen(ffmpeg, catalog, windows, protected, cache):
    """Give each unreserved window a disjoint search region and prefer intact shots."""
    edges = [0, *accumulate(s.duration_frames for s in catalog)]
    final = []
    rows = []
    for i, (start, stop) in enumerate(windows):
        length = stop - start
        left = (windows[i - 1][1] + start) // 2 if i else 0
        right = (windows[i + 1][0] + stop) // 2 if i + 1 < len(windows) else edges[-1]
        reserved = any(a < stop and start < b for a, b in protected)
        if reserved or right - left == length:
            final.append((start, stop))
            rows.append(
                dict(
                    original=start,
                    selected=start,
                    frames=length,
                    reason="protected" if reserved else "no_slack",
                )
            )
            continue

        def evaluate(at, span_length):
            pos = bisect_right(edges, at) - 1
            flags = []
            penalty = 0
            cursor = at
            parts = 0
            while cursor < at + span_length:
                span = min(at + span_length, edges[pos + 1]) - cursor
                try:
                    info = _inspect(ffmpeg, catalog[pos], cursor - edges[pos], span, cache)
                except (subprocess.SubprocessError, ValueError):
                    info = dict(flags=["unreadable"], penalty=500)
                flags.extend(info["flags"])
                penalty = max(penalty, info["penalty"])
                cursor += span
                pos += 1
                parts += 1
            return dict(
                start=at, flags=sorted(set(flags)), parts=parts, penalty=penalty + 8 * (parts - 1)
            )

        # Keep an evenly distributed center option. Search both sides, preferring
        # the closest intact interval if an alternative crosses a file boundary.
        options = [start]
        for anchor in ((left + start) // 2, (start + right - length + 1) // 2):
            if anchor == start:
                continue
            pos = bisect_right(edges, anchor) - 1
            if anchor + length > edges[pos + 1]:
                fits = [
                    at
                    for at in (edges[pos + 1] - length, edges[pos + 1])
                    if left <= at <= right - length
                    and at not in options
                    and edges[bisect_right(edges, at)] >= at + length
                ]
                if fits:
                    anchor = min(fits, key=lambda at: abs(at - anchor))
            if anchor not in options:
                options.append(anchor)
        candidates = []
        for at in sorted(options, key=lambda value: abs(value - start)):
            candidates.append(evaluate(at, length))
            # No later option can improve on an uninterrupted, clean interval.
            if candidates[-1]["penalty"] == 0:
                break
        best = min(candidates, key=lambda c: (c["penalty"], abs(start - c["start"])))
        chosen = best["start"]
        final.append((chosen, chosen + length))
        rows.append(
            dict(
                original=start,
                selected=chosen,
                frames=length,
                flags=best["flags"],
                candidates=candidates,
                reason="screened",
            )
        )
    return final, dict(schema_version=1, sample_fps=RATE, windows=rows)


def motion_cues(ffmpeg, source, *, dark_spans=None):
    """Strongest short motion/scene change per 4s, bounded to one minute of pixels."""
    from .sampling import LocalEventCue

    # Track sustained cover across decoder chunks, including a dark tail.
    begin = None
    stride = FPS//RATE
    def close(at):
        if begin is not None and at-begin >= stride*(RATE//2):
            dark_spans.append((max(0, begin-stride), min(source.duration_frames, at+stride)))

    for start in range(0, source.duration_frames, 60*FPS):
        raw = subprocess.check_output([
            ffmpeg, "-v", "error", "-nostdin", "-protocol_whitelist", "file",
            "-ss", str(start/FPS), "-i", str(source.path), "-map", "0:V:0", "-an",
            "-frames:v", str(60*RATE), "-vf", f"fps={RATE},scale={WIDTH}:{HEIGHT},format=gray",
            "-f", "rawvideo", "-"], stderr=subprocess.PIPE, timeout=90)
        if dark_spans is not None:
            for i in range(len(raw)//SIZE):
                position = start + i*stride
                frame = raw[i*SIZE:(i+1)*SIZE]
                if sum(p < 40 for p in frame) >= 0.8*SIZE:
                    if begin is None:
                        begin = position
                elif begin is not None:
                    close(position)
                    begin = None
        peaks = {}
        for i in range(1, len(raw)//SIZE):
            a, b = raw[(i-1)*SIZE:i*SIZE], raw[i*SIZE:(i+1)*SIZE]
            delta = sum(abs(a[j]-b[j]) for j in GRID)/len(GRID)
            block = i//(4*RATE)
            if delta >= 12 and delta > peaks.get(block, (0,))[0]:
                peaks[block] = (delta, start+i*FPS//RATE)
        for _, frame in peaks.values():
            yield LocalEventCue(source.resolved_path, frame)
    if dark_spans is not None:
        close(source.duration_frames)
