"""The local, atomic composition pipeline used by the ``compose`` command."""

from __future__ import annotations

from dataclasses import dataclass, replace
from fractions import Fraction
from datetime import date, datetime
from collections import Counter
import hashlib
import json
from pathlib import Path
import os
import subprocess
import tempfile
import time
import uuid
from typing import Any, Callable, Iterable

from .model import FPS, SCHEMA_VERSION, CutList, Scene, Source, build_cut_list, validate_cut_list
from .openshot_cli import OpenShotCLI, UnconfirmedExport
from .preflight import DEFAULT_FFMPEG, DEFAULT_FFPROBE, DEFAULT_OPENSHOT, output_conflict
from .review import _outbound_brief, ReviewApproval, ReviewFailure, build_review_stage, run_review
from .select import CandidateInterval, SelectionResult, SelectionTrace, select_candidates, select_cut_list
from .verify import hash_file, verify_freshness, verify_movie, verify_project, verify_source_integrity
from .outfits import (
    UNKNOWN_PARTICIPANT,
    OutfitPolicy,
    Appearance,
    OutfitSpec,
    VisionOutfitRunner,
    match_appearances,
    validate_appearances,
    resolve_spec,
)
from .sampling import (
    AnnotatedEvent,
    LocalEventCue,
    SamplingMetrics,
    SamplingPolicy,
    compare_sampling,
    score_sampling,
    decide_sampling_policy,
    generate_sample_schedule,
)


VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".m4v", ".avi"}


@dataclass(frozen=True)
class ComposeRequest:
    source_dir: Path
    work_dir: Path
    duration_seconds: int
    description: str | None = None
    openshot_path: str = DEFAULT_OPENSHOT
    ffmpeg_path: str = DEFAULT_FFMPEG
    ffprobe_path: str = DEFAULT_FFPROBE
    progress: Callable[[str], None] | None = None
    analysis_brief: str | None = None
    review_mode: str = "none"
    review_codex_home: Path | None = None
    review_approval: Path | None = None
    review_runner: Callable[..., object] | None = None
    review_disclosure: Callable[[str], None] | None = None
    outfit_specs: tuple[OutfitSpec, ...] = ()
    local_event_cues: tuple[LocalEventCue, ...] = ()
    sampling_annotations: tuple[AnnotatedEvent, ...] = ()


class SourceChanged(ValueError):
    """A selected file changed while its integrity baseline was being read."""


class SelectionUnavailable(ValueError):
    """A valid local selection outcome that must stop before native assembly."""

    def __init__(self, result: SelectionResult) -> None:
        super().__init__(result.message)
        self.result = result


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    """Publish a complete JSON document or leave the previous document untouched."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def write_appearance_list(path: Path, appearances: Iterable[Appearance]) -> Path:
    """Keep the complete local roster, including sightings outside this edit."""
    write_json_atomic(
        path,
        {
            "schema_version": 1,
            "policy_defaults_status": "proposed_default",
            "policy": OutfitPolicy().to_dict(),
            "sample_period_frames": _OUTFIT_PERIOD,
            "observed_frames_per_probe": _BURST,
            "appearances": [row.to_dict() for row in appearances],
        },
    )
    return path


_OUTFIT_PERIOD = 2 * FPS
_BURST = OutfitPolicy().continuity_frames


def _day(source: Source) -> str | None:
    return date.fromordinal(source.capture_day).isoformat() if source.capture_day else None


def _sample_exclusions(
    specs: tuple[OutfitSpec, ...], catalog: tuple[Source, ...], *, external: bool
) -> set[tuple[Path, int]]:
    """Resolve only explicit, local sample provenance. Never guess from filenames."""
    exclusions = set()
    sources = {s.path.resolve(): s for s in catalog}
    days = {_day(s) for s in catalog}
    for spec in specs:
        if (
            spec.day_key
            and spec.day_key not in days
            and not any(spec.day_key == s.path.name for s in catalog)
        ):
            raise ValueError("Outfit day must match a known YYYY-MM-DD or an exact source filename.")
        if not spec.sample_path:
            continue
        metadata = spec.sample_path.with_name(spec.sample_path.name + ".json")
        if not metadata.exists() and not external:
            continue
        if metadata.is_symlink() or not metadata.is_file() or metadata.stat().st_size > 65536:
            raise ReviewFailure("A local sample needs a .json source/frame binding before external review.")
        try:
            data = json.loads(metadata.read_text(encoding="utf-8"))
            if (
                not isinstance(data, dict)
                or type(data.get("schema_version")) is not int
                or data["schema_version"] != 1
                or set(data) - {"schema_version", "source_path", "source_frame", "day_key", "adjacent_frames"}
            ):
                raise ValueError
            path = Path(data["source_path"])
            if not path.is_absolute() or path.is_symlink():
                raise ValueError
            source = sources[path.resolve()]
            frame, adjacent = data["source_frame"], data.get("adjacent_frames", [])
            if (
                type(frame) is not int
                or not 0 <= frame < source.duration_frames
                or not isinstance(adjacent, list)
            ):
                raise ValueError
            if data.get("day_key") is not None and data["day_key"] != _day(source):
                raise ValueError
            if any(type(i) is not int or not 0 <= i < source.duration_frames for i in adjacent):
                raise ValueError
            for i in [frame, *adjacent]:
                for j in range(max(0, i - 1), min(source.duration_frames, i + 2)):
                    exclusions.add((source.path.resolve(), j))
        except (TypeError, ValueError, OSError, KeyError) as exc:
            raise ReviewFailure("Invalid local sample source, day or frame binding.") from exc
    return exclusions


_OUTFIT_CHUNK = 120 * FPS


def _outfit_frame_batches(ffmpeg: str, source: Source, folder: Path, *, reuse=None):
    """Use bounded runs of one decode, each containing adjacent 30 fps bursts."""
    limit = _OUTFIT_CHUNK
    for start in range(0, source.duration_frames, limit):
        if reuse and reuse(start // limit):
            yield None
            continue
        length = min(limit, source.duration_frames - start)
        with tempfile.TemporaryDirectory(prefix="frames-", dir=folder) as temp:
            destination = Path(temp)
            subprocess.run(
                [
                    ffmpeg,
                    "-nostdin",
                    "-v",
                    "error",
                    "-ss",
                    f"{start / FPS:.9f}",
                    "-i",
                    str(source.path),
                    "-t",
                    f"{length / FPS:.9f}",
                    "-map",
                    "0:v:0",
                    "-an",
                    "-sn",
                    "-dn",
                    "-map_metadata",
                    "-1",
                    "-vf",
                    f"fps={FPS},select='lt(mod(n,{_OUTFIT_PERIOD}),{_BURST})',scale=480:480:force_original_aspect_ratio=decrease",
                    "-vsync",
                    "0",
                    "-start_number",
                    "0",
                    "-q:v",
                    "4",
                    str(destination / "f-%05d.jpg"),
                ],
                capture_output=True,
                check=True,
                timeout=300,
            )
            frames = []
            for n, path in enumerate(sorted(destination.glob("f-*.jpg"))):
                offset = n // _BURST * _OUTFIT_PERIOD + n % _BURST
                if offset < length:
                    frames.append((path, start + offset))
            if not frames:
                raise ValueError("No local outfit frames could be decoded.")
            yield tuple(frames)


def _merge_appearances(rows: list[Appearance]) -> tuple[Appearance, ...]:
    """Join consecutive agreeing bursts, never bridge a missed probe or change of cue."""
    from collections import defaultdict

    observations = defaultdict(list)
    for row in rows:
        observations[(row.source_key, row.source_in_frame, row.source_out_frame, row.track_id)].append(row)
    resolved = []
    for group in observations.values():
        labels = {r.participant for r in group if r.participant != UNKNOWN_PARTICIPANT}
        if len(labels) == 1:
            resolved.append(next(r for r in group if r.participant in labels))
        else:
            resolved.append(replace(group[0], participant=UNKNOWN_PARTICIPANT, action=None))
    # A label on more than one track in the same burst is not unique.
    counts = Counter((r.source_key, r.source_in_frame, r.participant) for r in resolved)
    merged = []
    latest = {}
    for row in sorted(resolved, key=lambda r: (r.source_key, r.source_in_frame, r.participant)):
        if counts[row.source_key, row.source_in_frame, row.participant] > 1:
            row = replace(row, participant=UNKNOWN_PARTICIPANT, action=None)
        key = (row.source_key, row.participant, row.visible_cues, row.action)
        prev = latest.get(key)
        if (
            prev is not None
            and row.participant != UNKNOWN_PARTICIPANT
            and (row.source_in_frame - merged[prev].source_out_frame == _OUTFIT_PERIOD - _BURST)
        ):
            merged[prev] = replace(merged[prev], source_out_frame=row.source_out_frame)
        else:
            latest[key] = len(merged)
            merged.append(row)
    return tuple(merged)


def _local_outfit_appearances(
    request: ComposeRequest,
    catalog: Iterable[Source],
    excluded: set[tuple[Path, int]] | None = None,
    *,
    checkpoint=None,
) -> tuple[Appearance, ...]:
    output = []
    excluded = excluded or set()
    labels = sorted({s.label for s in request.outfit_specs})
    with tempfile.TemporaryDirectory(prefix="vc-outfit-") as tmp:
        runner = VisionOutfitRunner(Path(tmp))
        for number, source in enumerate(catalog, 1):
            key = f"source-{number:04d}"
            day = _day(source)
            specs = []
            for label in labels:
                specific = (
                    source.path.name
                    if any(s.label == label and s.day_key == source.path.name for s in request.outfit_specs)
                    else day
                )
                if any(s.label == label and s.day_key in (None, specific) for s in request.outfit_specs):
                    specs.append(resolve_spec(request.outfit_specs, label, specific))
            if not specs:
                continue

            def reuse(chunk):
                saved = checkpoint.outfit_chunk(source, chunk, key)
                if saved is None:
                    return False
                output.extend(saved)
                return True

            options = {"reuse": reuse} if checkpoint is not None else {}
            for chunk, frames in enumerate(
                _outfit_frame_batches(request.ffmpeg_path, source, Path(tmp), **options)
            ):
                if frames is None:
                    continue
                first = len(output)
                frames = tuple(
                    (image, i) for image, i in frames if (source.path.resolve(), i) not in excluded
                )
                if not frames:
                    continue
                cache = {}
                for spec in specs:
                    crop = spec.sample_path, spec.sample_box
                    if crop not in cache:
                        cache[crop] = runner.run(key, day, frames, spec=spec)
                    observations = cache[crop]
                    for row in match_appearances(key, source.resolved_path, observations, spec):
                        output.append(replace(row, track_id=f"{chunk}-{row.track_id}"))
                if checkpoint is not None:
                    checkpoint.save_outfit_chunk(source, chunk, output[first:])
    return _merge_appearances(output)


def _outfit_candidates(
    catalog: Iterable[Source], appearances: Iterable[Appearance]
) -> tuple[CandidateInterval, ...]:
    """Split at observed boundaries so a participant filter cannot admit surrounding unknowns."""
    candidates = []
    for number, source in enumerate(catalog, 1):
        rows = [
            row
            for row in appearances
            if row.source_path == source.resolved_path
            and row.participant != UNKNOWN_PARTICIPANT
            and row.track_id
        ]
        bounds = sorted(
            {
                0,
                source.duration_frames,
                *(r.source_in_frame for r in rows),
                *(r.source_out_frame for r in rows),
            }
        )
        for start, end in zip(bounds, bounds[1:]):
            active = [r for r in rows if r.source_in_frame <= start and end <= r.source_out_frame]
            counts = Counter(r.track_id for r in active)
            known = [r for r in active if counts[r.track_id] == 1]
            people = frozenset(r.participant for r in known)
            actions = frozenset((r.participant.casefold(), r.action.casefold()) for r in known if r.action)
            candidates.append(
                CandidateInterval(
                    source,
                    start,
                    end,
                    f"local-{number}-{start}",
                    reliable_day=source.capture_day,
                    participants=people,
                    participant_actions=actions,
                    tags=frozenset({"people"}) if people else frozenset(),
                    action=next(iter(actions))[1] if len(actions) == 1 else "",
                )
            )
    return tuple(candidates)


def _link_appearance_scenes(appearances: Iterable[Appearance], cut_list: CutList) -> tuple[Appearance, ...]:
    return tuple(
        replace(
            row,
            scene_number=next(
                (
                    n
                    for n, scene in enumerate(cut_list.scenes, 1)
                    if scene.source_path == row.source_path
                    and scene.source_in_frame < row.source_out_frame
                    and scene.source_out_frame > row.source_in_frame
                ),
                None,
            ),
        )
        for row in appearances
    )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _probe_video(ffprobe_path: str, path: Path) -> Source:
    """Read media metadata without digesting the file before selection is known."""
    try:
        completed = subprocess.run(
            [ffprobe_path, "-v", "error", "-show_streams", "-of", "json", str(path)],
            check=True,
            capture_output=True,
            text=True,
            timeout=90,
        )
        streams = json.loads(completed.stdout).get("streams", [])
        video = next(
            (
                stream
                for stream in streams
                if stream.get("codec_type") == "video"
                and not stream.get("disposition", {}).get("attached_pic")
            ),
            None,
        )
        if video is None:
            raise ValueError("No readable video stream")
        frames = _available_frames(video)
    except (ValueError, subprocess.SubprocessError, OSError) as error:
        raise ValueError(f"Cannot read source video {path}: {error}") from error
    capture_day = None
    creation = video.get("tags", {}).get("creation_time")
    if isinstance(creation, str):
        try:
            stamp = datetime.fromisoformat(creation.replace("Z", "+00:00"))
            if stamp.tzinfo is not None and 1990 <= stamp.year <= datetime.now().year + 1:
                capture_day = stamp.date().toordinal()
        except ValueError:
            pass
    stat = path.stat()
    return Source(
        path=path.resolve(),
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
        duration_frames=frames,
        capture_day=capture_day,
        has_audio=any(stream.get("codec_type") == "audio" for stream in streams),
    )


def _available_frames(video: dict[str, Any]) -> int:
    """Count complete timeline frames using media time, independent of capture FPS."""
    for seconds in (
        lambda: int(video["duration_ts"]) * Fraction(str(video["time_base"])),
        lambda: Fraction(str(video["duration"])),
        lambda: int(video["nb_frames"]) / Fraction(str(video["avg_frame_rate"])),
    ):
        try:
            duration = seconds()
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            continue
        if duration > 0:
            return int(duration * FPS)
    raise ValueError("Cannot determine video duration from ffprobe metadata")


def _sources(ffprobe_path: str, source: Path) -> Iterable[Source]:
    seen = set()
    for path in sorted(source.iterdir()):
        if path.suffix.lower() not in VIDEO_EXTENSIONS or path.is_symlink() or not path.is_file():
            continue
        stat = path.stat()
        identity = (stat.st_dev, stat.st_ino)
        if identity not in seen:
            seen.add(identity)
            yield _probe_video(ffprobe_path, path)


def _select_sources(ffprobe_path: str, source: Path, target_frames: int) -> CutList:
    """Retain the inexpensive local first-film path when analysis is off."""
    candidates = []
    available = 0
    for candidate in _sources(ffprobe_path, source):
        candidates.append(candidate)
        available += candidate.duration_frames
        if available >= target_frames:
            break
    return build_cut_list(candidates, target_frames)


def _index_sources(ffprobe_path: str, source: Path) -> tuple[Source, ...]:
    """Probe every eligible unique source before a phase-2 review or selection."""
    catalog = tuple(_sources(ffprobe_path, source))
    sizes = Counter(row.size for row in catalog)
    digests = set()
    unique = []
    for row in catalog:
        if sizes[row.size] > 1:
            digest = row.sha256 or _sha256(row.path)
            if digest in digests:
                continue
            digests.add(digest)
            row = replace(row, sha256=digest)
        unique.append(row)
    return tuple(unique)


def _write_preview(ffmpeg: str, source: Path, frame: int, destination: Path) -> None:
    """Decode one video frame to a fresh JPEG without inherited container metadata."""
    subprocess.run(
        [
            ffmpeg,
            "-nostdin",
            "-v",
            "error",
            "-ss",
            f"{frame / FPS:.9f}",
            "-i",
            str(source),
            "-map",
            "0:v:0",
            "-an",
            "-sn",
            "-dn",
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-vf",
            "scale=480:480:force_original_aspect_ratio=decrease",
            "-frames:v",
            "1",
            "-c:v",
            "mjpeg",
            "-q:v",
            "4",
            "-f",
            "image2",
            "-update",
            "1",
            "-n",
            str(destination),
        ],
        capture_output=True,
        check=True,
        timeout=30,
    )


def _review_cut_list(
    request: ComposeRequest,
    source: Path,
    work: Path,
    target_frames: int,
    *,
    catalog: tuple[Source, ...] | None = None,
    appearances: tuple[Appearance, ...] = (),
    excluded_local_frames: set[tuple[Path, int]] | None = None,
    archive=None,
) -> SelectionResult:
    events: list[str] = []
    artifact = work / "review.json"

    def save(status: str, **details: object) -> None:
        write_json_atomic(
            artifact,
            {
                "schema_version": 1,
                "status": status,
                "events": events,
                "invocations": events.count("invocation"),
                **details,
            },
        )

    def event(name: str) -> None:
        events.append(name)
        save("reviewing")

    try:
        home, receipt = request.review_codex_home, request.review_approval
        if not home or not receipt or not home.is_absolute() or not receipt.is_absolute():
            raise ReviewFailure("Codex review requires absolute --review-codex-home and --review-approval.")
        approval = ReviewApproval.from_dict(json.loads(receipt.read_text(encoding="utf-8")))
        if approval.status != "approved" or approval.review_codex_home != home.resolve():
            raise ReviewFailure("No approval for the selected review home.")
        repository = Path(__file__).resolve().parents[2]
        roots = (source, work, repository)
        if catalog is None:
            catalog = _index_sources(request.ffprobe_path, source)
        if not catalog:
            raise ReviewFailure("No reviewable video sources.")
        excluded = excluded_local_frames or set()
        markers = tuple(map(str, roots)) + tuple(item.path.name for item in catalog)
        if request.description:
            markers += (request.description,)
        for spec in request.outfit_specs:
            if spec.description:
                markers += (spec.description,)
            if spec.sample_path:
                markers += (str(spec.sample_path), spec.sample_path.name)
        brief = _outbound_brief(request.analysis_brief or "", markers)
        audit = work / "review-audit"
        audit.mkdir(mode=0o700)
        local = _outfit_candidates(catalog, appearances) if request.outfit_specs else ()
        # A paired experiment is only available to the injected offline harness.
        # Never run a second provider arm on a user's archive.
        policies = [SamplingPolicy.dense()]
        if request.sampling_annotations:
            if request.review_runner is None or request.review_runner is subprocess.run:
                raise ReviewFailure("Paired comparison requires an offline process double.")
            policies.append(SamplingPolicy.sparse())
        schedules = [
            generate_sample_schedule(catalog, p, request.local_event_cues).excluding(excluded)
            for p in policies
        ]
        runs = []
        for schedule in schedules:
            batches = tuple(schedule.batches())
            if not batches:
                raise ReviewFailure("All review frames were excluded.")
            assets, evidence = [], []
            previous = events.count("invocation")
            completed = 0
            for samples in batches:
                if archive is not None:
                    slot = archive.batch_slot(request, brief, samples)
                    cached = archive.load_batch(slot, samples)
                    if cached is not None:
                        saved_assets, saved_items = cached
                        assets.extend(saved_assets)
                        evidence.extend(saved_items)
                        completed += 1
                        continue
                # Distinct directories prevent reading another batch or a stale reply.
                with tempfile.TemporaryDirectory(prefix="vc-review-") as tmp:
                    stage = Path(tmp).resolve()
                    if any(stage == root or root in stage.parents or stage in root.parents for root in roots):
                        raise ReviewFailure("Review stage overlaps protected files.")
                    batch = build_review_stage(
                        [(item.source, item.source_frame) for item in samples],
                        stage,
                        analysis_brief=brief,
                        excluded_local_frames=excluded,
                        first_asset=len(assets) + 1,
                        preview_writer=lambda path, frame, out: _write_preview(
                            request.ffmpeg_path, path, frame, out
                        ),
                    )
                    batch = replace(batch, forbidden_markers=markers)
                    with tempfile.NamedTemporaryFile(dir=Path.home(), prefix=".vc-probe-") as sentinel:
                        sentinels = {
                            "stage": batch.assets[0].image_path,
                            "source": catalog[0].path,
                            "work": work / "job.json",
                            "repository": Path(__file__).resolve(),
                            "ordinary_home": Path(sentinel.name),
                        }
                        reply = run_review(
                            batch,
                            receipt,
                            home,
                            runner=request.review_runner or subprocess.run,
                            event_callback=event,
                            audit_path=audit / f"batch-{events.count('invocation') + 1:06d}.json",
                            disclosure=request.review_disclosure,
                            sentinels=sentinels,
                            forbidden_roots=roots,
                        )
                    if archive is not None:
                        archive.save_batch(slot, samples, reply)
                    assets.extend(batch.assets)
                    evidence.extend(reply)
                    completed += 1
            if archive is not None and not runs:
                by_id = {a.asset_id: a for a in assets}
                intervals = []
                for item in evidence:
                    asset = by_id[item.asset_id]
                    intervals.append(
                        dict(
                            source_path=asset.source.resolved_path,
                            source_in_frame=asset.source_frame + round(item.in_ms * FPS / 1000),
                            source_out_frame=asset.source_frame + round(item.out_ms * FPS / 1000),
                            tags=list(item.tags),
                            action=item.action,
                        )
                    )
                write_json_atomic(work / "candidates.json", dict(schema_version=1, intervals=intervals))
            result = select_cut_list(
                assets,
                evidence,
                target_frames=target_frames,
                brief=request.analysis_brief,
                local_intervals=local,
            )
            calls = events.count("invocation") - previous
            synthetic = request.review_runner is not None and request.review_runner is not subprocess.run
            metrics = SamplingMetrics(
                "synthetic_double" if synthetic else "actual_provider",
                len(batches),
                completed,
                0 if synthetic else calls,
                calls if synthetic else 0,
            )
            runs.append((result, metrics, tuple(evidence)))
        result, metrics, evidence = runs[0]
        save(
            "validated",
            items=[item.to_dict() for item in evidence],
            selection_status=result.status,
            schedule_digest=schedules[0].digest,
            evidence_kind=metrics.evidence_kind,
            completed_batches=metrics.completed_batches,
        )
        if len(runs) == 2:
            scored = [
                score_sampling(
                    counts, request.sampling_annotations, outcome.trace.intervals, appearances, excluded
                )
                for outcome, counts, _ in runs
            ]
            report = compare_sampling(
                *schedules, request.sampling_annotations, dense_metrics=scored[0], sparse_metrics=scored[1]
            )
            report.update(decide_sampling_policy(*scored).to_dict())
            report.update(
                evidence_kind=metrics.evidence_kind,
                real_provider_calls=sum(m.real_provider_calls for m in scored),
                simulated_provider_calls=sum(m.simulated_provider_calls for m in scored),
            )
            write_json_atomic(work / "quality-report.json", report)
        return result
    except ReviewFailure as error:
        save("review_failed", reasons=list(error.reasons))
        raise
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        failure = ReviewFailure("Local review preparation failed.")
        save("review_failed", reasons=list(failure.reasons))
        raise failure from error


def _capture_baseline(source: Source) -> Source:
    """Hash a selected source once, ensuring its stat is stable across the stream read."""
    path = source.path
    before = path.stat()
    if before.st_size != source.size or before.st_mtime_ns != source.mtime_ns:
        raise SourceChanged(f"Source changed before integrity baseline: {path}")
    digest = _sha256(path)
    after = path.stat()
    if after.st_size != before.st_size or after.st_mtime_ns != before.st_mtime_ns:
        raise SourceChanged(f"Source changed while reading integrity baseline: {path}")
    if source.sha256 and source.sha256 != digest:
        raise SourceChanged(f"Source changed after indexing: {path}")
    return replace(source, size=after.st_size, mtime_ns=after.st_mtime_ns, sha256=digest)


def _validate_request(request: ComposeRequest) -> tuple[Path, Path]:
    source = request.source_dir.expanduser().resolve()
    work = request.work_dir.expanduser().resolve()
    if not source.is_dir():
        raise ValueError(f"Source directory is unavailable: {source}. Choose a readable directory.")
    if work == source or source in work.parents or work in source.parents:
        raise ValueError("Work directory must be separate from the source directory.")
    conflict = output_conflict(work)
    if conflict:
        raise ValueError(f"{conflict.message} {conflict.remediation}")
    if not 60 <= request.duration_seconds <= 300:
        raise ValueError("Duration must be from 60 through 300 seconds.")
    if request.review_mode not in {"none", "codex"}:
        raise ValueError("Review mode must be none or codex.")
    for label, executable in (
        ("OpenShot", request.openshot_path),
        ("ffprobe", request.ffprobe_path),
        ("ffmpeg", request.ffmpeg_path),
    ):
        if not Path(executable).is_file() or not os.access(executable, os.X_OK):
            raise ValueError(
                f"{label} is unavailable at {executable}. Install it or pass its executable path."
            )
    return source, work


def _adapter_scenes(scenes: Iterable[Scene]) -> list[dict[str, Any]]:
    """Adapt validated integer ranges without recomputing them through seconds."""
    return [
        {
            "source_path": scene.source_path,
            "source_start_frame": scene.source_in_frame,
            "source_end_frame": scene.source_out_frame,
            "timeline_start_frame": scene.timeline_in_frame,
            "timeline_end_frame": scene.timeline_out_frame,
            "has_audio": scene.has_audio,
        }
        for scene in scenes
    ]


def _timeline_time(frame: int) -> str:
    milliseconds = frame * 1000 // FPS
    seconds, millis = divmod(milliseconds, 1000)
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes:02d}:{seconds:02d}.{millis:03d}"


def _legacy_selection_trace(cut_list: CutList) -> SelectionTrace:
    sources = {source.resolved_path: source for source in cut_list.sources}
    intervals: list[CandidateInterval] = []
    for number, scene in enumerate(cut_list.scenes, 1):
        source = sources[scene.source_path]
        intervals.append(
            CandidateInterval(
                source,
                scene.source_in_frame,
                scene.source_out_frame,
                f"local-{number}",
                event_id=f"local-{number}",
            )
        )
    return SelectionTrace(tuple(intervals), tuple("legacy local source order" for _ in intervals))


def _assert_trace_matches(cut_list: CutList, trace: SelectionTrace) -> None:
    if len(cut_list.scenes) != len(trace.intervals):
        raise ValueError("selection trace scene count does not match CutList")
    for scene, interval in zip(cut_list.scenes, trace.intervals):
        if (scene.source_path, scene.source_in_frame, scene.source_out_frame) != (
            interval.source.resolved_path,
            interval.source_in_frame,
            interval.source_out_frame,
        ):
            raise ValueError("selection trace source interval does not match CutList")


def _write_selection_trace(work: Path, run_id: str, cut_list: CutList | None, trace: SelectionTrace,
                           details=None) -> Path:
    if cut_list is None:
        raise ValueError("selection trace requires a selected CutList")
    _assert_trace_matches(cut_list, trace)
    scenes: list[dict[str, object]] = []
    for number, (scene, interval) in enumerate(zip(cut_list.scenes, trace.intervals), 1):
        reason = trace.reasons[number - 1] if number - 1 < len(trace.reasons) else "local selection"
        scenes.append(
            {
                "scene_number": number,
                "timeline_in_frame": scene.timeline_in_frame,
                "timeline_out_frame": scene.timeline_out_frame,
                "timeline_in_time": _timeline_time(scene.timeline_in_frame),
                "timeline_out_time": _timeline_time(scene.timeline_out_frame),
                "source_path": scene.source_path,
                "source_in_frame": scene.source_in_frame,
                "source_out_frame": scene.source_out_frame,
                "reason": reason,
                "evidence_ids": [interval.asset_id],
                **(details[interval.asset_id] if details is not None else {}),
            }
        )
    path = work / "selection-trace.json"
    write_json_atomic(path, {"schema_version": 1, "run_id": run_id, "scenes": scenes})
    _assert_trace_matches(cut_list, trace)
    return path


def compose(request: ComposeRequest, *, archive=None) -> dict[str, Any]:
    """Compose and independently verify one native OpenShot project and MP4."""
    source, work = _validate_request(request)
    work.mkdir(parents=True, exist_ok=True)
    run_id = str(uuid.uuid4())
    target_frames = request.duration_seconds * FPS
    job_path = work / "job.json"
    report_path = work / "report.json"
    stage = "preparing"
    selection_trace: SelectionTrace | None = None
    appearances: tuple[Appearance, ...] = ()

    def record(status: str, **extra: Any) -> None:
        write_json_atomic(
            job_path,
            {
                "schema_version": SCHEMA_VERSION,
                "run_id": run_id,
                "status": status,
                "stage": extra.pop("stage", status),
                "target_frames": target_frames,
                "description": request.description,
                "updated_at_ns": time.time_ns(),
                **extra,
            },
        )
        if request.progress:
            request.progress(status)

    try:
        record("preparing")
        catalog = archive.catalog if archive is not None else None
        exclusions = set()
        if catalog is None and (request.outfit_specs or request.review_mode == "codex"):
            catalog = _index_sources(request.ffprobe_path, source)
        if request.outfit_specs:
            exclusions = _sample_exclusions(
                request.outfit_specs, catalog, external=request.review_mode == "codex"
            )
            appearances = validate_appearances(
                (
                    archive.outfits(request, exclusions)
                    if archive is not None
                    else _local_outfit_appearances(request, catalog, exclusions)
                ),
                catalog,
            )
            write_appearance_list(work / "appearance-list.json", appearances)
        if request.review_mode == "codex" or request.outfit_specs:
            if request.review_mode == "codex":
                selection = _review_cut_list(
                    request,
                    source,
                    work,
                    target_frames,
                    catalog=catalog,
                    appearances=appearances,
                    excluded_local_frames=exclusions,
                    archive=archive,
                )
            else:
                selection = select_candidates(
                    _outfit_candidates(catalog, appearances),
                    target_frames=target_frames,
                    brief=request.analysis_brief,
                )
            if selection.cut_list is None:
                raise SelectionUnavailable(selection)
            cut_list = selection.cut_list
            selection_trace = selection.trace
        elif getattr(archive, "vision", None):
            from .vision import vision_cut
            stage = "vision"
            record(stage)
            selection = vision_cut(request, archive, target_frames)
            if selection.cut_list is None:
                raise SelectionUnavailable(selection)
            cut_list, selection_trace = selection.cut_list, selection.trace
        elif archive is not None:
            stage = "selecting"
            record(stage)
            cut_list = archive.prepare_cut(request, target_frames)
            trace = _legacy_selection_trace(cut_list)
            reason = "local picture screening" if archive.quality else "local time sampling across indexed sources"
            if archive.moments:
                reason = "protected moments and " + reason
            selection_trace = replace(trace, reasons=tuple(
                "local JPEG" if Path(s.source_path).parent == work / "photos" else reason
                for s in cut_list.scenes
            ))
        else:
            cut_list = _select_sources(request.ffprobe_path, source, target_frames)
        validate_cut_list(cut_list)
        if request.outfit_specs:
            appearances = validate_appearances(
                _link_appearance_scenes(appearances, cut_list), catalog, cut_list
            )
            write_appearance_list(work / "appearance-list.json", appearances)
        cut_list = cut_list.with_sources(_capture_baseline(selected) for selected in cut_list.sources)
        validate_cut_list(cut_list)
        write_json_atomic(
            work / "cut-list.json", {**cut_list.to_dict(), "run_id": run_id, "created_at_ns": time.time_ns()}
        )
        trace_path = _write_selection_trace(
            work, run_id, cut_list, selection_trace or _legacy_selection_trace(cut_list),
            getattr(archive, "vision_details", None),
        )
        osp_path = work / "first-film.osp"
        mp4_path = work / "first-film.mp4"
        adapter = OpenShotCLI(request.openshot_path)
        stage = "creating_project"
        adapter.create_project(_adapter_scenes(cut_list.scenes), osp_path)
        stage = "project_saved"
        record(stage)
        stage = "exporting"
        record("exporting")
        fresh_readback = adapter.reopen_and_export(osp_path, mp4_path, target_frames)
        stage = "verifying"
        if request.progress:
            request.progress(stage)
        reopened_scenes = verify_project(adapter, osp_path, cut_list, readback=fresh_readback)
        movie = verify_movie(request.ffmpeg_path, request.ffprobe_path, mp4_path, cut_list)
        source_integrity = verify_source_integrity(cut_list)
        stage = "verified"
        report = {
            "schema_version": SCHEMA_VERSION,
            "run_id": run_id,
            "status": "verified",
            "target_frames": target_frames,
            "actual_frames": movie["actual_frames"],
            "osp_path": str(osp_path.resolve()),
            "mp4_path": str(mp4_path.resolve()),
            "osp_sha256": hash_file(osp_path),
            "mp4_sha256": hash_file(mp4_path),
            "verified_at_ns": time.time_ns(),
            "sources": [selected.to_dict() for selected in cut_list.sources],
            "source_integrity": source_integrity,
            "scenes": [scene.to_dict() for scene in cut_list.scenes],
            "fresh_readback": fresh_readback,
            "reopened_scenes": reopened_scenes,
            **movie,
        }
        verify_freshness(osp_path, mp4_path, report)
        _assert_trace_matches(cut_list, selection_trace or _legacy_selection_trace(cut_list))
        report["selection_trace_path"] = str(trace_path.resolve())
        if archive is not None and archive.quality and (work / "screening.json").exists():
            windows = json.loads((work / "screening.json").read_text())["windows"]
            report["adjusted_windows"] = sum(w["selected"] != w["original"] for w in windows)
            report["flagged_windows"] = sum(bool(w.get("flags")) for w in windows)
        if archive is not None and archive.photos:
            report["photo_clips"] = [s.to_dict() for s in cut_list.sources if s.path.parent == work / "photos"]
        if request.review_mode == "codex" and request.sampling_annotations:
            quality_path = work / "quality-report.json"
            report["quality_report_path"] = str(quality_path.resolve())
            report["quality_conclusion"] = json.loads(quality_path.read_text())["quality_conclusion"]
        if request.outfit_specs:
            report["appearance_list_path"] = str(work / "appearance-list.json")
            report["participant_unknown"] = sum(row.participant == UNKNOWN_PARTICIPANT for row in appearances)
        write_json_atomic(report_path, report)
        record("verified")
        return report
    except ReviewFailure as error:
        record("review_failed", reasons=list(error.reasons))
        raise
    except SelectionUnavailable as error:
        shortfall = error.result.shortfall
        record(
            error.result.status,
            message=error.result.message,
            available_frames=shortfall.available_frames if shortfall else None,
            missing_frames=shortfall.missing_frames if shortfall else None,
        )
        raise
    except UnconfirmedExport as error:
        record("failed", stage="export_unconfirmed", remediation=str(error), cleanup_required=True)
        raise
    except Exception as error:
        record(
            "failed",
            stage=stage,
            remediation="Inspect job.json and verify local sources and tools.",
            error=str(error),
        )
        raise
