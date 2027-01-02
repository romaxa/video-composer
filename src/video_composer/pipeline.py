"""The local, atomic composition pipeline used by the ``compose`` command."""

from __future__ import annotations

from dataclasses import dataclass, replace
from fractions import Fraction
from datetime import date, datetime
from collections import Counter
from contextlib import contextmanager
import fcntl
import hashlib
import json
from pathlib import Path
import os
import stat
import subprocess
import tempfile
import time
import uuid
from typing import Any, Callable, Iterable

from .checkpoints import write_json_atomic
from .model import FPS, SCHEMA_VERSION, CutList, Scene, Source, build_cut_list, validate_cut_list
from .openshot_cli import ExportInterrupted, OpenShotCLI, UnconfirmedExport
from .recovery import progress as read_progress
from .preflight import DEFAULT_FFMPEG, DEFAULT_FFPROBE, DEFAULT_OPENSHOT, output_conflict, work_boundary_finding
from .review import _outbound_brief, ReviewFailure, build_review_stage, review_context, run_review
from .select import CandidateInterval, SelectionResult, SelectionTrace, select_candidates, select_cut_list
from .verify import VerificationError, hash_file, verify_freshness, verify_movie, verify_project, verify_source_integrity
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


class WorkConflict(ValueError):
    """Another job already owns this output name. No composition has started."""


class WorkUnavailable(ValueError):
    """The requested directory could not be safely locked."""


class SelectionUnavailable(ValueError):
    """A valid local selection outcome that must stop before native assembly."""

    def __init__(self, result: SelectionResult) -> None:
        super().__init__(result.message)
        self.result = result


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


def _outfit_frame_batches(ffmpeg: str, source: Source, folder: Path, *, reuse=None, guard=None):
    """Use bounded runs of one decode, each containing adjacent 30 fps bursts."""
    limit = _OUTFIT_CHUNK
    for start in range(0, source.duration_frames, limit):
        if reuse and reuse(start // limit):
            yield None
            continue
        length = min(limit, source.duration_frames - start)
        with tempfile.TemporaryDirectory(prefix="frames-", dir=folder) as temp:
            destination = Path(temp)
            args = [
                    ffmpeg,
                    "-nostdin",
                    "-xerror",
                    "-protocol_whitelist",
                    "file",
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
                    "-fps_mode",
                    "passthrough",
                    "-start_number",
                    "0",
                    "-q:v",
                    "4",
                    str(destination / "f-%05d.jpg"),
                ]

            def decode():
                for partial in destination.glob("f-*.jpg"):
                    partial.unlink()
                subprocess.run(args, capture_output=True, check=True, timeout=300)
                bursts, tail = divmod(length, _OUTFIT_PERIOD)
                expected = bursts * _BURST + min(tail, _BURST)
                if guard and any(not (destination / f"f-{n:05d}.jpg").stat().st_size
                                 for n in range(expected)):
                    raise ValueError("Incomplete local outfit frames.")
                if not any(destination.glob("f-*.jpg")):
                    raise ValueError("No local outfit frames could be decoded.")

            if guard:
                guard.read_source(decode, paths=(source.path,))
            else:
                decode()
            frames = []
            for n, path in enumerate(sorted(destination.glob("f-*.jpg"))):
                offset = n // _BURST * _OUTFIT_PERIOD + n % _BURST
                if offset < length:
                    frames.append((path, start + offset))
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
            if checkpoint is not None:
                checkpoint.outfit_source(source, specs)

            def reuse(chunk):
                saved = checkpoint.outfit_chunk(source, chunk, key)
                if saved is None:
                    return False
                output.extend(saved)
                return True

            options = {"reuse": reuse} if checkpoint is not None else {}
            if getattr(checkpoint, "guard", None):
                options["guard"] = checkpoint.guard
            for chunk, frames in enumerate(
                _outfit_frame_batches(request.ffmpeg_path, source, Path(tmp), **options)
            ):
                if frames is None:
                    continue
                first = len(output)
                frames = tuple(
                    (image, i) for image, i in frames if (Path(source.resolved_path), i) not in excluded
                )
                if not frames:
                    if checkpoint is not None:
                        checkpoint.save_outfit_chunk(source, chunk, [])
                    continue
                cache = {}
                for spec in specs:
                    crop = spec.sample_path, spec.sample_box
                    if crop not in cache:
                        cache[crop] = _guarded_source_read(
                            checkpoint, lambda: runner.run(key, day, frames, spec=spec))
                        if runner.executable.is_file():
                            runner._built = True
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
            read_progress()
    return digest.hexdigest()


def _check_probe_source(path: Path, before: os.stat_result) -> None:
    """Keep the header and decoded timestamps tied to the same file revision."""
    try:
        after = path.stat()
    except OSError as error:
        raise SourceChanged(f"Source changed or became inaccessible during probe: {path}") from error
    if (not os.path.samestat(before, after) or before.st_size != after.st_size
            or before.st_mtime_ns != after.st_mtime_ns or before.st_ctime_ns != after.st_ctime_ns):
        raise SourceChanged(f"Source changed during probe: {path}")


def _probe_video(ffprobe_path: str, path: Path) -> Source:
    """Read media metadata without digesting the file before selection is known."""
    try:
        stat = path.stat()
        completed = subprocess.run(
            [ffprobe_path, "-v", "error", "-show_streams", "-of", "json", str(path)],
            check=True,
            capture_output=True,
            text=True,
            timeout=90,
        )
        _check_probe_source(path, stat)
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
        try:
            frames = _available_frames(video)
        except ValueError:
            frames = _decoded_duration_frames(ffprobe_path, path, video)
            _check_probe_source(path, stat)
    except SourceChanged:
        raise
    except (ValueError, KeyError, TypeError, ZeroDivisionError, subprocess.SubprocessError, OSError) as error:
        raise ValueError(f"Cannot read source video {path}: {error}. Check the file and its video stream.") from error
    capture_day = None
    creation = video.get("tags", {}).get("creation_time")
    if isinstance(creation, str):
        try:
            stamp = datetime.fromisoformat(creation.replace("Z", "+00:00"))
            if stamp.tzinfo is not None and 1990 <= stamp.year <= datetime.now().year + 1:
                capture_day = stamp.date().toordinal()
        except ValueError:
            pass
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


def _decoded_duration_frames(ffprobe_path: str, path: Path, video: dict[str, Any]) -> int:
    """Measure only the selected stream when its header has no usable duration."""
    tick = Fraction(str(video["time_base"]))
    index = int(video["index"])
    if tick <= 0 or index < 0:
        raise ValueError("Invalid video time base or stream index")
    result = subprocess.run(
        [ffprobe_path, "-v", "error", "-select_streams", str(index), "-show_frames",
         "-show_entries", "frame=best_effort_timestamp,pts,duration,pkt_duration", "-of", "json", str(path)],
        check=True, capture_output=True, text=True, timeout=90,
    )
    if result.stderr:
        raise ValueError("Video decoding reported errors")
    rows = json.loads(result.stdout)["frames"]
    if not isinstance(rows, list) or not rows or not all(isinstance(row, dict) for row in rows):
        raise ValueError("No readable video frames")

    def ticks(row, primary, fallback):
        value = row.get(primary)
        if value in (None, "N/A"):
            value = row.get(fallback)
        return None if value in (None, "N/A") else int(str(value))

    stamps = [ticks(row, "best_effort_timestamp", "pts") for row in rows]
    if None in stamps or any(b <= a for a, b in zip(stamps, stamps[1:])):
        raise ValueError("Missing or unordered video timestamps")
    span = stamps[-1] - stamps[0]
    # A constant cadence can alternate between two adjacent integer tick counts.
    step = None
    if len(stamps) >= 3:
        deltas = [b - a for a, b in zip(stamps, stamps[1:])]
        if max(deltas) - min(deltas) <= 1:
            step = Fraction(span, len(deltas))

    last = ticks(rows[-1], "duration", "pkt_duration")
    if last is None:
        last = step
    if last is None or last <= 0:
        raise ValueError("Unreliable final video frame duration")
    duration = (span + last) * tick
    # A millisecond clock can obscure a genuinely partial project frame. Use
    # the rational rate only if every timestamp follows that grid within a tick.
    try:
        period = 1 / Fraction(str(video.get("avg_frame_rate")))
    except (ValueError, ZeroDivisionError):
        return int(duration * FPS)
    exact = len(stamps) * period
    if (step is not None and period > 0 and abs(period - last * tick) < tick
            and abs(exact - duration) <= tick < Fraction(1, 2 * FPS)):
        grid = period / tick
        if all(abs((stamp - stamps[0]) * grid.denominator - i * grid.numerator) < grid.denominator
               for i, stamp in enumerate(stamps)):
            duration = exact
    return int(duration * FPS)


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
    """Stop probing and hashing as soon as enough distinct footage is available."""
    candidates = []
    seen = set()
    available = 0
    for row in _sources(ffprobe_path, source):
        candidate = _capture_baseline(row)
        identity = (candidate.size, candidate.sha256)
        if identity in seen:
            continue
        seen.add(identity)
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


def _guarded_source_read(archive, operation, *, paths=()):
    """The owner alone publishes results and starts external operations."""
    guard = getattr(archive, "guard", None)
    return guard.read_source(operation, errors=(VerificationError,), paths=paths) if guard else operation()


def _check_archive_before_publish(archive):
    if getattr(archive, "guard", None):
        archive.guard.check_root()
        archive.recheck_catalog(publication=True)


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
        repository = Path(__file__).resolve().parents[2]
        roots = (source, work, repository)
        if archive is not None:
            roots += (archive.root,)
            context = archive.bind_review_context(request, roots)
        else:
            context = review_context(receipt, home, request.review_runner, forbidden_roots=roots)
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

        def prepare_schedule(policy):
            return _guarded_source_read(archive, lambda: generate_sample_schedule(
                catalog, policy, request.local_event_cues).excluding(excluded))

        primary = getattr(archive, "review_schedule", None)
        schedules = [primary if primary is not None else prepare_schedule(SamplingPolicy.dense())]
        # A paired experiment is only available to the injected offline harness.
        # Never run a second provider arm on a user's archive.
        if request.sampling_annotations:
            if request.review_runner is None or request.review_runner is subprocess.run:
                raise ReviewFailure("Paired comparison requires an offline process double.")
            schedules.append(prepare_schedule(SamplingPolicy.sparse()))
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
                        if request.progress:
                            request.progress("reviewing")
                        continue
                # Distinct directories prevent reading another batch or a stale reply.
                with tempfile.TemporaryDirectory(prefix="vc-review-") as tmp:
                    stage = Path(tmp).resolve()
                    if any(stage == root or root in stage.parents or stage in root.parents for root in roots):
                        raise ReviewFailure("Review stage overlaps protected files.")
                    def preview(path, frame, out):
                        # Only this batch owns these private, unpublished images.
                        out.unlink(missing_ok=True)
                        _write_preview(request.ffmpeg_path, path, frame, out)
                        if getattr(archive, "guard", None) and not out.stat().st_size:
                            raise ValueError("Empty local preview")

                    batch = _guarded_source_read(archive, lambda: build_review_stage(
                        [(item.source, item.source_frame) for item in samples],
                        stage,
                        analysis_brief=brief,
                        excluded_local_frames=excluded,
                        first_asset=len(assets) + 1,
                        preview_writer=preview,
                    ), paths=(item.source.path for item in samples))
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
                            runner=request.review_runner if request.review_runner is not None else subprocess.run,
                            expected_context=context,
                            event_callback=event,
                            audit_path=audit / f"batch-{events.count('invocation') + 1:06d}.json",
                            disclosure=request.review_disclosure,
                            sentinels=sentinels,
                            forbidden_roots=roots,
                            guard=getattr(archive, "guard", None),
                        )
                    if archive is not None:
                        archive.save_batch(slot, samples, reply)
                        if request.progress:
                            request.progress("reviewing")
                    assets.extend(batch.assets)
                    evidence.extend(reply)
                    completed += 1
            if archive is not None and not runs:
                by_id = {a.asset_id: a for a in assets}
                intervals = []
                for item in evidence:
                    asset = by_id[item.asset_id]
                    start, end = item.frame_range(asset)
                    intervals.append(
                        dict(
                            source_path=asset.source.resolved_path,
                            source_in_frame=start,
                            source_out_frame=end,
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
        save("review_failed", reason=error.reason, reasons=list(error.reasons))
        raise
    except (OSError, subprocess.SubprocessError, ValueError):
        failure = ReviewFailure("Local review preparation failed.")
        save("review_failed", reason=failure.reason, reasons=list(failure.reasons))
        raise failure from None


def _check_source_stat(source: Source) -> None:
    try:
        current = source.path.stat()
    except OSError as error:
        raise SourceChanged(f"Source changed or became inaccessible: {source.path}") from error
    if current.st_size != source.size or current.st_mtime_ns != source.mtime_ns:
        raise SourceChanged(f"Source changed since selection: {source.path}")


def _capture_baseline(source: Source) -> Source:
    """Hash a selected source once, ensuring its stat is stable across the stream read."""
    path = source.path.resolve()
    _check_source_stat(source)
    try:
        digest = _sha256(path)
    except OSError as error:
        raise SourceChanged(f"Source changed or became inaccessible: {path}") from error
    _check_source_stat(source)
    if source.sha256 and source.sha256 != digest:
        raise SourceChanged(f"Source changed after indexing: {path}")
    return replace(source, sha256=digest)


def _check_work(source: Path, work: Path) -> None:
    boundary = work_boundary_finding(source, work)
    if boundary:
        raise WorkUnavailable(f"{boundary.message} {boundary.remediation}")
    conflict = output_conflict(work)
    if conflict:
        raise WorkConflict(f"{conflict.message} {conflict.remediation}")


@contextmanager
def _claim_work(source: Path, work: Path, *, archive=None):
    """Keep one stable lock inode across jobs, including failed attempts."""
    directory = lock = None

    def check_paths():
        if work.resolve() != work or source.resolve(strict=True) != source:
            raise WorkUnavailable("Source or --work path changed during preflight.")
        _check_work(source, work)

    try:
        try:
            _guarded_source_read(archive, check_paths)
            work.mkdir(parents=True, exist_ok=True)
            directory = os.open(work, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                # Serialize creation of the lock itself, even when the directory was empty.
                fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if (work.resolve(strict=True) != work
                        or not os.path.samestat(work.lstat(), os.fstat(directory))):
                    raise WorkUnavailable("Source or --work directory changed before locking.")
                _guarded_source_read(archive, check_paths)
                lock = os.open("compose.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=directory)
                if not stat.S_ISREG(os.fstat(lock).st_mode):
                    raise WorkUnavailable(f"Invalid lock file in --work {work}")
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise WorkConflict(f"Another job is using --work {work}. Choose a new --work folder.") from error
            if (work.resolve(strict=True) != work or not os.path.samestat(work.lstat(), os.fstat(directory))
                    or not os.path.samestat((work / "compose.lock").lstat(), os.fstat(lock))):
                raise WorkUnavailable(f"--work directory or lock changed: {work}")
        except OSError as error:
            raise WorkUnavailable(f"Cannot lock --work {work}: {error}") from error
        yield
    finally:
        if lock is not None:
            os.close(lock)
        if directory is not None:
            os.close(directory)


def _validate_request(request: ComposeRequest) -> tuple[Path, Path]:
    source = request.source_dir.expanduser().resolve()
    work = request.work_dir.expanduser().resolve()
    if not source.is_dir():
        raise ValueError(f"Source directory is unavailable: {source}. Choose a readable directory.")
    _check_work(source, work)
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


def _trace_payload(run_id, cut_list, trace, details=None):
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
    return {"schema_version": 1, "run_id": run_id, "scenes": scenes}


def _write_selection_trace(work: Path, run_id: str, cut_list: CutList | None, trace: SelectionTrace,
                           details=None) -> Path:
    path = work / "selection-trace.json"
    write_json_atomic(path, _trace_payload(run_id, cut_list, trace, details))
    _assert_trace_matches(cut_list, trace)
    return path


def _local_trace(cut_list, archive, work):
    trace = _legacy_selection_trace(cut_list)
    reason = "local picture screening" if archive.quality else "local time sampling across indexed sources"
    if archive.moments:
        reason = "protected moments and " + reason
    return replace(trace, reasons=tuple(
        "local JPEG" if Path(s.source_path).parent == work / "photos" else reason
        for s in cut_list.scenes
    ))


def _restore_vision(archive, cut, data, rows, sources):
    from .vision_select import trace_events

    profile = archive.vision_profile
    observed, decisions = data["vision-observations.json"], data["vision-decisions.json"]
    for record in (observed, decisions):
        if (record["model"], record["revision"]) != (profile.model, profile.revision):
            raise ValueError
    sampling = data["vision-sampling.json"]
    if sampling["policy"] != archive.vision["sampling"]:
        raise ValueError
    batches = sampling["base"] + sampling["refined"]
    for event in observed["events"]:
        number = int(event["id"].split("-")[0][1:])
        if (number < 0 or batches[number] != dict(sha256=event["sha256"], frames=event["frames"])
                or event["start"] not in event["frames"] or event["end"] - 1 not in event["frames"]):
            raise ValueError
    audit = decisions["decisions"]
    intervals = []
    for scene, row in zip(cut.scenes, rows):
        key = row["candidate_id"]
        decision = audit[key]
        source = sources[scene.source_path]
        if (decision["sha256"] != source.sha256
                or (decision["selected_start"], decision["selected_end"],
                    decision["timeline_in_frame"], decision["timeline_out_frame"]) !=
                   (scene.source_in_frame, scene.source_out_frame, scene.timeline_in_frame, scene.timeline_out_frame)):
            raise ValueError
        intervals.append(CandidateInterval(source, scene.source_in_frame, scene.source_out_frame, key,
                                           action=decision.get("action", "keep")))
    trace = SelectionTrace(tuple(intervals), tuple(r["reason"] for r in rows))
    result = SelectionResult("selected", "", cut, trace)
    archive.vision_details = trace_events(result, audit, observed["events"], profile)
    archive.details["vision"]["analysis_status"] = "reused_cut"
    return trace


def _restore_candidates(request, archive, cut, data, rows, appearances):
    from .review import validate_evidence
    from .select import _reason

    local = _outfit_candidates(archive.catalog, appearances) if request.outfit_specs else ()
    candidates = list(local)
    if request.review_mode == "codex":
        review = data["review.json"]
        if (review["status"] != "validated" or review["selection_status"] != "selected"
                or review["schedule_digest"] != archive.review_schedule_digest):
            raise ValueError
        assets = archive._review_assets(archive.review_schedule.samples)
        by_id = {asset.asset_id: asset for asset in assets}
        candidates, intervals = [], []
        for item in validate_evidence({"items": review["items"]}, assets):
            asset = by_id[item.asset_id]
            start, end = item.frame_range(asset)
            intervals.append(dict(source_path=asset.source.resolved_path, source_in_frame=start,
                                  source_out_frame=end, tags=list(item.tags), action=item.action))
            candidate = CandidateInterval(asset.source, start, end, item.asset_id, action=item.action,
                                          complete=item.complete, tags=frozenset(item.tags))
            if not local:
                candidates.append(candidate)
            for span in local:
                a, b = max(start, span.source_in_frame), min(end, span.source_out_frame)
                if span.source.path == asset.source.path and a < b:
                    candidates.append(replace(candidate, participants=span.participants,
                                              source_in_frame=a, source_out_frame=b))
        if data["candidates.json"] != dict(schema_version=1, intervals=intervals):
            raise ValueError
        review.update(events=[], invocations=0, completed_batches=0, reused_cut=True)
    intervals, reasons = [], []
    for i, (scene, row) in enumerate(zip(cut.scenes, rows), 1):
        for candidate in candidates:
            if (row["evidence_ids"] == [candidate.asset_id] and candidate.source.resolved_path == scene.source_path
                    and candidate.source_in_frame <= scene.source_in_frame < scene.source_out_frame <= candidate.source_out_frame
                    and _reason(candidate, i, i == 1) == row["reason"]):
                intervals.append(replace(candidate, source_in_frame=scene.source_in_frame,
                                         source_out_frame=scene.source_out_frame))
                reasons.append(row["reason"])
                break
        else:
            raise ValueError
    return SelectionTrace(tuple(intervals), tuple(reasons))


def _validate_screening(archive, cut, audit):
    from .quality import RATE

    if audit["schema_version"] != 1 or audit["sample_fps"] != RATE:
        raise ValueError
    offsets, offset = {}, 0
    for source in sorted(archive.catalog, key=lambda s: (s.capture_day is None, s.capture_day or 0, s.resolved_path)):
        offsets[source.resolved_path] = offset
        offset += source.duration_frames
    # A single window can cross several files or contain an inserted photo.
    scenes = iter(s for s in cut.scenes if s.source_path in offsets)
    for window in audit["windows"]:
        at, length = window["selected"], window["frames"]
        if type(at) is not int or type(length) is not int or length <= 0:
            raise ValueError
        if window["reason"] in {"protected", "no_slack"}:
            if at != window["original"]:
                raise ValueError
        elif window["reason"] != "screened" or not any(
                r["start"] == at and r["flags"] == window["flags"] for r in window["candidates"]):
            raise ValueError
        while length > 0:
            scene = next(scenes, None)
            if (not scene or at != offsets[scene.source_path] + scene.source_in_frame
                    or scene.duration_frames > length):
                raise ValueError
            length -= scene.duration_frames
            at += scene.duration_frames
    if next(scenes, None):
        raise ValueError


def _restore_trace(request, archive, pending, *, publish=True):
    from .archive import digest
    from .trip_media import restore_photo_clips

    folder, data, tracks = pending
    raw = data["cut-list.json"]
    work = request.work_dir if publish else None
    try:
        sources = {s.resolved_path: s for s in archive.catalog}
        copies = {}
        if "photos.json" in data:
            clips, copies, updated = restore_photo_clips(archive, folder, work, data["photos.json"]["photos"])
            sources.update(clips)
            if work:
                data["photos.json"] = dict(photos=updated)
        if any(sources[s["path"]].to_dict() != s for s in raw["sources"]):
            raise ValueError
        cut = _guarded_source_read(archive, lambda: CutList.from_dict(raw))
        cut = cut.with_sources(sources[str(s.path)] for s in cut.sources)
        if (cut.target_frames != archive.target
                or {s.resolved_path for s in cut.sources} != {s.source_path for s in cut.scenes}
                or any(s.has_audio != sources[s.source_path].has_audio for s in cut.scenes)
                or type(raw["created_at_ns"]) is not int
                or digest(raw) != digest(dict(cut.to_dict(), run_id=raw["run_id"], created_at_ns=raw["created_at_ns"]))):
            raise ValueError
        rows = data["selection-trace.json"]["scenes"]
        appearances = ()
        if request.outfit_specs:
            roster = data["appearance-list.json"]
            if len(roster["appearances"]) != len(tracks) or roster["policy"] != OutfitPolicy().to_dict():
                raise ValueError
            appearances = validate_appearances(
                (Appearance(**row, track_id=track) for row, track in zip(roster["appearances"], tracks)),
                archive.catalog, cut)
        if archive.vision:
            trace = _restore_vision(archive, cut, data, rows, sources)
        elif request.review_mode == "codex" or request.outfit_specs:
            trace = _restore_candidates(request, archive, cut, data, rows, appearances)
        else:
            trace = _local_trace(cut, archive, folder)
            if "screening.json" in data:
                _validate_screening(archive, cut, data["screening.json"])
        expected = _trace_payload(raw["run_id"], cut, trace, getattr(archive, "vision_details", None))
        if digest(expected) != digest(data["selection-trace.json"]):
            raise ValueError
        if copies:
            cut = replace(cut, sources=tuple(copies.get(s.resolved_path, s) for s in cut.sources),
                          scenes=tuple(replace(s, source_path=str(copies[s.source_path].path))
                                       if s.source_path in copies else s for s in cut.scenes))
            trace = _local_trace(cut, archive, work)
        if work:
            for name, payload in data.items():
                if name not in {"cut-list.json", "selection-trace.json", "appearance-list.json"}:
                    write_json_atomic(work / name, payload)
    except (ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError, OSError):
        raise ValueError("invalid_pending_cut") from None
    archive.details.update(reused_cut=True, resumed_from=str(folder))
    return cut, trace, appearances


def _require_revision(path: Path, expected: str | None) -> None:
    if not expected:
        raise VerificationError(f"Missing OpenShot output snapshot: {path}")
    try:
        if hash_file(path) != expected:
            raise VerificationError(f"OpenShot output changed since it was written: {path}")
    except OSError as error:
        raise VerificationError(f"Cannot read OpenShot output: {path}") from error


def compose(request: ComposeRequest, *, archive=None) -> dict[str, Any]:
    """Compose and independently verify one native OpenShot project and MP4."""
    expected_source = _guarded_source_read(archive, lambda: request.source_dir.expanduser().resolve())
    if getattr(archive, "guard", None):
        archive.guard.check_root()
        if expected_source != archive.guard.source:
            raise WorkUnavailable("The pinned archive path changed during preflight.")
    expected_work = request.work_dir.expanduser().resolve()
    source, work = _guarded_source_read(archive, lambda: _validate_request(request))

    def check_paths():
        if (work.resolve() != expected_work or source.resolve() != expected_source
                or request.work_dir.expanduser().resolve() != expected_work
                or request.source_dir.expanduser().resolve() != expected_source):
            raise WorkUnavailable("Source or --work path changed during preflight.")
        _check_work(expected_source, expected_work)

    with _claim_work(expected_source, expected_work, archive=archive):
        _guarded_source_read(archive, check_paths)
        return _compose_claimed(request, source, work, archive)


def _bind_selection(request, archive, exclusions):
    archive.excluded = exclusions
    if request.review_mode == "codex":
        roots = (request.source_dir, request.work_dir, Path(__file__).resolve().parents[2], archive.root)
        archive.bind_review_context(request, roots)
        archive.review_schedule = _guarded_source_read(archive, lambda: generate_sample_schedule(
            archive.catalog, SamplingPolicy.dense(), request.local_event_cues).excluding(exclusions))
        archive.review_schedule_digest = archive.review_schedule.digest


def _compose_claimed(request: ComposeRequest, source: Path, work: Path, archive) -> dict[str, Any]:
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
        baseline_captured = False
        catalog = archive.catalog if archive is not None else None
        checkpoint = getattr(archive, "input_digest", None)
        exclusions = set()
        if catalog is None and (request.outfit_specs or request.review_mode == "codex"):
            catalog = _index_sources(request.ffprobe_path, source)
        if request.outfit_specs:
            if archive is not None:
                stage = "outfits"
                record(stage)
            exclusions = _guarded_source_read(archive, lambda: _sample_exclusions(
                request.outfit_specs, catalog, external=request.review_mode == "codex"))
        if checkpoint:
            _bind_selection(request, archive, exclusions)
        pending = archive.load_pending_cut(request) if checkpoint else None
        if request.outfit_specs and not pending:
            appearances = validate_appearances(
                (
                    archive.outfits(request, exclusions)
                    if archive is not None
                    else _local_outfit_appearances(request, catalog, exclusions)
                ),
                catalog,
            )
            write_appearance_list(work / "appearance-list.json", appearances)
        if pending:
            cut_list, selection_trace, appearances = _restore_trace(request, archive, pending)
        elif request.review_mode == "codex" or request.outfit_specs:
            if archive is not None:
                stage = "reviewing" if request.review_mode == "codex" else "selecting"
                record(stage)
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
            selection_trace = _local_trace(cut_list, archive, work)
        else:
            cut_list = _select_sources(request.ffprobe_path, source, target_frames)
            baseline_captured = True
        validate_cut_list(cut_list)
        if request.outfit_specs:
            appearances = validate_appearances(
                _link_appearance_scenes(appearances, cut_list), catalog, cut_list
            )
            write_appearance_list(work / "appearance-list.json", appearances)
        if baseline_captured:
            for selected in cut_list.sources:
                _check_source_stat(selected)
        else:
            if archive is not None:
                for selected in cut_list.sources:
                    if selected.path.parent != work / "photos":
                        archive.note_source(selected.path)
                stage = "checking_sources"
                record(stage)
            cut_list = cut_list.with_sources(
                _guarded_source_read(archive, lambda: _capture_baseline(selected))
                for selected in cut_list.sources)
        validate_cut_list(cut_list)
        write_json_atomic(
            work / "cut-list.json", {**cut_list.to_dict(), "run_id": run_id, "created_at_ns": time.time_ns()}
        )
        trace_path = _write_selection_trace(
            work, run_id, cut_list, selection_trace or _legacy_selection_trace(cut_list),
            getattr(archive, "vision_details", None),
        )
        if checkpoint:
            archive.save_pending_cut(request, run_id, appearances)
            archive.selected_cut = cut_list
        osp_path = work / "first-film.osp"
        mp4_path = work / "first-film.mp4"
        stage = "creating_project"
        if archive is not None:
            record(stage)
        adapter = OpenShotCLI(request.openshot_path)
        if checkpoint:
            def export_checkpoint(session_id, job_id, state):
                nonlocal stage
                from .archive import digest
                payload = dict(schema_version=1, run_id=run_id, attempt=str(work), session_id=session_id,
                               job_id=job_id, state=state)
                saved = {**payload, "checksum": digest(payload)}
                # Only a failure inside this callback proves start was never sent.
                if state == "starting":
                    stage = "saving_export_start"
                # Keep a recoverable job ID even if one destination fails.
                try:
                    write_json_atomic(archive.root / "export-state.json", saved)
                finally:
                    write_json_atomic(work / "export-state.json", saved)
                if state == "starting":
                    stage = "exporting"

            adapter.export_checkpoint = export_checkpoint
        if getattr(archive, "guard", None):
            adapter.guard = archive.guard
            _check_archive_before_publish(archive)
        adapter.create_project(_adapter_scenes(cut_list.scenes), osp_path)
        saved_sha256 = adapter._saved_sha256
        stage = "project_saved"
        _require_revision(osp_path, saved_sha256)
        record(stage)
        stage = "exporting"
        record("exporting")
        _require_revision(osp_path, saved_sha256)
        fresh_readback = adapter.reopen_and_export(osp_path, mp4_path, target_frames)
        stage = "verifying"
        exported_sha256 = adapter._exported_sha256
        _require_revision(osp_path, saved_sha256)
        _require_revision(mp4_path, exported_sha256)
        if request.progress:
            request.progress(stage)
        reopened_scenes = _guarded_source_read(
            archive, lambda: verify_project(adapter, osp_path, cut_list, readback=fresh_readback))
        movie = _guarded_source_read(
            archive, lambda: verify_movie(request.ffmpeg_path, request.ffprobe_path, mp4_path, cut_list))
        source_integrity = _guarded_source_read(archive, lambda: verify_source_integrity(cut_list))
        report = {
            **movie,
            "schema_version": SCHEMA_VERSION,
            "run_id": run_id,
            "status": "verified",
            "target_frames": target_frames,
            "actual_frames": movie["actual_frames"],
            "osp_path": str(osp_path.resolve()),
            "mp4_path": str(mp4_path.resolve()),
            "osp_sha256": saved_sha256,
            "mp4_sha256": exported_sha256,
            "verified_at_ns": time.time_ns(),
            "sources": [selected.to_dict() for selected in cut_list.sources],
            "source_integrity": source_integrity,
            "scenes": [scene.to_dict() for scene in cut_list.scenes],
            "fresh_readback": fresh_readback,
            "reopened_scenes": reopened_scenes,
        }
        _assert_trace_matches(cut_list, selection_trace or _legacy_selection_trace(cut_list))
        report["selection_trace_path"] = str(trace_path.resolve())
        if checkpoint:
            report.update(input_digest=archive.input_digest, catalog_digest=archive.catalog_digest,
                          reused_cut=bool(pending), resumed_from=archive.details.get("resumed_from"))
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
        _check_archive_before_publish(archive)
        try:
            verify_freshness(osp_path, mp4_path, report)
        except OSError as error:
            raise VerificationError("Cannot read the OpenShot output pair before publication.") from error
        write_json_atomic(report_path, report)
        record("verified")
        return report
    except ReviewFailure as error:
        record("review_failed", reason=error.reason, reasons=list(error.reasons))
        raise
    except SelectionUnavailable as error:
        shortfall = error.result.shortfall
        record(
            error.result.status,
            message=error.result.message,
            available_frames=shortfall.available_frames if shortfall else (
                0 if error.result.status == "no_matches" else None),
            missing_frames=shortfall.missing_frames if shortfall else (
                target_frames if error.result.status == "no_matches" else None),
        )
        raise
    except ExportInterrupted:
        record("interrupted", stage=stage, reason="archive_unavailable")
        raise
    except UnconfirmedExport as error:
        writer = adapter._writer
        details = dict(session_id=writer[0], job_id=writer[1]) if writer else {}
        record("failed", stage="export_unconfirmed", remediation=error.trip_guidance if checkpoint else str(error),
               cleanup_required=True, **details)
        raise
    except Exception as error:
        record(
            "failed",
            stage=stage,
            remediation="Inspect job.json and verify local sources and tools.",
            error=str(error),
        )
        raise
