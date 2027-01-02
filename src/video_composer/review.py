"""Fail-closed, stage-only boundary for an optional Codex thumbnail review.

Nothing in this module discovers an account, reads an ambient ``CODEX_HOME`` or
falls back to another provider. ``run_review`` accepts locally-created opaque
assets and returns only locally-validated evidence.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import math
import re
import os
from pathlib import Path
import selectors
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Iterable, Mapping, Sequence

from .checkpoints import write_json_atomic as _atomic_json
from .model import FPS, Source
from .recovery import ArchiveUnavailable, SourceGuard


DISCLOSURE = (
    "External review will send a filtered brief and newly generated thumbnails to Codex. "
    "The thumbnails omit the original recording's metadata. "
    "People and places in the images may still be recognizable."
)
REQUIRED_CODEX_OPTIONS = frozenset(
    {
        "--ignore-user-config",
        "--no-read-memories",
        "--no-subagents",
        "--web-search",
        "--ephemeral",
        "--sandbox",
        "--skip-git-repo-check",
        "--cd",
        "--image",
        "--output-schema",
        "--json",
        "--output-last-message",
    }
)
_PROFILE_TEMPLATE = """(version 1)
(deny default)
(import "system.sb")
(allow process*)
(allow network-outbound)
(allow file-read* (subpath \"/usr\") (subpath \"/bin\") (subpath \"/System\") (literal \"{binary}\") (subpath \"{stage}\") (subpath \"{codex_home}\"))
(allow file-write* (subpath \"{home}\") (subpath \"{tmp}\"))
"""
_PROFILE_DIGEST_BASIS = (
    _PROFILE_TEMPLATE.replace("{binary}", "<resolved-codex>")
    .replace("{stage}", "<stage>")
    .replace("{codex_home}", "<codex-home>")
    .replace("{home}", "<stage-home>")
    .replace("{tmp}", "<stage-tmp>")
)


class ReviewFailure(ValueError):
    """A review-boundary failure which must never trigger a retry."""

    def __init__(self, *reasons: str) -> None:
        self.reasons = tuple(reason for reason in reasons if reason)
        self.reason = "review_failed"
        if self.reasons in (("codex_usage_limit",), ("approval_required",)):
            self.reason = self.reasons[0]
        super().__init__("; ".join(self.reasons) or "review_failed")

    def to_dict(self) -> dict[str, object]:
        return {"status": "review_failed", "reason": self.reason, "reasons": list(self.reasons)}


def isolation_profile_digest() -> str:
    """Stable digest of the parameterised policy, independent of a stage path."""
    return hashlib.sha256(_PROFILE_DIGEST_BASIS.encode("utf-8")).hexdigest()


def _resolved_directory(path: Path, label: str) -> Path:
    expanded = path.expanduser()
    if expanded.is_symlink() or not expanded.is_dir():
        raise ReviewFailure(f"{label} must be a real directory")
    return expanded.resolve()


def _overlaps_protected(directory: Path, roots: Sequence[Path]) -> bool:
    for root in roots:
        resolved = root.resolve()
        if directory.is_relative_to(resolved) or resolved.is_relative_to(directory):
            return True
    return False


def _local_check(guard, operation):
    """Only read-only preflight checks may run under the archive retry policy."""
    return guard.read_source(operation) if guard else operation()


def _profile_path(path: Path, label: str) -> str:
    value = str(path)
    if not path.is_absolute() or any(character in value for character in ('"', "'", "(", ")", "\n", "\r")):
        raise ReviewFailure(f"{label} is unsafe for the sandbox profile")
    return value


def _sandbox_profile(stage_dir: Path, review_codex_home: Path, codex_path: Path) -> str:
    """Build a fixed profile from checked paths, never arbitrary input."""
    stage = _resolved_directory(stage_dir, "review stage")
    home = _resolved_directory(review_codex_home, "review CODEX_HOME")
    binary = codex_path.expanduser().resolve()
    if binary.is_symlink() or not binary.is_file() or not os.access(binary, os.X_OK):
        raise ReviewFailure("resolved Codex binary is unavailable")
    stage_home, stage_tmp = stage / "home", stage / "tmp"
    if not stage_home.is_dir() or not stage_tmp.is_dir():
        raise ReviewFailure("review stage HOME and TMPDIR are missing")
    return _PROFILE_TEMPLATE.format(
        binary=_profile_path(binary, "Codex binary"),
        stage=_profile_path(stage, "review stage"),
        codex_home=_profile_path(home, "review CODEX_HOME"),
        home=_profile_path(stage_home.resolve(), "stage HOME"),
        tmp=_profile_path(stage_tmp.resolve(), "stage TMPDIR"),
    )


@dataclass(frozen=True)
class ReviewApproval:
    """Explicit local approval; a rejected receipt has no invented identity."""

    schema_version: int
    status: str
    account_label: str | None = None
    workspace_label: str | None = None
    data_controls_checked_at: str | None = None
    review_codex_home: Path | None = None
    codex_version: str | None = None
    isolation_profile_sha256: str | None = None
    recognizable_thumbnails_acknowledged: bool | None = None

    def to_dict(self) -> dict[str, object]:
        if self.schema_version != 1 or self.status not in {"approved", "rejected"}:
            raise ReviewFailure("approval schema version or status is invalid")
        if self.status == "rejected":
            if any(
                value is not None
                for value in (
                    self.account_label,
                    self.workspace_label,
                    self.data_controls_checked_at,
                    self.review_codex_home,
                    self.codex_version,
                    self.isolation_profile_sha256,
                    self.recognizable_thumbnails_acknowledged,
                )
            ):
                raise ReviewFailure("rejected approval must not invent approval fields")
            return {"schema_version": 1, "status": "rejected"}
        payload: dict[str, object] = {
            "schema_version": 1,
            "status": "approved",
            "account_label": self.account_label,
            "workspace_label": self.workspace_label,
            "data_controls_checked_at": self.data_controls_checked_at,
            "review_codex_home": str(self.review_codex_home.expanduser().resolve())
            if self.review_codex_home
            else None,
            "codex_version": self.codex_version,
            "isolation_profile_sha256": self.isolation_profile_sha256,
            "recognizable_thumbnails_acknowledged": self.recognizable_thumbnails_acknowledged,
        }
        text_fields = (
            "account_label",
            "workspace_label",
            "data_controls_checked_at",
            "review_codex_home",
            "codex_version",
            "isolation_profile_sha256",
        )
        if (
            not all(isinstance(payload[name], str) and payload[name] for name in text_fields)
            or payload["recognizable_thumbnails_acknowledged"] is not True
        ):
            raise ReviewFailure("approved approval fields are invalid")
        try:
            checked_at = datetime.fromisoformat(
                str(payload["data_controls_checked_at"]).replace("Z", "+00:00")
            )
        except ValueError as error:
            raise ReviewFailure("approval timestamp is invalid") from error
        if checked_at.tzinfo is None or not all(str(payload[field]).strip() for field in text_fields):
            raise ReviewFailure("approval requires a timezone and nonblank fields")
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "ReviewApproval":
        rejected = {"schema_version", "status"}
        approved = rejected | {
            "account_label",
            "workspace_label",
            "data_controls_checked_at",
            "review_codex_home",
            "codex_version",
            "isolation_profile_sha256",
            "recognizable_thumbnails_acknowledged",
        }
        if (
            not isinstance(payload, Mapping)
            or type(payload.get("schema_version")) is not int
            or payload["schema_version"] != 1
        ):
            raise ReviewFailure("approval schema is invalid")
        if payload.get("status") == "rejected" and set(payload) == rejected:
            return cls(1, "rejected")
        if payload.get("status") != "approved" or set(payload) != approved:
            raise ReviewFailure("approval schema is not exact")
        if (
            not isinstance(payload["review_codex_home"], str)
            or not Path(payload["review_codex_home"]).is_absolute()
        ):
            raise ReviewFailure("approval requires an absolute dedicated review home")
        approval = cls(
            1,
            "approved",
            payload["account_label"],
            payload["workspace_label"],
            payload["data_controls_checked_at"],
            Path(payload["review_codex_home"]),
            payload["codex_version"],
            payload["isolation_profile_sha256"],
            payload["recognizable_thumbnails_acknowledged"],
        )
        approval.to_dict()
        return approval

    @staticmethod
    def profile_digest(profile: Path | None = None) -> str:
        return isolation_profile_digest()


def write_review_approval(path: Path, approval: ReviewApproval) -> None:
    """Atomically write the answer supplied by the user, not inferred state."""
    _atomic_json(path.expanduser().resolve(), approval.to_dict())


def validate_review_home(home: Path, *, forbidden_roots: Sequence[Path] = ()) -> Path:
    resolved = _resolved_directory(home, "review CODEX_HOME")
    if _overlaps_protected(resolved, forbidden_roots):
        raise ReviewFailure("review CODEX_HOME overlaps a protected local directory")
    if resolved in {Path.home().resolve(), (Path.home() / ".codex").resolve()}:
        raise ReviewFailure("ordinary home is not an isolated review CODEX_HOME")
    # Only the dedicated login and the CLI's disposable launcher files are expected.
    if any(
        item.is_symlink() or item.name not in {"auth.json", "tmp", ".DS_Store"} for item in resolved.iterdir()
    ):
        raise ReviewFailure("review CODEX_HOME contains inherited configuration")
    return resolved


def _review_environment(stage: Path, review_codex_home: Path, codex_path: Path) -> dict[str, str]:
    stage = _resolved_directory(stage, "review stage")
    home = _resolved_directory(review_codex_home, "review CODEX_HOME")
    executable = codex_path.expanduser().resolve()
    stage_home, stage_tmp = stage / "home", stage / "tmp"
    stage_home.mkdir(exist_ok=True)
    stage_tmp.mkdir(exist_ok=True)
    return {
        "PATH": os.pathsep.join(("/usr/bin", "/bin", "/usr/sbin", "/sbin", str(executable.parent))),
        "LANG": "C",
        "LC_ALL": "C",
        "HOME": str(stage_home.resolve()),
        "TMPDIR": str(stage_tmp.resolve()),
        "CODEX_HOME": str(home),
    }


def read_codex_version(
    codex_path: Path,
    stage_dir: Path,
    review_codex_home: Path,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> str:
    """Offline probe: it is intentionally only ``codex --version``."""
    try:
        result = runner(
            [str(codex_path), "--version"],
            env=_review_environment(stage_dir, review_codex_home, codex_path),
            cwd=stage_dir,
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        raise ReviewFailure("offline Codex version probe failed") from None
    version = result.stdout.strip()
    if result.returncode != 0 or not version:
        raise ReviewFailure("offline Codex version probe failed")
    return version


def validate_review_approval(
    payload: Mapping[str, Any], review_codex_home: Path, codex_version: str, profile: Path | str | None = None
) -> ReviewApproval:
    """Verify an approval without touching a live account or network."""
    approval = ReviewApproval.from_dict(payload)
    if approval.status != "approved" or approval.recognizable_thumbnails_acknowledged is not True:
        raise ReviewFailure("review approval is not approved")
    if (
        approval.review_codex_home is None
        or approval.review_codex_home.expanduser().resolve()
        != _resolved_directory(review_codex_home, "review CODEX_HOME")
    ):
        raise ReviewFailure("approval review_codex_home does not match")
    if approval.codex_version != codex_version:
        raise ReviewFailure("approval codex version is stale")
    digest = profile if isinstance(profile, str) else isolation_profile_digest()
    if approval.isolation_profile_sha256 != digest:
        raise ReviewFailure("approval isolation profile is stale")
    return approval


def verify_review_approval(
    approval_path: Path,
    review_codex_home: Path,
    codex_path: Path,
    stage_dir: Path,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> ReviewApproval:
    """CLI-friendly verifier: parses a receipt and performs only offline version."""
    try:
        payload = json.loads(approval_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ReviewFailure("review approval cannot be read") from error
    return validate_review_approval(
        payload,
        review_codex_home,
        read_codex_version(codex_path, stage_dir, review_codex_home, runner=runner),
    )


def validate_review_attachment(path: Path, stage_dir: Path) -> Path:
    stage = _resolved_directory(stage_dir, "review stage")
    if path.is_symlink() or not path.is_file():
        raise ReviewFailure("review attachment is not a regular file")
    candidate = path.resolve()
    if (
        candidate.parent != stage
        or candidate.stat().st_nlink != 1
        or candidate.suffix != ".jpg"
        or not candidate.stem.startswith("a")
        or not candidate.stem[1:].isascii()
        or not candidate.stem[1:].isdigit()
    ):
        raise ReviewFailure("review attachment escapes isolated stage")
    return candidate


def validate_review_jpeg(path: Path) -> None:
    """Reject malformed JPEGs and APP1 EXIF/XMP metadata."""
    data = path.read_bytes()
    if b"\xff\xe1" in data:
        raise ReviewFailure("review JPEG contains EXIF or XMP metadata")
    if not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
        raise ReviewFailure("review preview is not a complete JPEG")
    offset = 2
    while offset + 4 <= len(data) and data[offset] == 0xFF:
        marker = data[offset + 1]
        if marker == 0xDA:
            return
        length = int.from_bytes(data[offset + 2 : offset + 4], "big")
        if length < 2 or offset + 2 + length > len(data):
            raise ReviewFailure("review JPEG segment is malformed")
        if marker == 0xE1:
            raise ReviewFailure("review JPEG contains EXIF or XMP metadata")
        offset += 2 + length
    raise ReviewFailure("review JPEG has no scan data")


@dataclass(frozen=True)
class ReviewAsset:
    asset_id: str
    image_path: Path
    relative_time_ms: int
    source: Source
    source_frame: int

    def __post_init__(self) -> None:
        if not self.asset_id.startswith("a") or not self.asset_id[1:].isdigit():
            raise ReviewFailure("invalid asset_id")
        if (
            isinstance(self.relative_time_ms, bool)
            or not isinstance(self.relative_time_ms, int)
            or self.relative_time_ms < 0
        ):
            raise ReviewFailure("invalid relative_time_ms")
        if (
            isinstance(self.source_frame, bool)
            or not isinstance(self.source_frame, int)
            or self.source_frame < 0
        ):
            raise ReviewFailure("invalid source frame")

    def to_dict(self) -> dict[str, object]:
        return {
            "asset_id": self.asset_id,
            "image": self.image_path.name,
            "relative_time_ms": self.relative_time_ms,
        }


DEFAULT_REVIEW_BRIEF = (
    "Find complete visible events, reactions and scenic context. "
    "Use only visible events and return an empty list when none match."
)


def _outbound_brief(brief: str, markers: tuple[str, ...]) -> str:
    """Only fixed editing vocabulary can leave the Mac. Local labels stay local."""
    if any(m and m.casefold() in brief.casefold() for m in markers):
        raise ReviewFailure("review envelope contains a forbidden local marker")
    if brief == DEFAULT_REVIEW_BRIEF:
        return brief
    safe = set(
        "family skiing scenic mountain mountains turn jump road slope trees snow panorama "
        "reactions more remove exclude only and together no repeats "
        "больше убрать исключить только вместе и без семья семьи горы гор дорога дорогу "
        "лыжи катание катания поворот прыжок лес вид виды повторы".split()
    )
    words = [word for word in re.findall(r"\w+", brief.casefold()) if word in safe]
    return " ".join(words) or DEFAULT_REVIEW_BRIEF


@dataclass(frozen=True)
class ReviewRequest:
    analysis_brief: str
    assets: tuple[ReviewAsset, ...]
    stage_dir: Path
    forbidden_markers: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        if not isinstance(self.analysis_brief, str) or not self.analysis_brief:
            raise ReviewFailure("analysis brief must be non-empty text")
        return {
            "schema_version": 1,
            "analysis_brief": _outbound_brief(
                self.analysis_brief,
                self.forbidden_markers
                + tuple(
                    name for asset in self.assets for name in (str(asset.source.path), asset.source.path.name)
                ),
            ),
            "assets": [asset.to_dict() for asset in self.assets],
        }


@dataclass(frozen=True)
class ReviewEvidence:
    asset_id: str
    in_ms: float
    out_ms: float

    tags: tuple[str, ...] = ()
    action: str = ""
    event_id: str = ""
    complete: bool = False
    stability: float = 0
    reaction: bool = False
    visible_continuation_of: str | None = None

    def frame_range(self, asset: ReviewAsset) -> tuple[int, int]:
        """Map both relative endpoints onto the same half-open grid used by selection."""
        if self.out_ms > (asset.source.duration_frames - asset.source_frame) * 1000 / FPS:
            raise ReviewFailure("evidence interval is outside source bounds")
        start = asset.source_frame + round(self.in_ms * FPS / 1000)
        end = asset.source_frame + round(self.out_ms * FPS / 1000)
        if not 0 <= start < end <= asset.source.duration_frames:
            raise ReviewFailure("mapped evidence interval is outside source bounds")
        return start, end

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "ReviewEvidence":
        basic = {"asset_id", "in_ms", "out_ms"}
        if set(payload) not in (basic, set(_item_properties())):
            raise ReviewFailure("evidence schema is not exact")
        asset_id = payload["asset_id"]
        if not isinstance(asset_id, str) or not re.fullmatch(r"a[0-9]+", asset_id):
            raise ReviewFailure("invalid evidence asset ID")
        for field in ("in_ms", "out_ms", "stability"):
            value = payload.get(field, 0)
            if type(value) not in (int, float) or not 0 <= value <= 10**12:
                raise ReviewFailure(f"evidence {field} must be finite and nonnegative")
        if payload["out_ms"] <= payload["in_ms"]:
            raise ReviewFailure("evidence interval must be positive")
        if set(payload) == basic:
            return cls(asset_id, payload["in_ms"], payload["out_ms"])
        tags, action = payload["tags"], payload["action"]
        if not isinstance(tags, list) or len(tags) > 24:
            raise ReviewFailure("invalid evidence tags")
        if not isinstance(action, str) or any(
            not isinstance(word, str) or not re.fullmatch(r"[\w -]{1,48}", word)
            for word in tags + ([action] if action else [])
        ):
            raise ReviewFailure("invalid tag or action")
        if (
            type(payload["complete"]) is not bool
            or type(payload["reaction"]) is not bool
            or payload["stability"] > 1
        ):
            raise ReviewFailure("invalid evidence confidence or flag")
        event, parent = payload["event_id"], payload["visible_continuation_of"]
        for label in (event,) if parent is None else (event, parent):
            if not isinstance(label, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", label):
                raise ReviewFailure("invalid event label")
        return cls(
            asset_id,
            payload["in_ms"],
            payload["out_ms"],
            tuple(tags),
            action,
            event,
            payload["complete"],
            payload["stability"],
            payload["reaction"],
            parent,
        )

    def to_dict(self) -> dict[str, object]:
        payload = {"asset_id": self.asset_id, "in_ms": self.in_ms, "out_ms": self.out_ms}
        if self.event_id:
            payload.update(
                tags=list(self.tags),
                action=self.action,
                event_id=self.event_id,
                complete=self.complete,
                stability=self.stability,
                reaction=self.reaction,
                visible_continuation_of=self.visible_continuation_of,
            )
        return payload


def validate_review_manifest(request: ReviewRequest) -> dict[str, object]:
    stage = _resolved_directory(request.stage_dir, "review stage")
    if not request.assets:
        raise ReviewFailure("review request has no assets")
    manifest = request.to_dict()
    texts = [json.dumps(manifest, ensure_ascii=False), *(str(asset.image_path) for asset in request.assets)]
    markers = list(request.forbidden_markers)
    for asset in request.assets:
        if asset.image_path.name != f"{asset.asset_id}.jpg":
            raise ReviewFailure("attachment name does not match its opaque ID")
        validate_review_attachment(asset.image_path, stage)
        validate_review_jpeg(asset.image_path)
        markers.extend((str(asset.source.path), asset.source.path.name))
    if any(marker and any(marker in text for text in texts) for marker in markers):
        raise ReviewFailure("review envelope contains a forbidden local marker")
    return manifest


def build_review_stage(
    candidates: Iterable[tuple[Source, int]],
    stage_dir: Path,
    *,
    analysis_brief: str,
    excluded_local_frames: set[tuple[Path, int]],
    preview_writer: Callable[[Path, int, Path], None],
    first_asset: int = 1,
) -> ReviewRequest:
    """Create opaque JPEGs only after all resolved local exclusions are removed."""
    stage = stage_dir.expanduser().resolve()
    excluded = {(path.expanduser().resolve(), frame) for path, frame in excluded_local_frames}
    stage.mkdir(parents=True, exist_ok=True)
    assets: list[ReviewAsset] = []
    for source, frame in candidates:
        if (source.path.expanduser().resolve(), frame) in excluded:
            continue
        if isinstance(frame, bool) or not isinstance(frame, int) or not 0 <= frame < source.duration_frames:
            raise ReviewFailure("candidate source frame is invalid")
        asset_id = f"a{len(assets) + first_asset:04d}"
        image = stage / f"{asset_id}.jpg"
        preview_writer(source.path, frame, image)
        assets.append(ReviewAsset(asset_id, image, frame * 1000 // FPS, source, frame))
    return ReviewRequest(analysis_brief, tuple(assets), stage)


def validate_evidence(
    payload: Mapping[str, Any], assets: Iterable[ReviewAsset]
) -> tuple[ReviewEvidence, ...]:
    if (
        not isinstance(payload, Mapping)
        or set(payload) != {"items"}
        or not isinstance(payload["items"], list)
    ):
        raise ReviewFailure("evidence items must be an exact list")
    known = {asset.asset_id: asset for asset in assets}
    result: list[ReviewEvidence] = []
    for raw in payload["items"]:
        if not isinstance(raw, Mapping):
            raise ReviewFailure("evidence item must be an object")
        item = ReviewEvidence.from_dict(raw)
        asset = known.get(item.asset_id)
        if asset is None:
            raise ReviewFailure("unknown evidence asset_id")
        item.frame_range(asset)
        result.append(item)
    return tuple(result)


@dataclass(frozen=True)
class ReviewProcess:
    argv: tuple[str, ...]
    environment: dict[str, str]
    profile_path: Path
    prompt: str
    output_path: Path


def _item_properties() -> dict[str, object]:
    return {
        "asset_id": {"type": "string", "description": "Opaque ID of an attached image."},
        "in_ms": {
            "type": "number",
            "description": "Start in milliseconds relative to that image, at or after zero.",
        },
        "out_ms": {"type": "number", "description": "Exclusive end in milliseconds relative to that image."},
        "tags": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Short labels for visible subjects, activities and scenery. No names or inferred relationships.",
        },
        "action": {"type": "string", "description": "Short visible action, or empty if uncertain."},
        "event_id": {"type": "string", "description": "Opaque event label, shared for duplicate views."},
        "complete": {
            "type": "boolean",
            "description": "Only true if the event and its outcome are both visible.",
        },
        "stability": {"type": "number", "description": "Readability from 0 to 1."},
        "reaction": {"type": "boolean"},
        "visible_continuation_of": {
            "type": ["string", "null"],
            "description": "Parent event ID only when a continuation is visible.",
        },
    }


def _evidence_schema() -> dict[str, object]:
    fields = _item_properties()
    item = {"type": "object", "additionalProperties": False, "required": list(fields), "properties": fields}
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["items"],
        "properties": {"items": {"type": "array", "items": item}},
    }


def build_review_process(
    stage_dir: Path,
    review_codex_home: Path,
    assets: Sequence[ReviewAsset],
    analysis_brief: str,
    *,
    codex_path: Path,
    forbidden_roots: Sequence[Path] = (),
    forbidden_markers: Sequence[str] = (),
    guard: SourceGuard | None = None,
) -> ReviewProcess:
    stage = _resolved_directory(stage_dir, "review stage")
    (stage / "home").mkdir(exist_ok=True)
    (stage / "tmp").mkdir(exist_ok=True)
    if (stage / "home").is_symlink() or (stage / "tmp").is_symlink():
        raise ReviewFailure("stage HOME or TMPDIR is a symlink")

    def check_paths():
        if _overlaps_protected(stage, forbidden_roots):
            raise ReviewFailure("review stage overlaps a protected local directory")
        return validate_review_home(review_codex_home, forbidden_roots=tuple(forbidden_roots) + (stage,))

    home = _local_check(guard, check_paths)
    if any((stage / name).exists() for name in (".git", ".codex", ".claude", "AGENTS.md")):
        raise ReviewFailure("review stage contains project configuration")
    manifest = validate_review_manifest(
        ReviewRequest(analysis_brief, tuple(assets), stage, tuple(forbidden_markers))
    )
    executable = codex_path.expanduser().resolve()
    profile, schema, output = (
        stage / "review.sb",
        stage / "evidence-schema.json",
        stage / "tmp" / "review-reply.json",
    )
    profile.write_text(_sandbox_profile(stage, home, executable), encoding="utf-8")
    _atomic_json(schema, _evidence_schema())
    prompt = json.dumps(
        {"analysis_brief": manifest["analysis_brief"], "assets": manifest["assets"]},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    paths = [validate_review_attachment(asset.image_path, stage) for asset in assets]
    argv: list[str] = [
        str(executable),
        "exec",
        "--ignore-user-config",
        "--no-read-memories",
        "--no-subagents",
        "--web-search",
        "disabled",
        "--ephemeral",
        "--sandbox",
        "read-only",
        "--skip-git-repo-check",
        "--cd",
        str(stage),
    ]
    for image in paths:
        argv.extend(("--image", str(image)))
    argv.extend(("--output-schema", str(schema), "--json", "--output-last-message", str(output)))
    if any(
        marker and (marker in prompt or any(marker in part for part in argv)) for marker in forbidden_markers
    ):
        raise ReviewFailure("review argv or prompt contains a forbidden local marker")
    return ReviewProcess(tuple(argv), _review_environment(stage, home, executable), profile, prompt, output)


def _offline_capability_check(
    process: ReviewProcess, runner: Callable[..., subprocess.CompletedProcess[str]]
) -> str:
    version = read_codex_version(
        Path(process.argv[0]),
        process.profile_path.parent,
        Path(process.environment["CODEX_HOME"]),
        runner=runner,
    )
    try:
        help_result = runner(
            [process.argv[0], "exec", "--help"],
            env=process.environment,
            cwd=process.profile_path.parent,
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        raise ReviewFailure("offline Codex help probe failed") from None
    if help_result.returncode != 0 or not REQUIRED_CODEX_OPTIONS.issubset(set(help_result.stdout.split())):
        raise ReviewFailure("installed Codex does not provide the required isolated review surface")
    return version


def probe_os_isolation(
    process: ReviewProcess,
    sentinels: Mapping[str, Path],
    guard: SourceGuard | None = None,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> None:
    """Use the actual profile to prove one stage read and four host denials."""
    required = {"stage", "source", "work", "repository", "ordinary_home"}
    if set(sentinels) != required:
        raise ReviewFailure("isolation sentinels are incomplete")

    def check_files():
        if any(not path.is_file() or not os.access(path, os.R_OK) for path in sentinels.values()):
            raise ReviewFailure("isolation requires existing readable sentinel files")

    _local_check(guard, check_files)
    prefix = ["/usr/bin/sandbox-exec", "-f", str(process.profile_path), "/usr/bin/head", "-c", "1"]
    allowed = runner(
        [*prefix, str(sentinels["stage"])],
        env=process.environment,
        check=False,
        capture_output=True,
        timeout=15,
    )
    if allowed.returncode != 0:
        raise ReviewFailure("sandbox profile cannot read the stage sentinel")
    for name in ("source", "work", "repository", "ordinary_home"):
        denied = runner(
            [*prefix, str(sentinels[name])],
            env=process.environment,
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if denied.returncode != 1 or not any(
            reason in denied.stderr for reason in ("Operation not permitted", "Permission denied")
        ):
            raise ReviewFailure(f"sandbox profile can read the forbidden {name} sentinel")


def _record_event(stage: Path, event: str, text: str | None = None) -> None:
    path = stage / "review-events.json"
    try:
        events = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    except (OSError, json.JSONDecodeError) as error:
        raise ReviewFailure("local review event record is malformed") from error
    if not isinstance(events, list):
        raise ReviewFailure("local review event record is malformed")
    entry: dict[str, str] = {"event": event}
    if text is not None:
        entry["text"] = text
    events.append(entry)
    _atomic_json(path, events)


def _record_failure(stage: Path, error: ReviewFailure) -> None:
    try:
        _atomic_json(stage / "review-failed.json", error.to_dict())
    except OSError:
        pass


_EVENT_LIMIT = 256 * 1024


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON key")
    return fields


def _finite_number(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("invalid JSON number")
    return value


def _strict_json(text):
    return json.loads(text, object_pairs_hook=_unique_fields, parse_constant=_finite_number,
                      parse_float=_finite_number)


def read_review_json(path, *, limit=8388608):
    if path.is_symlink() or not path.is_file():
        raise ValueError("expected a regular review file")
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("oversized review file")
    return _strict_json(raw.decode("utf-8")), hashlib.sha256(raw).hexdigest()


def review_context(approval_path, home, runner, *, forbidden_roots=(), version=None, guard=None):
    """Validate a single receipt snapshot and return only its local binding."""
    def read_binding():
        directory = validate_review_home(home, forbidden_roots=forbidden_roots)
        payload, fingerprint = read_review_json(approval_path, limit=65536)
        if not isinstance(payload, dict):
            raise ReviewFailure("approval_required")
        # Before staging we know only the approved version. Each invocation
        # must additionally match the actual offline --version probe.
        approval = validate_review_approval(payload, directory, version or payload.get("codex_version"))
        binding = [fingerprint, str(directory), approval.codex_version,
                   isolation_profile_digest(), runner is not None and runner is not subprocess.run]
        return hashlib.sha256(json.dumps(binding).encode()).hexdigest()

    try:
        return _local_check(guard, read_binding)
    except (OSError, ValueError, TypeError, RecursionError):
        raise ReviewFailure("approval_required") from None


def _usage_limit(version, completed):
    """Recognize one terminal CLI event. Never inspect stderr or model text."""
    if version != "codex-cli 0.180.0" or completed.returncode <= 0:
        return False
    raw = completed.stdout
    if not isinstance(raw, (str, bytes)) or len(raw) > _EVENT_LIMIT:
        return False
    failure = None
    try:
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        if len(raw) > _EVENT_LIMIT:
            return False
        for line in raw.decode("utf-8").removesuffix("\n").split("\n"):
            event = _strict_json(line)
            if failure is not None or not isinstance(event, dict) or not isinstance(event.get("type"), str):
                return False
            if event["type"] == "turn.completed":
                return False
            if event["type"] == "turn.failed":
                error = event.get("error")
                if (set(event) != {"type", "error"} or not isinstance(error, dict)
                        or set(error) != {"message"} or not isinstance(error["message"], str)):
                    return False
                failure = error["message"]
    except (ValueError, RecursionError):
        return False
    if not failure:
        return False
    prefix = "You’ve hit your usage limit"
    if failure == prefix + "." or failure.startswith(prefix + ". "):
        return True
    return bool(re.fullmatch(
        prefix + r" for [\w][\w .+-]{0,100}\. Switch to another model now, or try again "
        r"(?:later|at [\w ,:]+)\.", failure
    ))


def _bounded_provider(argv, *, input, cwd, env, timeout, **_):
    """Drain JSONL in memory up to one overflow byte. Discard stderr entirely."""
    deadline = time.monotonic() + timeout
    output = bytearray()
    # A private anonymous input file avoids blocking on a full stdin pipe.
    with tempfile.TemporaryFile() as prompt, selectors.DefaultSelector() as selector:
        prompt.write(input.encode("utf-8"))
        prompt.seek(0)
        with subprocess.Popen(argv, stdin=prompt, cwd=cwd, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as child:
            try:
                selector.register(child.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise TimeoutError
                    chunk = os.read(child.stdout.fileno(), 65536)
                    if not chunk:
                        break
                    output.extend(chunk[:_EVENT_LIMIT + 1 - len(output)])
                child.wait(timeout=deadline - time.monotonic())
            except BaseException:
                child.kill()
                raise
    return subprocess.CompletedProcess(argv, child.returncode, bytes(output))


def run_review(
    request: ReviewRequest,
    approval_path: Path,
    review_codex_home: Path,
    *,
    codex_path: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    disclosure: Callable[[str], None] | None = None,
    event_callback: Callable[[str], None] | None = None,
    audit_path: Path | None = None,
    sentinels: Mapping[str, Path] | None = None,
    forbidden_roots: Sequence[Path] = (),
    expected_context: str | None = None,
    guard: SourceGuard | None = None,
) -> tuple[ReviewEvidence, ...]:
    """Invoke exactly once after approval, offline capabilities and OS proof pass.

    ``event_callback`` lets pipeline persist disclosure/invocation counters outside
    the stage. Production callers must provide the five actual sentinel paths.
    """
    stage = request.stage_dir.expanduser().resolve()
    try:
        context = review_context(approval_path, review_codex_home, runner,
                                 forbidden_roots=forbidden_roots, guard=guard)
        if expected_context is not None and context != expected_context:
            raise ReviewFailure("approval_required")
        executable = (codex_path or Path(shutil.which("codex") or "")).expanduser().resolve()
        if not executable.is_file() or not Path("/usr/bin/sandbox-exec").is_file():
            raise ReviewFailure("isolated Codex review is unavailable")
        process = build_review_process(
            stage,
            review_codex_home,
            request.assets,
            request.analysis_brief,
            codex_path=executable,
            forbidden_roots=forbidden_roots,
            forbidden_markers=request.forbidden_markers,
            guard=guard,
        )
        version = _offline_capability_check(process, runner)
        if sentinels is None:
            raise ReviewFailure("real sandbox isolation proof is required")
        probe_os_isolation(process, sentinels, guard)

        def check_authorization():
            if (process.profile_path.is_symlink()
                    or process.profile_path.read_text() != _sandbox_profile(stage, review_codex_home, executable)
                    or context != review_context(approval_path, review_codex_home, runner,
                                                 forbidden_roots=forbidden_roots, version=version, guard=guard)):
                raise ReviewFailure("approval_required")

        check_authorization()
        if audit_path is not None:
            # Keep the exact envelope and flag names locally. Never retain JPEGs,
            # executable paths, environment values or account identifiers here.
            _atomic_json(
                audit_path,
                {
                    "schema_version": 1,
                    "approval": "approved",
                    "context_digest": context,
                    "profile_digest": isolation_profile_digest(),
                    "flags": [arg for arg in process.argv if arg.startswith("--")],
                    "manifest": json.loads(process.prompt),
                },
            )
        emit = disclosure or (lambda text: print(text, file=sys.stderr, flush=True))
        emit(DISCLOSURE)
        _record_event(stage, "disclosure", DISCLOSURE)
        if event_callback:
            event_callback("disclosure")
        check_authorization()
        _record_event(stage, "invocation")
        if event_callback:
            event_callback("invocation")
        try:
            invoke = _bounded_provider if runner is subprocess.run else runner
            completed = invoke(
                ["/usr/bin/sandbox-exec", "-f", str(process.profile_path), *process.argv],
                input=process.prompt,
                cwd=stage,
                env=process.environment,
                check=False,
                capture_output=True,
                text=True,
                timeout=120,
            )
        except Exception:
            raise ReviewFailure("review provider failed once without retry") from None
        if completed.returncode != 0:
            if _usage_limit(version, completed):
                raise ReviewFailure("codex_usage_limit")
            raise ReviewFailure("review provider failed once without retry")
        try:
            payload, _ = read_review_json(process.output_path)
        except (OSError, ValueError, RecursionError):
            raise ReviewFailure("review provider returned malformed evidence") from None
        evidence = validate_evidence(payload, request.assets)
        _atomic_json(
            stage / "review-evidence.json",
            {"status": "validated", "items": [item.to_dict() for item in evidence]},
        )
        return evidence
    except ArchiveUnavailable:
        raise
    except ReviewFailure as error:
        _record_failure(stage, error)
        raise
    except Exception:
        failure = ReviewFailure("review_failed")
        _record_failure(stage, failure)
        raise failure from None
