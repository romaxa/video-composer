"""Pure, frame-grid cut-list data model and integrity invariants."""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterable


FPS = 30
SCHEMA_VERSION = 1
MIN_DURATION_SECONDS = 60
MAX_DURATION_SECONDS = 300


@dataclass(frozen=True)
class Source:
    """A local source snapshot known to the cut-list planner."""

    path: Path
    size: int
    mtime_ns: int
    duration_frames: int
    has_audio: bool
    sha256: str | None = None
    capture_day: int | None = None

    @property
    def resolved_path(self) -> str:
        return str(self.path.expanduser().resolve())

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.resolved_path,
            "size": self.size,
            "mtime_ns": self.mtime_ns,
            "duration_frames": self.duration_frames,
            "has_audio": self.has_audio,
            "sha256": self.sha256,
            **({"capture_day": self.capture_day} if self.capture_day is not None else {}),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "Source":
        return cls(
            path=Path(_require(payload, "path", str)),
            size=_require(payload, "size", int),
            mtime_ns=_require(payload, "mtime_ns", int),
            duration_frames=_require(payload, "duration_frames", int),
            has_audio=_require(payload, "has_audio", bool),
            sha256=_optional(payload, "sha256", str),
            capture_day=_optional(payload, "capture_day", int),
        )


@dataclass(frozen=True)
class Scene:
    """One half-open source interval placed on the half-open output timeline."""

    source_path: str
    source_in_frame: int
    source_out_frame: int
    timeline_in_frame: int
    timeline_out_frame: int
    has_audio: bool

    @property
    def duration_frames(self) -> int:
        return self.source_out_frame - self.source_in_frame

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_path": self.source_path,
            "source_in_frame": self.source_in_frame,
            "source_out_frame": self.source_out_frame,
            "timeline_in_frame": self.timeline_in_frame,
            "timeline_out_frame": self.timeline_out_frame,
            "has_audio": self.has_audio,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "Scene":
        return cls(
            source_path=_require(payload, "source_path", str),
            source_in_frame=_require(payload, "source_in_frame", int),
            source_out_frame=_require(payload, "source_out_frame", int),
            timeline_in_frame=_require(payload, "timeline_in_frame", int),
            timeline_out_frame=_require(payload, "timeline_out_frame", int),
            has_audio=_require(payload, "has_audio", bool),
        )


@dataclass(frozen=True)
class CutList:
    """Versioned, serializable source of truth for native assembly."""

    schema_version: int
    fps: int
    target_frames: int
    scenes: tuple[Scene, ...]
    sources: tuple[Source, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "fps": self.fps,
            "target_frames": self.target_frames,
            "sources": [source.to_dict() for source in self.sources],
            "scenes": [scene.to_dict() for scene in self.scenes],
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "CutList":
        sources = payload.get("sources")
        scenes = payload.get("scenes")
        if not isinstance(sources, list) or not isinstance(scenes, list):
            raise ValueError("Cut list must contain source and scene arrays.")
        cut_list = cls(
            schema_version=_require(payload, "schema_version", int),
            fps=_require(payload, "fps", int),
            target_frames=_require(payload, "target_frames", int),
            sources=tuple(Source.from_dict(item) for item in sources if isinstance(item, dict)),
            scenes=tuple(Scene.from_dict(item) for item in scenes if isinstance(item, dict)),
        )
        if len(cut_list.sources) != len(sources) or len(cut_list.scenes) != len(scenes):
            raise ValueError("Cut list arrays may contain only objects.")
        validate_cut_list(cut_list)
        return cut_list

    def with_sources(self, sources: Iterable[Source]) -> "CutList":
        return replace(self, sources=tuple(sources))


class InsufficientMaterial(ValueError):
    """Measured material deficit raised before any native editor call."""

    def __init__(self, available_frames: int, target_frames: int) -> None:
        self.available_frames = available_frames
        self.target_frames = target_frames
        self.missing_frames = target_frames - available_frames
        if available_frames < MIN_DURATION_SECONDS * FPS:
            self.suggested_duration_seconds: int | None = None
            self.advice = "Please add selected sources; fewer than 60 seconds of unique material is available."
        else:
            self.suggested_duration_seconds = min(MAX_DURATION_SECONDS, available_frames // FPS)
            self.advice = (
                "Reduce --duration-seconds to "
                f"{self.suggested_duration_seconds} or add selected sources."
            )
        super().__init__(
            "Insufficient unique source frames: "
            f"available_frames={available_frames}, target_frames={target_frames}, "
            f"missing_frames={self.missing_frames}. {self.advice}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "available_frames": self.available_frames,
            "target_frames": self.target_frames,
            "missing_frames": self.missing_frames,
            "suggested_duration_seconds": self.suggested_duration_seconds,
            "advice": self.advice,
        }


def build_cut_list(sources: Iterable[Source], target_frames: int) -> CutList:
    """Consume each normalized source once, trimming only the final scene."""
    if isinstance(target_frames, bool) or not isinstance(target_frames, int) or target_frames <= 0:
        raise ValueError("target_frames must be a positive integer.")
    normalized = tuple(sorted((_normalize_source(source) for source in sources), key=lambda source: source.resolved_path))
    _validate_sources(normalized)
    available_frames = sum(source.duration_frames for source in normalized)
    if available_frames < target_frames:
        raise InsufficientMaterial(available_frames, target_frames)

    remaining = target_frames
    timeline = 0
    scenes: list[Scene] = []
    selected_sources: list[Source] = []
    for source in normalized:
        if remaining == 0:
            break
        take = min(source.duration_frames, remaining)
        scenes.append(
            Scene(
                source_path=source.resolved_path,
                source_in_frame=0,
                source_out_frame=take,
                timeline_in_frame=timeline,
                timeline_out_frame=timeline + take,
                has_audio=source.has_audio,
            )
        )
        selected_sources.append(source)
        timeline += take
        remaining -= take
    cut_list = CutList(SCHEMA_VERSION, FPS, target_frames, tuple(scenes), tuple(selected_sources))
    validate_cut_list(cut_list)
    return cut_list


def validate_cut_list(cut_list: CutList) -> None:
    """Reject timing and source-identity invariants before native assembly."""
    if cut_list.schema_version != SCHEMA_VERSION:
        raise ValueError(f"Unsupported cut-list schema version: {cut_list.schema_version}.")
    if cut_list.fps != FPS:
        raise ValueError(f"Cut list fps must be {FPS}.")
    if isinstance(cut_list.target_frames, bool) or not isinstance(cut_list.target_frames, int) or cut_list.target_frames <= 0:
        raise ValueError("Cut list target_frames must be a positive integer.")
    if not cut_list.scenes:
        raise ValueError("Cut list must contain at least one scene.")

    _validate_sources(cut_list.sources)
    sources_by_path = {source.resolved_path: source for source in cut_list.sources}
    if len(sources_by_path) != len(cut_list.sources):
        raise ValueError("Cut list source records must be unique by resolved path.")

    timeline = 0
    seen_ranges: set[tuple[str, int, int]] = set()
    source_ranges: dict[str, list[tuple[int, int]]] = {}
    for scene in cut_list.scenes:
        _validate_scene_types(scene)
        if scene.source_path not in sources_by_path:
            raise ValueError(f"Scene source is absent from cut-list snapshots: {scene.source_path}")
        source = sources_by_path[scene.source_path]
        if not 0 <= scene.source_in_frame < scene.source_out_frame <= source.duration_frames:
            raise ValueError(f"Invalid source frame range for {scene.source_path}.")
        if scene.timeline_in_frame != timeline:
            raise ValueError("Output timeline must be contiguous from frame 0 without gaps or overlap.")
        if scene.timeline_out_frame - scene.timeline_in_frame != scene.duration_frames:
            raise ValueError("Source and output scene durations must match.")
        if scene.timeline_out_frame <= scene.timeline_in_frame:
            raise ValueError("Timeline scene ranges must be non-empty.")
        identity = source.sha256 or scene.source_path
        key = (identity, scene.source_in_frame, scene.source_out_frame)
        if key in seen_ranges:
            raise ValueError("Duplicate source frame range in cut list.")
        seen_ranges.add(key)
        source_ranges.setdefault(identity, []).append((scene.source_in_frame, scene.source_out_frame))
        timeline = scene.timeline_out_frame

    if timeline != cut_list.target_frames:
        raise ValueError("Cut list timeline duration must equal target_frames exactly.")
    for identity, ranges in source_ranges.items():
        ranges.sort()
        for previous, following in zip(ranges, ranges[1:]):
            if following[0] < previous[1]:
                raise ValueError(f"Overlapping source frame ranges for {identity}.")


def _normalize_source(source: Source) -> Source:
    if not isinstance(source, Source):
        raise ValueError("Cut-list sources must be Source records.")
    return replace(source, path=source.path.expanduser().resolve())


def _validate_sources(sources: Iterable[Source]) -> None:
    for source in sources:
        if source.size < 0 or source.mtime_ns < 0:
            raise ValueError(f"Invalid source snapshot for {source.resolved_path}.")
        if isinstance(source.duration_frames, bool) or not isinstance(source.duration_frames, int) or source.duration_frames <= 0:
            raise ValueError(f"Source duration must be a positive frame count: {source.resolved_path}.")
        if source.sha256 is not None and (len(source.sha256) != 64 or any(character not in "0123456789abcdef" for character in source.sha256)):
            raise ValueError(f"Invalid SHA-256 digest for {source.resolved_path}.")


def _validate_scene_types(scene: Scene) -> None:
    if not isinstance(scene.source_path, str) or not scene.source_path:
        raise ValueError("Scene source_path must be a non-empty string.")
    for field in (scene.source_in_frame, scene.source_out_frame, scene.timeline_in_frame, scene.timeline_out_frame):
        if isinstance(field, bool) or not isinstance(field, int):
            raise ValueError("Scene frame bounds must be integers.")


def _require(payload: dict[str, Any], key: str, expected_type: type[Any]) -> Any:
    value = payload.get(key)
    if isinstance(value, bool) and expected_type is int:
        raise ValueError(f"Cut-list field {key} must be {expected_type.__name__}.")
    if not isinstance(value, expected_type):
        raise ValueError(f"Cut-list field {key} must be {expected_type.__name__}.")
    return value


def _optional(payload: dict[str, Any], key: str, expected_type: type[Any]) -> Any | None:
    value = payload.get(key)
    if value is not None and not isinstance(value, expected_type):
        raise ValueError(f"Cut-list field {key} must be {expected_type.__name__} or null.")
    return value
