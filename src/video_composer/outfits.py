"""Private, local-only outfit evidence.

This module deliberately records observations rather than identity claims.  It
never imports the review boundary: sample paths, boxes, tracks and feature
distances stay in this local layer.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
import subprocess
from typing import Iterable, Mapping, Sequence

from .model import Source, CutList


UNKNOWN_PARTICIPANT = "participant_unknown"


def _finite_number(value: object, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ValueError(f"{field} must be a finite number")
    return float(value)


def _text(value: object, field: str, *, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value.strip()


def _integer(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field} must be a non-negative integer")
    return value


def _box(value: object, field: str = "box") -> tuple[float, float, float, float]:
    if not isinstance(value, (tuple, list)) or len(value) != 4:
        raise ValueError(f"{field} must contain normalized x, y, width and height")
    values = tuple(value)
    x, y, width, height = (_finite_number(item, field) for item in values)
    if not (
        0 <= x < 1
        and 0 <= y < 1
        and 0 < width <= 1
        and 0 < height <= 1
        and x + width <= 1
        and y + height <= 1
    ):
        raise ValueError(f"{field} must be a normalized in-image rectangle")
    return (x, y, width, height)


def _cues(value: object) -> tuple[str, ...]:
    if not isinstance(value, (tuple, list)) or not value:
        raise ValueError("visible_cues must be a non-empty list of local observed cues")
    parsed = tuple(_text(item, "visible_cue") for item in value)
    if len(set(parsed)) != len(parsed):
        raise ValueError("visible_cues must not repeat")
    return parsed  # type: ignore[return-value]


@dataclass(frozen=True)
class OutfitSpec:
    """One private wardrobe input; words and/or a local crop are allowed."""

    label: str
    description: str | None = None
    sample_path: Path | None = None
    sample_box: tuple[float, float, float, float] | None = None
    day_key: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "label", _text(self.label, "label"))
        if self.description is not None:
            object.__setattr__(self, "description", _text(self.description, "description"))
        if self.day_key is not None:
            object.__setattr__(self, "day_key", _text(self.day_key, "day_key"))
        if self.sample_path is not None:
            sample = Path(self.sample_path).expanduser()
            if not sample.is_absolute():
                raise ValueError("sample_path must be an absolute local path")
            object.__setattr__(self, "sample_path", sample.resolve(strict=False))
            if self.sample_box is None:
                raise ValueError("sample_box is required with sample_path")
        elif self.sample_box is not None:
            raise ValueError("sample_box requires sample_path")
        if self.sample_box is not None:
            object.__setattr__(self, "sample_box", _box(self.sample_box, "sample_box"))
        if self.description is None and self.sample_path is None:
            raise ValueError("an outfit needs a description, a local sample, or both")

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "label": self.label,
            "description": self.description,
            "sample_path": str(self.sample_path) if self.sample_path else None,
            "sample_box": list(self.sample_box) if self.sample_box else None,
            "day_key": self.day_key,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> "OutfitSpec":
        expected = {"schema_version", "label", "description", "sample_path", "sample_box", "day_key"}
        if (
            set(payload) != expected
            or type(payload.get("schema_version")) is not int
            or payload.get("schema_version") != 1
        ):
            raise ValueError("outfit specification schema is invalid")
        path = payload["sample_path"]
        if path is not None and not isinstance(path, str):
            raise ValueError("sample_path must be a string or null")
        return cls(
            payload["label"],
            payload["description"],
            Path(path) if isinstance(path, str) else None,
            _box(payload["sample_box"], "sample_box") if payload["sample_box"] is not None else None,
            payload["day_key"],
        )


@dataclass(frozen=True)
class OutfitPolicy:
    continuity_frames: int = 3
    feature_distance_limit: float = 0.35
    separation_margin: float = 0.08

    def __post_init__(self) -> None:
        if (
            isinstance(self.continuity_frames, bool)
            or not isinstance(self.continuity_frames, int)
            or self.continuity_frames != 3
            or not 0 < _finite_number(self.feature_distance_limit, "feature_distance_limit") < 1
            or not 0 < _finite_number(self.separation_margin, "separation_margin") < 1
        ):
            raise ValueError("outfit policy defaults must remain proposed local values")

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "status": "proposed_default",
            "continuity_frames": self.continuity_frames,
            "feature_distance_limit": self.feature_distance_limit,
            "separation_margin": self.separation_margin,
        }


@dataclass(frozen=True)
class LocalObservation:
    frame_index: int
    box: tuple[float, float, float, float]
    track_id: str
    visible_cues: tuple[str, ...]
    feature_distance: float | None
    action: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "frame_index", _integer(self.frame_index, "frame_index"))
        object.__setattr__(self, "box", _box(self.box))
        object.__setattr__(self, "track_id", _text(self.track_id, "track_id"))
        object.__setattr__(self, "visible_cues", _cues(self.visible_cues))
        if self.feature_distance is not None:
            distance = _finite_number(self.feature_distance, "feature_distance")
            if not 0 <= distance <= 1:
                raise ValueError("feature_distance must be a local finite distance in 0..1")
            object.__setattr__(self, "feature_distance", distance)
        if self.action is not None:
            object.__setattr__(self, "action", _text(self.action, "action"))

    def to_dict(self) -> dict[str, object]:
        return {
            "frame_index": self.frame_index,
            "box": list(self.box),
            "track_id": self.track_id,
            "visible_cues": list(self.visible_cues),
            "feature_distance": self.feature_distance,
            "action": self.action,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> "LocalObservation":
        expected = {"frame_index", "box", "track_id", "visible_cues", "feature_distance", "action"}
        if set(payload) != expected:
            raise ValueError("observation schema is invalid")
        return cls(
            payload["frame_index"],
            _box(payload["box"]),
            payload["track_id"],
            _cues(payload["visible_cues"]),
            payload["feature_distance"],
            payload["action"],
        )


@dataclass(frozen=True)
class Appearance:
    source_key: str
    source_path: str
    source_in_frame: int
    source_out_frame: int
    participant: str
    visible_cues: tuple[str, ...]
    action: str | None = None
    scene_number: int | None = None
    track_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "source_key", _text(self.source_key, "source_key"))
        object.__setattr__(self, "source_path", _text(self.source_path, "source_path"))
        object.__setattr__(self, "source_in_frame", _integer(self.source_in_frame, "source_in_frame"))
        object.__setattr__(self, "source_out_frame", _integer(self.source_out_frame, "source_out_frame"))
        if self.source_out_frame <= self.source_in_frame:
            raise ValueError("appearance frame range must be half-open and non-empty")
        object.__setattr__(self, "participant", _text(self.participant, "participant"))
        object.__setattr__(self, "visible_cues", _cues(self.visible_cues))
        if self.action is not None:
            object.__setattr__(self, "action", _text(self.action, "action"))
        if self.scene_number is not None and (
            isinstance(self.scene_number, bool)
            or not isinstance(self.scene_number, int)
            or self.scene_number < 1
        ):
            raise ValueError("scene_number must be a positive integer or null")
        if self.track_id is not None:
            object.__setattr__(self, "track_id", _text(self.track_id, "track_id"))

    def to_dict(self) -> dict[str, object]:
        return {
            "source_key": self.source_key,
            "source_path": self.source_path,
            "source_in_frame": self.source_in_frame,
            "source_out_frame": self.source_out_frame,
            "participant": self.participant,
            "visible_cues": list(self.visible_cues),
            "action": self.action,
            "scene_number": self.scene_number,
        }


def validate_appearances(
    appearances: Iterable[Appearance],
    catalog: Sequence[Source],
    cut_list: CutList | None = None,
) -> tuple[Appearance, ...]:
    """Validate local provenance before using sightings or publishing scene links."""
    sources = {f"source-{i:04d}": s for i, s in enumerate(catalog, 1)}
    rows = tuple(appearances)
    tracks = {}
    for row in rows:
        if not isinstance(row, Appearance):
            raise ValueError("invalid appearance record")
        source = sources.get(row.source_key)
        if not source or row.source_path != source.resolved_path:
            raise ValueError("appearance does not match the indexed source")
        if not 0 <= row.source_in_frame < row.source_out_frame <= source.duration_frames:
            raise ValueError("appearance is outside source bounds")
        if row.participant == UNKNOWN_PARTICIPANT:
            if row.action is not None:
                raise ValueError("unknown participant cannot have an attributed action")
        elif not row.track_id or not row.visible_cues:
            raise ValueError("known appearance requires a track and local cues")
        if row.track_id:
            tracks.setdefault((row.source_key, row.track_id), []).append(
                (row.source_in_frame, row.source_out_frame)
            )
        first = None
        if cut_list is not None:
            first = next(
                (
                    i
                    for i, scene in enumerate(cut_list.scenes, 1)
                    if scene.source_path == row.source_path
                    and scene.source_in_frame < row.source_out_frame
                    and row.source_in_frame < scene.source_out_frame
                ),
                None,
            )
        if row.scene_number != first:
            raise ValueError("appearance must link to its first overlapping scene or null")
    for spans in tracks.values():
        spans.sort()
        if any(start < end for (_, end), (start, _) in zip(spans, spans[1:])):
            raise ValueError("one track cannot have overlapping appearance rows")
    return rows


def resolve_spec(specs: Iterable[OutfitSpec], label: str, day_key: str | None) -> OutfitSpec:
    """Use a day override only when a source has that explicit day key."""
    matching = [spec for spec in specs if spec.label == label]
    day_rows = [spec for spec in matching if day_key is not None and spec.day_key == day_key]
    trip_rows = [spec for spec in matching if spec.day_key is None]
    rows = day_rows or trip_rows
    if len(rows) != 1:
        raise ValueError("outfit label requires exactly one applicable local specification")
    return rows[0]


def validate_observations(
    request: Mapping[str, object], payload: Mapping[str, object]
) -> tuple[LocalObservation, ...]:
    """Validate a helper reply against the exact private request before matching."""
    request_keys = {"schema_version", "source_key", "day_key", "frames"}
    if "sample" in request:
        request_keys.add("sample")
    if (
        set(request) != request_keys
        or type(request.get("schema_version")) is not int
        or request.get("schema_version") != 1
    ):
        raise ValueError("vision request schema is invalid")
    source_key = _text(request.get("source_key"), "source_key")
    day_key = _text(request.get("day_key"), "day_key", optional=True)
    if "sample" in request:
        sample = request["sample"]
        if not isinstance(sample, Mapping) or set(sample) != {"image_path", "box"}:
            raise ValueError("vision request sample schema is invalid")
        _text(sample.get("image_path"), "sample image_path")
        _box(sample.get("box"), "sample box")
    frames = request["frames"]
    if not isinstance(frames, list) or not frames:
        raise ValueError("vision request needs at least one exact local frame")
    expected_frames: set[int] = set()
    for frame in frames:
        if (
            not isinstance(frame, Mapping)
            or set(frame) != {"image_path", "frame_index"}
            or not isinstance(frame["image_path"], str)
        ):
            raise ValueError("vision request frame schema is invalid")
        _text(frame["image_path"], "image_path")
        frame_index = _integer(frame["frame_index"], "frame_index")
        if frame_index in expected_frames:
            raise ValueError("vision request frame indexes must be unique")
        expected_frames.add(frame_index)
    expected = {"schema_version", "source_key", "day_key", "processed_frames", "observations"}
    if (
        set(payload) != expected
        or type(payload.get("schema_version")) is not int
        or payload.get("schema_version") != 1
        or not isinstance(payload.get("source_key"), str)
        or payload.get("source_key") != source_key
        or payload.get("day_key") != day_key
    ):
        raise ValueError("vision response does not echo the requested source/day binding")
    if (
        type(payload.get("processed_frames")) is not int
        or payload.get("processed_frames") != len(frames)
        or not isinstance(payload.get("observations"), list)
    ):
        raise ValueError("vision response processing count or observations are invalid")
    observations = tuple(
        LocalObservation.from_dict(item) for item in payload["observations"] if isinstance(item, Mapping)
    )
    if len(observations) != len(payload["observations"]) or any(
        row.frame_index not in expected_frames for row in observations
    ):
        raise ValueError("vision response contains an unrequested or malformed observation")
    return observations


def match_appearances(
    source_key: str,
    source_path: str,
    observations: Sequence[LocalObservation],
    spec: OutfitSpec,
    policy: OutfitPolicy | None = None,
) -> tuple[Appearance, ...]:
    """Produce auditable continuous intervals; ambiguity is always explicit unknown."""
    policy = policy or OutfitPolicy()
    grouped: dict[str, list[LocalObservation]] = {}
    for row in sorted(observations, key=lambda item: (item.frame_index, item.track_id)):
        grouped.setdefault(row.track_id, []).append(row)
    results: list[Appearance] = []
    for track, rows in grouped.items():
        del track
        run: list[LocalObservation] = []
        for row in rows:
            if run and row.frame_index != run[-1].frame_index + 1:
                results.extend(_appearance_runs(source_key, source_path, run, spec, policy, grouped))
                run = []
            run.append(row)
        results.extend(_appearance_runs(source_key, source_path, run, spec, policy, grouped))
    return tuple(
        sorted(results, key=lambda row: (row.source_in_frame, row.source_out_frame, row.participant))
    )


_COLOR_PREFIXES = {
    "black": ("black", "черн"),
    "blue": ("blue", "син", "голуб"),
    "brown": ("brown", "коричн"),
    "gray": ("gray", "grey", "сер"),
    "green": ("green", "зелен"),
    "orange": ("orange", "оранж"),
    "pink": ("pink", "розов"),
    "purple": ("purple", "фиолет"),
    "red": ("red", "красн"),
    "turquoise": ("turquoise", "бирюз"),
    "white": ("white", "бел"),
    "yellow": ("yellow", "желт"),
}
_TORSO_WORDS = ("jacket", "coat", "top", "shirt", "куртк", "пальто", "верх")
_LOWER_WORDS = ("pants", "trousers", "lower", "брюк", "штан", "низ")


def _words(value: str) -> tuple[str, ...]:
    return tuple(re.findall(r"[a-zа-я]+", value.lower().replace("ё", "е")))


def _color(word: str) -> str | None:
    return next(
        (
            name
            for name, prefixes in _COLOR_PREFIXES.items()
            if any(word.startswith(prefix) for prefix in prefixes)
        ),
        None,
    )


def _expected_colors(description: str | None) -> dict[str, set[str]]:
    expected = {"torso": set(), "lower": set(), "any": set()}
    if not description:
        return expected
    words = _words(description)
    for index, word in enumerate(words):
        color = _color(word)
        if color is None:
            continue
        nearby = tuple(
            (abs(candidate_index - index) * 2 + int(candidate_index < index), candidate)
            for candidate_index, candidate in enumerate(words)
            if abs(candidate_index - index) <= 2
        )
        torso_distance = min(
            (
                distance
                for distance, candidate in nearby
                if any(candidate.startswith(term) for term in _TORSO_WORDS)
            ),
            default=None,
        )
        lower_distance = min(
            (
                distance
                for distance, candidate in nearby
                if any(candidate.startswith(term) for term in _LOWER_WORDS)
            ),
            default=None,
        )
        if torso_distance is not None and (lower_distance is None or torso_distance <= lower_distance):
            expected["torso"].add(color)
        elif lower_distance is not None:
            expected["lower"].add(color)
        else:
            expected["any"].add(color)
    return expected


def _cue_colors(cues: Sequence[str]) -> dict[str, set[str]]:
    observed = {"torso": set(), "lower": set(), "any": set()}
    for cue in cues:
        words = _words(cue)
        if not words:
            continue
        target = words[0] if words[0] in {"torso", "lower"} else "any"
        for word in words[1:] if target != "any" else words:
            color = _color(word)
            if color:
                observed[target].add(color)
                observed["any"].add(color)
    return observed


def _matches_description(rows: Sequence[LocalObservation], spec: OutfitSpec) -> bool:
    if not spec.description:
        return True
    expected = _expected_colors(spec.description)
    observed = _cue_colors(tuple(cue for row in rows for cue in row.visible_cues))
    for part in ("torso", "lower", "any"):
        for color in expected[part]:
            candidates = observed[part] or observed["any"] if part != "any" else observed["any"]
            if color not in candidates:
                return False
    if any(expected.values()):
        return True
    description_words = set(_words(spec.description)) - set(_TORSO_WORDS) - set(_LOWER_WORDS)
    cue_words = set(_words(" ".join(cue for row in rows for cue in row.visible_cues)))
    return bool(description_words.intersection(cue_words))


def _has_sample_match(rows: Sequence[LocalObservation], spec: OutfitSpec, policy: OutfitPolicy) -> bool:
    if spec.sample_path is None:
        return True
    distances = [row.feature_distance for row in rows]
    return bool(distances) and all(
        distance is not None and math.isfinite(distance) and distance <= policy.feature_distance_limit
        for distance in distances
    )


def _box_gap(first: tuple[float, float, float, float], second: tuple[float, float, float, float]) -> float:
    first_x, first_y, first_width, first_height = first
    second_x, second_y, second_width, second_height = second
    horizontal = max(first_x - (second_x + second_width), second_x - (first_x + first_width), 0.0)
    vertical = max(first_y - (second_y + second_height), second_y - (first_y + first_height), 0.0)
    return max(horizontal, vertical)


def _run_is_ambiguous(
    rows: Sequence[LocalObservation],
    spec: OutfitSpec,
    policy: OutfitPolicy,
    all_tracks: Mapping[str, Sequence[LocalObservation]],
) -> bool:
    own_track = rows[0].track_id
    own_by_frame = {row.frame_index: row for row in rows}
    own_signature = _cue_colors(rows[0].visible_cues)
    for track, other_rows in all_tracks.items():
        if track == own_track:
            continue
        overlap = [row for row in other_rows if row.frame_index in own_by_frame]
        if (
            not overlap
            or not _matches_description(overlap, spec)
            or not _has_sample_match(overlap, spec, policy)
        ):
            continue
        other_signature = _cue_colors(overlap[0].visible_cues)
        closest = min(_box_gap(own_by_frame[row.frame_index].box, row.box) for row in overlap)
        if closest < policy.separation_margin or other_signature == own_signature:
            return True
    return False


def _appearance_runs(
    source_key: str,
    source_path: str,
    rows: Sequence[LocalObservation],
    spec: OutfitSpec,
    policy: OutfitPolicy,
    all_tracks: Mapping[str, Sequence[LocalObservation]],
) -> list[Appearance]:
    if not rows:
        return []
    known = (
        len(rows) >= policy.continuity_frames
        and _has_sample_match(rows, spec, policy)
        and all(_matches_description([row], spec) for row in rows)
        and not _run_is_ambiguous(rows, spec, policy, all_tracks)
    )
    participant = spec.label if known else UNKNOWN_PARTICIPANT
    action = next((row.action for row in rows if row.action is not None), None) if known else None
    return [
        Appearance(
            source_key,
            source_path,
            rows[0].frame_index,
            rows[-1].frame_index + 1,
            participant,
            rows[0].visible_cues,
            action,
            track_id=rows[0].track_id,
        )
    ]


class VisionOutfitRunner:
    """Compile and invoke the checked-in Apple helper using argument arrays only."""

    def __init__(self, run_dir: Path, *, swift_source: Path | None = None) -> None:
        self.run_dir = Path(run_dir).expanduser().resolve()
        self.swift_source = (swift_source or Path(__file__).with_name("outfit_vision.swift")).resolve()
        self.executable = self.run_dir / "outfit-vision"
        self._built = False

    def compile(self) -> Path:
        if not self.swift_source.is_file():
            raise ValueError("checked-in outfit Vision helper is missing")
        self.run_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "xcrun",
                "swiftc",
                str(self.swift_source),
                "-framework",
                "Vision",
                "-framework",
                "CoreGraphics",
                "-framework",
                "ImageIO",
                "-o",
                str(self.executable),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        self._built = True
        return self.executable

    def run(
        self,
        source_key: str,
        day_key: str | None,
        frames: Sequence[tuple[Path, int]],
        *,
        spec: OutfitSpec | None = None,
    ) -> tuple[LocalObservation, ...]:
        if not frames:
            raise ValueError("at least one local frame is required")
        request: dict[str, object] = {
            "schema_version": 1,
            "source_key": _text(source_key, "source_key"),
            "day_key": _text(day_key, "day_key", optional=True),
            "frames": [
                {
                    "image_path": str(Path(path).expanduser().resolve()),
                    "frame_index": _integer(index, "frame_index"),
                }
                for path, index in frames
            ],
        }
        for frame in request["frames"]:
            if not Path(frame["image_path"]).is_file():
                raise ValueError("vision frame path is unreadable")
        if spec is not None:
            if not isinstance(spec, OutfitSpec):
                raise ValueError("vision spec must be an OutfitSpec")
            if spec.sample_path is not None:
                if not spec.sample_path.is_file():
                    raise ValueError("vision sample path is unreadable")
                request["sample"] = {"image_path": str(spec.sample_path), "box": list(spec.sample_box or ())}
        # Compile once in the fresh private directory of this job.
        binary = self.executable if self._built else self.compile()
        request_path, output_path = (
            self.run_dir / "outfit-request.json",
            self.run_dir / "outfit-observations.json",
        )
        output_path.unlink(missing_ok=True)
        request_path.write_text(json.dumps(request, sort_keys=True), encoding="utf-8")
        try:
            subprocess.run(
                [str(binary), "--request", str(request_path), "--output", str(output_path)],
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError:
            output_path.unlink(missing_ok=True)
            raise
        try:
            result = json.loads(output_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            output_path.unlink(missing_ok=True)
            raise ValueError("vision helper did not produce valid local observations") from error
        if not isinstance(result, Mapping):
            raise ValueError("vision helper response must be an object")
        return validate_observations(request, result)
