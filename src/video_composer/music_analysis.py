"""Local audio measurements for soundtrack shortlists. No model, service or tag writes."""

from __future__ import annotations

import json
import math
import re
import subprocess
import sys
from array import array
from pathlib import Path

_SAMPLE_RATE = 8000
_HOP = _SAMPLE_RATE // 100  # 10 ms between envelope samples.
_WINDOW = 24  # Decode at most this many seconds per candidate.
_TAGS = "title,artist,genre,bpm,BPM,TBPM,tempo,tmpo,instrumental,INSTRUMENTAL,vocals,VOCALS"

# Soft preferences for energy, tempo, dynamics and genre. A genre match alone
# should never outweigh a poorly fitting recording or excessive repetition.
_PROFILES = {
    "calm": (0.25, 78, 0.38, "acoustic ambient chill chillout downtempo folk jazz lounge meditation piano"),
    "cinematic": (0.55, 100, 0.75, "cinematic classical epic instrumental orchestral score soundtrack trailer"),
    "playful": (0.61, 115, 0.46, "disco funk indie latin pop reggae swing upbeat"),
    "energetic": (0.84, 140, 0.30, "dance electronic edm house metal punk rock techno trance"),
    "balanced": (0.51, 106, 0.48, ""),
}


def _unit(x):
    return max(0.0, min(1.0, x))


def _run(cmd):
    try:
        return subprocess.check_output(cmd, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
    except (OSError, subprocess.SubprocessError):
        raise ValueError("Could not read local audio with FFmpeg or ffprobe.") from None


def _positive(value):
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _metadata(path, ffprobe):
    fields = f"format=duration:stream=duration:format_tags={_TAGS}:stream_tags={_TAGS}"
    raw = _run([str(ffprobe), "-v", "error", "-protocol_whitelist", "file", "-select_streams", "a:0",
                "-show_entries", fields, "-of", "json", str(path)])
    info = json.loads(raw)
    if not info.get("streams"):
        raise ValueError("No audio stream in soundtrack candidate.")
    stream, container = info["streams"][0], info.get("format", {})
    seconds = _positive(stream.get("duration")) or _positive(container.get("duration"))
    if not seconds:
        raise ValueError("No usable soundtrack duration.")
    tags = {}
    for section in (container, stream):
        for key, value in section.get("tags", {}).items():
            if isinstance(value, str) and value.strip():
                tags[key.casefold()] = " ".join(value.split())[:200]
    return seconds, tags


def _instrumental(tags):
    """Only explicit metadata can classify a candidate. Unknown is distinct from false."""
    for key in ("instrumental", "vocals"):
        value = tags.get(key, "").casefold()
        if value in ("true", "yes", "1"):
            return key == "instrumental"
        if value in ("false", "no", "0", "none"):
            return key == "vocals"
    if (tags.get("genre", "").casefold() == "instrumental"
            or re.search(r"[(\[]instrumental(?: version)?[)\]]$", tags.get("title", ""), re.IGNORECASE)):
        return True
    return None


def _tempo(levels):
    """Estimate a pulse by correlating changes in a smoothed onset envelope."""
    if len(levels) < 500:
        return None, 0.0
    # Ignore sub-dB fluctuations within steady tones. Spread abrupt attacks
    # over 30 ms, so beats that fall between two time bins remain detectable.
    attacks = [max(0.0, b - a * 1.12) for a, b in zip(levels, levels[1:])]  # noqa: RUF007 (Python 3.9)
    if sum(attacks) < 3 * max(levels):
        return None, 0.0
    env = [a + 2 * b + c for a, b, c in zip(attacks, attacks[1:], attacks[2:])]
    mean = sum(env) / len(env)
    env = [value - mean for value in env]
    norm = sum(value * value for value in env)
    if norm == 0:
        return None, 0.0
    # Restrict estimates to 60–188 BPM. Favor a shorter pulse over multiples
    # of its period when both match equally well.
    corr = {k: sum(a * b for a, b in zip(env, env[k:])) / norm for k in range(31, 102)}
    threshold = max(0.13, 0.8 * max(corr.values()))
    lag = next((k for k in range(32, 101)
                if corr[k] >= threshold and corr[k] >= max(corr[k - 1], corr[k + 1])), None)
    if lag is None:
        return None, 0.0
    left, peak, right = corr[lag - 1], corr[lag], corr[lag + 1]
    curvature = 2 * peak - left - right
    position = lag + (right - left) / (2 * curvature) if curvature else lag
    return round(6000 / position, 1), round(_unit(peak), 3)


def _measure(raw, tags):
    samples = array("h")
    samples.frombytes(raw)
    if sys.byteorder != "little":
        samples.byteswap()
    if len(samples) < _HOP * 25:
        raise ValueError("Soundtrack has too little decodable audio.")
    powers = []
    for i in range(0, len(samples) - _HOP + 1, _HOP):
        block = samples[i:i + _HOP]
        powers.append(sum(x * x for x in block))
    total = sum(powers)
    db = 10 * math.log10(max(1, total) / (len(powers) * _HOP * 32768**2))
    if db < -65:
        raise ValueError("No usable sound in the sampled interval.")
    # Relative high-frequency content from the first difference, and a robust
    # dynamic range excluding digital silence. These are scaled descriptors.
    delta = sum((a - b) ** 2 for a, b in zip(samples, samples[1:]))  # noqa: RUF007 (Python 3.9)
    brightness = _unit((math.sqrt(delta / total) - 0.1) / 0.75)
    floor = max(powers) * 0.0001
    ordered = sorted(p for p in powers if p > floor)
    spread = 10 * math.log10(ordered[int(len(ordered) * 0.9)] / ordered[len(ordered) // 5])
    dynamics = _unit(spread / 18)
    bpm = next((n for key in ("bpm", "tbpm", "tempo", "tmpo")
                if (n := _positive(tags.get(key))) and 30 <= n <= 300), None)
    if bpm is not None:
        source, confidence = "tag", 1.0
    else:
        bpm, confidence = _tempo([math.sqrt(p) for p in powers])
        source = "estimate" if bpm is not None else "unknown"
    pace = 0.5 if bpm is None else _unit((bpm - 65) / 95)
    energy = 0.38 * brightness + 0.35 * _unit((db + 32) / 23) + 0.27 * pace
    return {
        "db": round(db, 2), "brightness": round(brightness, 3), "dynamics": round(dynamics, 3),
        "bpm": bpm, "bpm_source": source, "bpm_confidence": confidence, "energy": round(energy, 3),
    }


def analyze(path: Path, ffmpeg: str, ffprobe: str) -> dict:
    """Measure a bounded interior excerpt. Never retain PCM or infer a singer from sound."""
    path = Path(path).expanduser().absolute()
    if not path.is_file():
        raise ValueError("Choose an existing local audio file.")
    seconds, tags = _metadata(path, ffprobe)
    start = max(0, min(seconds * 0.28, seconds - _WINDOW))
    raw = _run([str(ffmpeg), "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file",
                "-threads", "1", "-ss", f"{start:.3f}", "-i", str(path), "-map", "0:a:0", "-vn", "-sn", "-dn",
                "-t", str(_WINDOW), "-ar", str(_SAMPLE_RATE), "-ac", "1", "-f", "s16le", "-"])
    if len(raw) < 2 * _SAMPLE_RATE * min(_WINDOW, seconds) * 0.9:
        raise ValueError("Soundtrack ended before the expected sample was decoded.")
    return {
        "duration": seconds, "title": tags.get("title", ""), "artist": tags.get("artist", ""),
        "genre": tags.get("genre", ""), "instrumental": _instrumental(tags),
        **_measure(raw, tags),
    }


def score(track: dict, theme: str, seconds: float) -> float:
    """Rank a measured track for a movie. Scores are relative preferences, not probabilities."""
    if theme not in _PROFILES or not _positive(seconds) or not _positive(track.get("duration")):
        raise ValueError("Choose a known theme and positive track and film durations.")
    energy, tempo, dynamics, genres = _PROFILES[theme]
    bpm = track.get("bpm")
    pace = 0.5
    if bpm:
        confidence = _unit(track.get("bpm_confidence", 1.0) * 2)
        pace += confidence * (_unit(1 - abs(bpm - tempo) / 65) - 0.5)
    ratio = float(track["duration"]) / float(seconds)
    duration = _unit(ratio / 0.9) if ratio < 0.9 else max(0.55, 1 - max(0, ratio - 1.1) * 0.35)
    genre = bool(set(re.findall(r"[a-z]+", track.get("genre", "").casefold())) & set(genres.split()))
    fit = 42 * _unit(1 - abs(track["energy"] - energy) / 0.65)
    fit += 20 * pace + 12 * _unit(1 - abs(track.get("dynamics", 0.5) - dynamics))
    fit += 18 * duration + (8 if genre else 4 if theme == "balanced" else 0)
    return round(fit, 2)
