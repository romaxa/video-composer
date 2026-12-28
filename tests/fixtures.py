"""Synthetic local media fixtures for native integration tests."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import subprocess


@dataclass(frozen=True)
class DurationBoundaryCase:
    source_dir: Path
    selected: tuple[Path, Path]
    decoy: Path


@dataclass(frozen=True)
class Phase2Case:
    """Synthetic multi-source control corpus; never points at personal media."""

    source_dir: Path
    sources: tuple[Path, Path, Path]
    annotations: tuple[dict[str, object], ...]


def create_media(
    ffmpeg_path: str,
    destination: Path,
    *,
    with_audio: bool,
    duration_seconds: int = 31,
    rate: int = 30,
    color: str | None = None,
    day: str | None = None,
) -> Path:
    """Create deterministic local media without touching real photos, clips, or camera input."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    command = [
        ffmpeg_path,
        "-v",
        "error",
        "-nostdin",
        "-y",
        "-f",
        "lavfi",
        "-i",
        (
            f"color=c={color}:s=320x180:r={rate}:d={duration_seconds}"
            if color
            else f"testsrc2=s=320x180:r={rate}:d={duration_seconds}"
        ),
    ]
    if with_audio:
        command += [
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=48000:duration={duration_seconds}",
        ]
    command += [
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
    ]
    if with_audio:
        command += ["-c:a", "aac", "-shortest"]
    if day:
        command += ["-metadata", f"creation_time={day}T12:00:00Z"]
    command.append(str(destination))
    subprocess.run(command, check=True, capture_output=True, text=True, timeout=90)
    return destination


def create_boundary_media(ffmpeg_path: str, source_dir: Path, duration_seconds: int) -> tuple[Path, Path]:
    """Create two visually distinct, non-overlapping source ranges covering a requested film."""
    scene_seconds = duration_seconds // 2 + 1
    return (
        create_media(
            ffmpeg_path,
            source_dir / "01-audio-blue.mp4",
            with_audio=True,
            duration_seconds=scene_seconds,
            color="blue",
        ),
        create_media(
            ffmpeg_path,
            source_dir / "02-silent-red.mp4",
            with_audio=False,
            duration_seconds=scene_seconds,
            color="red",
        ),
    )


def create_duration_boundary_case(
    ffmpeg_path: str, root: Path, duration_seconds: int
) -> DurationBoundaryCase:
    """Build only synthetic selected media plus one decoy for a full native boundary run."""
    source_dir = root / "sources"
    selected = create_boundary_media(ffmpeg_path, source_dir, duration_seconds)
    decoy = create_media(
        ffmpeg_path,
        source_dir / "unselected-decoy.mp4",
        with_audio=True,
        duration_seconds=1,
        color="green",
    )
    return DurationBoundaryCase(source_dir, selected, decoy)


def create_phase2_case(ffmpeg_path: str | None, root: Path) -> Phase2Case:
    """Only lavfi sources for native tests and tiny placeholders for parser tests."""
    folder = root / "sources"
    folder.mkdir()
    names = ("01-family-mountain.mp4", "02-ski-run.mp4", "03-late-finish.mp4")
    sources = tuple(folder / n for n in names)
    for i, path in enumerate(sources):
        if ffmpeg_path:
            create_media(
                ffmpeg_path,
                path,
                with_audio=i != 1,
                duration_seconds=32,
                color=("blue", "red", "green")[i],
                day="2000-01-01" if i < 2 else "2000-01-02",
            )
        else:
            path.write_bytes(path.name.encode())

    def truth(i, event, start, end, tags=(), **more):
        return dict(
            source_path=str(sources[i]),
            event_id=event,
            in_frame=start,
            out_frame=end,
            tags=frozenset(tags),
            day="2000-01-01" if i < 2 else "2000-01-02",
            **more,
        )

    annotations = (
        truth(0, "panorama", 0, 240, ["scenic"]),
        truth(0, "family", 240, 900, ["family", "mountain"]),
        truth(1, "road", 0, 120, ["road"], excluded=True),
        truth(1, "turn", 153, 174, ["turn"], boundary_frame=174),
        truth(1, "run", 240, 960, ["skiing"]),
        truth(2, "run", 240, 480, ["skiing"], repeated=True),
        truth(2, "late", 720, 900, ["skiing"], boundary_frame=900),
        truth(0, "day-one", 0, 900, participant="A"),
        truth(1, "similar-crossing", 0, 60, participant="participant_unknown"),
        truth(2, "first", 0, 62, participant="A"),
        truth(2, "second", 720, 900, participant="A"),
    )
    return Phase2Case(folder, sources, annotations)
