"""Local trip jobs. Each export attempt gets a new folder, including after failure."""

from __future__ import annotations

import argparse
from contextlib import contextmanager, redirect_stdout, redirect_stderr
from dataclasses import replace
import fcntl
import json
import os
from pathlib import Path
import re
import resource
import shlex
import stat
import subprocess
import sys
import time

from . import annotations, pipeline, soundtrack
from .archive import TripCache, read, digest
from .checkpoints import locked_work
from .cli import _outfit_specs
from .model import InsufficientMaterial, FPS
from .moments import parse_moments, protected_windows
from .outfits import OutfitSpec
from .preflight import run_preflight, ToolPaths
from .recovery import SourceGuard, check_root, identity, read_source
from .verify import verify_freshness, hash_file


def fresh(root, stem):
    for n in range(1, 100000):
        path = root / f"{stem}-{n:03d}"
        if not os.path.lexists(path):
            return path
    raise ValueError("No unused attempt name")


def _safe_reason(exc):
    code = str(exc)
    if code in {"archive_unavailable", "archive_changed", "codex_usage_limit", "vision_unavailable",
                "approval_required", "budget_exhausted", "invalid_budget", "invalid_pending_cut",
                "export_unconfirmed", "invalid_checkpoint", "interrupted", "no_matches",
                "insufficient_material", "insufficient_allowed_material", "invalid_observation",
                "invalid_profile", "invalid_rules", "model_revision_mismatch", "review_failed",
                "vision_failed", "vision_probe_failed", "invalid_reply", "invalid_cache"}:
        return code
    return "failed"


def _resume_command(root, summary, review_home, approval, vision_approval, *,
                    index_only=False, prepare_vision=False):
    args = ["scripts/trip", "--resume", str(root)]
    if summary:
        args.append("--summary")
    if index_only:
        args.append("--index-only")
    if prepare_vision:
        args.append("--prepare-vision")
    for flag, value in (("--review-codex-home", review_home), ("--review-approval", approval),
                        ("--vision-approval", vision_approval)):
        if value:
            args.extend((flag, str(value.expanduser().absolute())))
    return shlex.join(args)


def _check_work(root, descriptor, expected):
    info = os.fstat(descriptor)
    if not os.path.samestat(info, root.lstat()) or identity(info) != expected:
        raise ValueError("Trip folder changed.")


@contextmanager
def _locked(root, name=None):
    flags = os.O_RDONLY | os.O_DIRECTORY if name is None else os.O_RDWR | os.O_CREAT | os.O_NONBLOCK
    descriptor = os.open(root if name is None else root / name, flags | os.O_NOFOLLOW, 0o600)
    try:
        if name and not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("Expected a regular trip lock.")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("Trip job already running.") from exc
        yield descriptor
    finally:
        os.close(descriptor)


def _recipe(directory):
    fd = os.open("trip.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd) as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Expected a regular trip.json file.")
        recipe = json.load(stream)
    if not isinstance(recipe, dict) or recipe.get("schema_version") != 1:
        raise ValueError("Missing or unsupported trip.json")
    return recipe


@contextmanager
def _job(root):
    expected = identity(root.lstat())
    with _locked(root) as directory:
        recipe = _recipe(directory)
        _check_work(root, directory, recipe.get("work_identity", expected))
        saved = read(root / "index.json")
        if saved and saved.get("source") != recipe["source"]:
            raise ValueError("Trip archive path changed.")
        guard = SourceGuard(Path(recipe["source"]), root,
                            saved.get("source_identity", recipe.get("source_identity")),
                            known=saved.get("files", ()))
        guard.check_root(allow_missing=True)
        _check_work(root, directory, expected)
        with _locked(root, "trip.lock"):
            _check_work(root, directory, expected)
            if _recipe(directory) != recipe:
                raise ValueError("Trip recipe changed.")
            with locked_work(root, directory):
                yield recipe, guard


def _export_checkpoint(path, previous):
    """Preserve the last successful attempt before replacing a legacy run report."""
    if os.path.lexists(path):
        saved = read(path) if not path.is_symlink() and path.is_file() else {}
        version = saved.get("schema_version")
        fields = {"attempt", "input_digest", "catalog_digest"}
        if version == 2:
            fields.update(("run_id", "report_sha256"))
        if (type(version) is not int or version not in (1, 2)
                or set(saved) != fields | {"schema_version"}
                or not all(isinstance(saved.get(k), str) and saved[k] for k in fields)):
            raise ValueError("Invalid verified-export.json. Keep this job and start a separate one.")
        return saved
    if previous.get("status") == "verified" and previous.get("catalog_digest"):
        saved = {k: previous[k] for k in ("schema_version", "attempt", "input_digest", "catalog_digest")}
        pipeline.write_json_atomic(path, saved)
        return saved
    return {}


def _attempt_folder(root, value):
    prior = Path(value)
    if (prior.parent != root or str(prior) != value or not re.fullmatch("attempt-[0-9]{3,5}", prior.name)
            or prior.is_symlink() or not prior.is_dir()):
        raise ValueError("Invalid saved export folder.")
    return prior


def _valid_export_id(value):
    return isinstance(value, str) and bool(value.strip()) and not value.startswith("-")


def _export_state(path):
    if not os.path.lexists(path):
        return None
    saved = read(path) if not path.is_symlink() and path.is_file() else {}
    if (saved.pop("checksum", None) != digest(saved)
            or type(saved.get("schema_version")) is not int or saved["schema_version"] != 1
            or set(saved) != {"attempt", "run_id", "session_id", "job_id", "state", "schema_version"}
            or not all(_valid_export_id(saved[k]) for k in ("attempt", "run_id", "session_id"))
            or saved["state"] not in ("starting", "running", "completed", "cancelled", "failed")
            or (saved["state"] == "starting" and saved["job_id"] is not None)
            or (saved["state"] != "starting" and not _valid_export_id(saved["job_id"]))):
        raise pipeline.UnconfirmedExport("export_unconfirmed")
    return saved


def _confirm_previous_export(root, request, previous=None):
    """Check both attempts when a restored root record predates the pending cut."""
    path = root / "export-state.json"
    saved = _export_state(path)
    attempts = {}
    if saved:
        try:
            attempts[_attempt_folder(root, saved["attempt"])] = saved["run_id"]
        except ValueError:
            raise pipeline.UnconfirmedExport("export_unconfirmed") from None
    pending = root / "pending-cut.json"
    if os.path.lexists(pending):
        header = read(pending) if pending.is_file() and not pending.is_symlink() else {}
        try:
            if header.pop("checksum") != digest(header) or not isinstance(header["run_id"], str):
                raise ValueError
            prior = _attempt_folder(root, header["attempt"])
        except (ValueError, TypeError, KeyError):
            raise ValueError("invalid_pending_cut") from None
        attempts[prior] = header["run_id"]

    unconfirmed = previous and previous.get("reason") == "export_unconfirmed"
    if not attempts and unconfirmed:
        raise pipeline.UnconfirmedExport("export_unconfirmed")
    for folder, run_id in attempts.items():
        job = read(folder / "job.json")
        local = _export_state(folder / path.name)
        current = saved if saved and saved["attempt"] == str(folder) else None
        records = [row for row in (current, local) if row]
        if job.get("run_id") != run_id or any(
                row["run_id"] != run_id or row["attempt"] != str(folder) for row in records):
            raise pipeline.UnconfirmedExport("export_unconfirmed")
        if not records:
            # The cut is saved before project creation and before export start.
            if unconfirmed or job.get("stage") == "export_unconfirmed":
                raise pipeline.UnconfirmedExport("export_unconfirmed")
            continue
        sessions = {row["session_id"] for row in records}
        jobs = {row["job_id"] for row in records if row["job_id"]}
        if (len(sessions) == 1 and not jobs and job.get("status") == "failed"
                and job.get("stage") == "saving_export_start"):
            continue
        if job.get("stage") == "export_unconfirmed" and "session_id" in job:
            if not all(_valid_export_id(job.get(k)) for k in ("session_id", "job_id")):
                raise pipeline.UnconfirmedExport("export_unconfirmed")
            sessions.add(job["session_id"])
            jobs.add(job["job_id"])
        if len(sessions) != 1 or len(jobs) != 1:
            raise pipeline.UnconfirmedExport("export_unconfirmed")
        if current == local and current["state"] in ("completed", "cancelled", "failed"):
            continue
        session_id, job_id = sessions.pop(), jobs.pop()
        editor = pipeline.OpenShotCLI(request.openshot_path)
        state = editor.confirm_stopped(session_id, job_id)
        stopped = dict(records[0], state=state, job_id=job_id)
        stopped["checksum"] = digest(stopped)
        pipeline.write_json_atomic(folder / path.name, stopped)
        pipeline.write_json_atomic(path, stopped)


def _legacy_cut(cache, prior, verified):
    """Reports predating input digests must still belong to this attempt and catalog."""
    job = read(prior / "job.json")
    raw = read(prior / "cut-list.json")
    trace = read(prior / "selection-trace.json")
    if (job.get("status") != "verified" or job.get("target_frames") != cache.target
            or any(item.get("run_id") != verified["run_id"] for item in (job, raw, trace))
            or "reused_cut" in verified or "resumed_from" in verified):
        raise pipeline.VerificationError("Cannot establish the origin of the legacy export.")

    def restore():
        allowed = {str(source.path): source.to_dict() for source in cache.catalog}
        allowed.update({clip["path"]: clip for clip in verified.get("photo_clips", [])})
        if any(allowed.get(source["path"]) != source for source in raw["sources"]):
            raise ValueError
        return pipeline.CutList.from_dict(raw)

    try:
        return pipeline._guarded_source_read(cache, restore)
    except (KeyError, TypeError, ValueError):
        raise pipeline.VerificationError("Legacy sources do not match this archive.") from None


def _verify_saved_attempt(cache, prior, *, expected=None, cut=None, saved=None):
    import hashlib
    path = prior / "report.json"
    try:
        content = path.read_bytes() if path.is_file() and not path.is_symlink() else b""
        verified = json.loads(content)
    except (OSError, ValueError):
        raise pipeline.VerificationError("Cannot read the saved export report.") from None
    report_sha256 = hashlib.sha256(content).hexdigest()
    if not isinstance(verified, dict) or not isinstance(verified.get("run_id"), str) or not verified["run_id"]:
        raise pipeline.VerificationError("Missing export run ID.")
    if saved and saved["schema_version"] == 2 and (
            saved["run_id"] != verified["run_id"] or saved["report_sha256"] != report_sha256):
        raise pipeline.VerificationError("Saved export does not match the verified report.")
    if expected is not None and digest(expected) != digest(verified):
        raise pipeline.VerificationError("Saved report changed during publication.")
    legacy = saved and "input_digest" not in verified and "catalog_digest" not in verified
    if not legacy and (verified.get("input_digest") != cache.input_digest
                       or verified.get("catalog_digest") != cache.catalog_digest):
        raise pipeline.VerificationError("Saved report does not match the trip settings and archive.")
    osp, movie = prior / "first-film.osp", prior / "first-film.mp4"
    verify_freshness(osp, movie, verified)
    if verified.get("actual_frames") != cache.target:
        raise ValueError("Saved export does not match the requested duration.")
    for photo in verified.get("photo_clips", []):
        clip = Path(photo["path"])
        if (clip.parent != prior / "photos" or clip.parent.is_symlink() or clip.is_symlink()
                or not clip.is_file() or hash_file(clip) != photo["sha256"]):
            raise ValueError("A saved photo clip changed. Keep this project and start a new trip.")
    if legacy:
        cut = _legacy_cut(cache, prior, verified)
    if cut is not None:
        integrity, data = pipeline._guarded_source_read(
            cache, lambda: (pipeline.verify_source_integrity(cut), cut.to_dict()))
        if (verified.get("target_frames") != cache.target or cut.target_frames != cache.target
                or verified.get("sources") != data["sources"] or verified.get("scenes") != data["scenes"]
                or verified.get("source_integrity") != integrity
                or verified.get("selection_trace_path") != str(prior / "selection-trace.json")
                or verified.get("run_id") != read(prior / "cut-list.json").get("run_id")):
            raise pipeline.VerificationError("Saved report does not match the saved cut.")
    latest = latest_version(prior, verified)
    pipeline._check_archive_before_publish(cache)
    verify_freshness(osp, movie, verified)
    version = {}
    if latest is not verified:
        verify_freshness(Path(latest["osp_path"]), Path(latest["mp4_path"]), latest)
        version = dict(edit=Path(latest["osp_path"]).parent.name, original=delivery(verified))
    pipeline._require_revision(path, report_sha256)
    if not saved or saved["schema_version"] == 1:
        pipeline.write_json_atomic(cache.root / "verified-export.json", dict(
            schema_version=2, attempt=str(prior), input_digest=cache.input_digest, catalog_digest=cache.catalog_digest,
            run_id=verified["run_id"], report_sha256=report_sha256))
    return {**version, **delivery(latest)}


def _recover_publication(cache, request):
    """Consider only a report linked to the sealed selection, never the newest folder."""
    path = cache.root / "pending-cut.json"
    if path.is_symlink() or not path.is_file():
        return None
    header = read(path)
    if (header.get("input_digest") != cache.input_digest or header.get("catalog_digest") != cache.catalog_digest):
        return None
    try:
        prior = _attempt_folder(cache.root, header["attempt"])
    except (ValueError, TypeError, KeyError):
        raise ValueError("invalid_pending_cut") from None
    if not os.path.lexists(prior / "report.json"):
        return None
    exclusions = cache.guard.read_source(lambda: pipeline._sample_exclusions(
        request.outfit_specs, cache.catalog, external=request.review_mode == "codex")) if request.outfit_specs else set()
    pipeline._bind_selection(request, cache, exclusions)
    pending = cache.load_pending_cut(request)
    if not pending:
        return None
    if pending[0] != prior:
        raise ValueError("invalid_pending_cut")
    cut, _, _ = pipeline._restore_trace(request, cache, pending, publish=False)
    return prior, cut


def latest_version(attempt, original):
    """The edit report is written last, after verification, even for older jobs."""
    base = attempt / "first-film.osp"
    parents, reports = {}, {}
    for folder in attempt.glob("edit-*"):
        if not re.fullmatch(r"edit-[0-9]+", folder.name) or folder.is_symlink():
            continue
        path = folder / "report.json"
        if not os.path.lexists(path):
            continue  # Interrupted edit, never published.
        record = folder / "changes.json"
        if any(p.is_symlink() or not p.is_file() for p in (path, record)):
            raise ValueError("Invalid saved edit records. Inspect the saved project before resuming.")
        changes = read(record)
        output = folder / "film.osp"
        if (not isinstance(changes, dict) or changes.get("output") != str(output)
                or not isinstance(changes.get("source"), str) or not changes["source"]):
            raise ValueError("Invalid saved edit. Inspect the saved project before resuming.")
        parents[output] = Path(changes["source"])
        reports[output] = path

    # A separate Save As can have its own edit-*/film.osp descendants.
    # Follow actual parent links in either directory order and memoize each result.
    rooted = {base: True}
    candidates = []
    for output, path in reports.items():
        current, seen = output, set()
        while current not in rooted:
            if current in seen:
                raise ValueError("Cyclic edit history. Inspect the saved edits before resuming.")
            if current not in parents:
                if (current.parent.parent == attempt and current.name == "film.osp"
                        and re.fullmatch(r"edit-[0-9]+", current.parent.name)):
                    raise ValueError("Incomplete edit history. Inspect the saved edits before resuming.")
                rooted[current] = False
                break
            seen.add(current)
            current = parents[current]
        rooted.update(dict.fromkeys(seen, rooted[current]))
        if not rooted[output]:
            continue
        report = read(path)
        if (not isinstance(report, dict) or report.get("status") != "verified"
                or type(report.get("verified_at_ns")) is not int
                or report.get("osp_path") != str(output) or report.get("mp4_path") != str(output.with_suffix(".mp4"))):
            raise ValueError("Damaged edit report. Inspect the saved edits before resuming.")
        candidates.append((report["verified_at_ns"], output.parent, report))
    if not candidates:
        return original
    _, folder, report = max(candidates)
    osp, movie = folder / "film.osp", folder / "film.mp4"
    if osp.is_symlink() or movie.is_symlink():
        raise ValueError("Invalid saved edit. Inspect the saved project before resuming.")
    verify_freshness(osp, movie, report)
    if type(report.get("actual_frames")) is not int or report["actual_frames"] <= 0:
        raise ValueError("Missing edit duration")
    return report


def delivery(report):
    result = dict(
        actual_frames=report["actual_frames"],
        mp4_path=report["mp4_path"],
        osp_path=report["osp_path"],
        dark_intervals=report.get("dark_intervals", []),
        still_intervals=report.get("still_intervals", []),
    )
    for key in ("adjusted_windows", "flagged_windows"):
        if type(report.get(key)) is int:
            result[key] = report[key]
    if "photo_clips" in report:
        result["photos_used"] = len(report["photo_clips"])
    return result


def _vision_profile(recipe):
    config = recipe.get("vision")
    if recipe.get("selection") != "vision":
        if config is not None:
            raise ValueError("Unexpected vision settings.")
        return None
    if (not isinstance(config, dict) or type(config.get("max_calls")) is not int
            or config.get("sampling") not in ("adaptive", "dense", "action")
            or config["max_calls"] < 1 or not config.get("profile")
            or not (recipe.get("analysis_brief") or "").strip() or recipe.get("outfits")
            or recipe["review_mode"] != "none" or recipe.get("photos", "off") != "off"
            ):
        raise ValueError("Vision requires a topic, profile and positive budget on a video-only job.")
    from .vision_provider import check_profile
    from .vision_select import validate_rules, topic_constraints
    validate_rules(config.get("rules", {}))
    topic_constraints(recipe["analysis_brief"], config.get("rules", {}))
    profile = check_profile(config["profile"])
    fingerprint = digest(profile.to_dict())
    if config.get("fingerprint") != fingerprint:
        raise ValueError("Vision profile changed. Start a new job.")
    return profile


def start(args):
    media = Path.home() / "Movies" / "video-composer"
    requested = (args.source or media / "current-source").expanduser()
    source = read_source(lambda: requested.resolve(strict=True))
    root = (args.work or fresh(media, "trip")).expanduser().resolve()
    source_identity = read_source(lambda: check_root(source, root))
    if not 60 <= args.seconds <= 300:
        raise ValueError("Duration must be between 60 and 300 seconds.")
    if args.setup_seconds is not None and not 0 <= args.setup_seconds < 86400 * 365:
        raise ValueError("Expected elapsed setup time in seconds.")
    specs = _outfit_specs(args.outfit, args.outfit_sample, args.outfit_day)
    if args.review_mode == "codex" and not (args.review_approval and args.review_codex_home):
        raise ValueError("Codex review needs explicit approval and a dedicated home.")
    if args.selection != "vision" and args.analysis_brief and not specs and args.review_mode == "none":
        raise ValueError("Local text filtering requires an outfit. Omit the brief for a general cut.")
    recipe = dict(
        schema_version=1,
        source=str(source),
        source_identity=source_identity,
        seconds=args.seconds,
        analysis_brief=args.analysis_brief,
        outfits=[s.to_dict() for s in specs],
        review_mode=args.review_mode,
        setup_seconds=args.setup_seconds,
    )
    if specs or args.review_mode != "none":
        if args.group or args.photos or args.selection:
            raise ValueError("Grouping, JPEGs and picture screening require a general local cut.")
    else:
        recipe.update(group=args.group or "auto", photos=args.photos or "off",
                      selection=args.selection or "quality")
    if args.keep:
        if specs or args.review_mode != "none":
            raise ValueError("--keep is for general local cuts without outfit or external review filters.")
        data = read(args.keep.expanduser().resolve(strict=True))
        parse_moments(data)
        recipe["moments"] = data["moments"]
    if args.selection == "vision":
        recipe["vision"] = dict(profile=str(args.vision_profile.expanduser().resolve())
                                if args.vision_profile else None, max_calls=args.vision_max_calls,
                                rules=json.loads(args.vision_rules.read_text()) if args.vision_rules else {},
                                sampling=args.vision_sampling or "adaptive",
                                reuse=str(args.vision_reuse.expanduser().resolve(strict=True))
                                if args.vision_reuse else None)
        if args.vision_profile:
            from .vision_provider import check_profile
            recipe["vision"]["fingerprint"] = digest(check_profile(args.vision_profile).to_dict())
    elif args.vision_rules or args.vision_reuse or args.vision_sampling or args.vision_profile or args.vision_max_calls is not None or args.prepare_vision or args.vision_approval:
        raise ValueError("Choose --selection vision for model settings.")
    _vision_profile(recipe)
    if read_source(lambda: check_root(source, root)) != source_identity:
        raise ValueError("Archive changed before trip creation.")
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    recipe["work_identity"] = identity(root.lstat())
    with _locked(root) as directory, locked_work(root, directory):
        if read_source(lambda: check_root(source, root)) != source_identity:
            raise ValueError("Archive changed during trip creation.")
        _check_work(root, directory, recipe["work_identity"])
        if args.selection == "vision":
            from .vision_cache import Budget
            recipe["vision"]["budget"] = Budget.create(root, args.vision_max_calls)
        pipeline.write_json_atomic(root / "trip.json", recipe)
    return root


def execute(root, *, index_only=False, review_home=None, approval=None, review_runner=None, summary=False,
            prepare_vision=False, vision_approval=None):
    root = root.expanduser().resolve(strict=True)
    with _job(root) as (recipe, guard):
        source = guard.source
        cache = TripCache(root, guard=guard)
        cache.vision = recipe.get("vision")
        begin = time.monotonic()
        try:
            attempt = fresh(root, "attempt")
        except ValueError:
            # A verified export may still be delivered without allocating a folder.
            attempt = None
        path = root / "run-report.json"
        previous = read(path)
        checkpoint = root / "verified-export.json"
        stage = "checkpoint"
        unverified = bool(previous.get("unverified_export"))
        prior_stage = previous.get("stage", previous.get("status"))
        interrupted = previous.get("previous_interruption")
        if previous.get("in_progress") or previous.get("status") in {
            "indexing", "preparing", "assembling", "selecting", "vision", "project_saved",
            "exporting", "verifying", "interrupted",
        }:
            unverified |= prior_stage in {"exporting", "verifying", "publishing"}
            interrupted = dict(stage=prior_stage, attempt=previous.get("attempt"),
                               unverified_export=unverified)
        settings = {k: v for k, v in recipe.items() if k not in ("source_identity", "work_identity")}
        input_digest = digest(settings)
        command = _resume_command(root, summary, review_home, approval, vision_approval,
                                  index_only=index_only, prepare_vision=prepare_vision)
        if summary:
            print(f"Trip job: {root.name}", file=sys.stderr, flush=True)
        else:
            print("To resume, run " + command, file=sys.stderr, flush=True)

        def record(status, *, interim=False, **extra):
            elapsed = round(time.monotonic() - begin, 3)
            processing = cache.processing()
            counts = {**cache.counts, **{key: len(rows) for key, rows in processing.items()}}
            report = dict(
                schema_version=1,
                status=status,
                stage=status if status in {"verified", "indexed", "prepared"} else stage,
                reason=extra.pop("reason", None),
                in_progress=interim,
                attempt=str(attempt) if attempt else None,
                attempt_number=int(attempt.name.split("-")[-1]) if attempt else None,
                previous_interruption=interrupted,
                unverified_export=unverified and status != "verified",
                target_frames=extra.pop("target_frames", recipe["seconds"] * FPS),
                available_frames=extra.pop("available_frames", None),
                missing_frames=extra.pop("missing_frames", None),
                resume=extra.pop("resume", command),
                setup_seconds=recipe.get("setup_seconds"),
                input_digest=input_digest,
                processing_seconds=elapsed,
                client_peak_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (
                    1 if sys.platform == "darwin" else 1024
                ),
                cumulative_processing_seconds=round(
                    previous.get("cumulative_processing_seconds", 0) + elapsed, 3
                ),
                counts=counts,
                processing=processing,
                inventory_complete=cache.inventory_complete,
                **cache.details,
                **extra,
            )
            # The index already holds the inventory. Avoid copying it into
            # every progress update, but keep the final report compatible.
            if not interim:
                report["files"] = cache.items
            pipeline.write_json_atomic(path, report)
            return report

        def progress(status):
            nonlocal stage, unverified
            # Keep the operation that failed until the terminal report is durable.
            if status in {"verified", "failed", "interrupted", "review_failed", "no_matches",
                          "insufficient_allowed_material"}:
                return
            stage = status
            unverified |= stage in {"exporting", "verifying", "publishing"}
            record(status, interim=True)

        try:
            saved = _export_checkpoint(checkpoint, previous)
            progress("approval")
            if recipe["review_mode"] == "codex" and not index_only and not (review_home and approval):
                raise ValueError("Resume requires explicit --review-codex-home and --review-approval.")
            progress("settings")
            profile = _vision_profile(recipe)
            cache.vision_profile = profile
            if (prepare_vision or vision_approval) and not cache.vision:
                raise ValueError("Vision mode required.")
            cache.group = recipe.get("group")
            cache.photo_mode = recipe.get("photos", "off")
            cache.quality = recipe.get("selection") == "quality"
            cache.target = recipe["seconds"] * FPS
            if (cache.group or cache.quality or cache.photo_mode != "off") and (
                recipe.get("outfits") or recipe["review_mode"] != "none"
            ):
                raise ValueError("Trip selection options conflict with review or outfit filters.")
            if "moments" in recipe:
                if recipe.get("outfits") or recipe["review_mode"] != "none":
                    raise ValueError("Protected moments require a general local cut.")
                cache.moments = parse_moments(recipe)
            progress("indexing")
            guard.check_root()
            request = pipeline.ComposeRequest(
                source,
                attempt or root,
                recipe["seconds"],
                analysis_brief=recipe.get("analysis_brief"),
                outfit_specs=guard.read_source(lambda: tuple(
                    OutfitSpec.from_dict(s) for s in recipe["outfits"])) if recipe.get("outfits") else (),
                review_mode=recipe["review_mode"],
                review_approval=approval,
                review_codex_home=review_home,
                review_runner=review_runner,
                progress=progress,
            )
            samples = []
            for spec in request.outfit_specs:
                if spec.sample_path:
                    samples.append(guard.read_source(lambda: hash_file(spec.sample_path)))
                    sidecar = Path(str(spec.sample_path) + ".json")
                    samples.append(guard.read_source(lambda: hash_file(sidecar) if sidecar.exists() else None))
            input_digest = digest([settings, samples])
            progress("indexing")
            probe = Path(request.ffprobe_path)
            if not probe.is_absolute() or not probe.is_file() or not os.access(probe, os.X_OK):
                raise ValueError("Set VC_FFPROBE to an absolute executable path. Run scripts/doctor.")
            catalog = cache.index(source, request.ffprobe_path)
            if cache.vision:
                cache.details["vision"] = dict(analysis_status="skipped", probe_calls=0, vision_calls=0,
                                               accepted_frames=0, sent_frames=0, bytes_sent=0, probe_bytes=0, vision_bytes=0,
                                               cached_frames=0, retries=0)
            if cache.photos:
                input_digest = digest([input_digest, [s.to_dict() for s in cache.photos]])
            target = request.duration_seconds * FPS
            if cache.moments:
                protected = protected_windows(catalog, cache.moments)
                if sum(b - a for a, b in protected) > target:
                    raise ValueError("Protected moments exceed the target duration.")
            for spec in request.outfit_specs:
                if spec.day_key and sum(s.path.name == spec.day_key for s in catalog) > 1:
                    raise ValueError("Ambiguous filename for a day override. Use a capture date.")
            if index_only:
                prepare = prepare_vision or (profile and profile.scope == "lan" and not vision_approval
                                              and not cache.vision.get("reuse"))
                next_command = _resume_command(root, summary, review_home, approval, vision_approval,
                                               prepare_vision=prepare)
                if not summary:
                    action = "prepare thumbnails" if prepare else "start full processing"
                    print(f"To {action}, run {next_command}", file=sys.stderr)
                return record("indexed", catalog_digest=cache.catalog_digest, resume=next_command)
            if saved:
                stage = "checkpoint"
                _attempt_folder(root, saved["attempt"])
                if any(not re.fullmatch("[0-9a-f]{64}", saved[k]) for k in ("input_digest", "catalog_digest")):
                    raise ValueError("Invalid verified-export.json digests.")
            if cache.vision:
                progress("vision_settings")
                from .vision_provider import check_grant, stage_manifest
                from .vision import plan_batches
                rules = cache.vision.get("rules", {})
                for rule in rules.get("exclude", []):
                    if not any(s.sha256 == rule["sha256"] for s in catalog):
                        raise ValueError("Unknown source in exclusion list.")
                from .vision_cache import vision_digest
                input_digest = digest([input_digest, vision_digest(profile, request.ffmpeg_path, cache.vision)])
                if prepare_vision:
                    from .vision_provider import grant_path
                    progress("preparing_vision")
                    if profile.scope != "lan":
                        raise ValueError("Preparation requires a LAN profile.")
                    batches = guard.read_source(lambda: plan_batches(
                        catalog, cache.vision.get("sampling", "adaptive"), allowed=True, rules=rules))
                    manifest = stage_manifest(root, profile, recipe, batches, request.ffmpeg_path, guard=guard)
                    next_command = _resume_command(root, summary, review_home, approval, grant_path(root, manifest))
                    if not summary:
                        print(f"Review {profile.origin} {profile.model} | {len(manifest['images'])} JPEGs | "
                              f"{manifest['bytes']} bytes | digest {digest(manifest)} | recognizable people "
                              "and places. HTTP is unencrypted. Only approve a trusted local backend.",
                              file=sys.stderr)
                        print(f"Only after approval, run {next_command}", file=sys.stderr)
                    return record("prepared", catalog_digest=cache.catalog_digest, resume=next_command)
            available = sum(s.duration_frames for s in (*catalog, *cache.photos))
            if available < target:
                raise InsufficientMaterial(available, target)
            cache.input_digest = input_digest
            # A completed edit belongs to the user. Repeating resume must neither
            # overwrite it nor silently recreate it after a manual OpenShot save.
            if (
                saved.get("input_digest") == input_digest
                and saved.get("catalog_digest") == cache.catalog_digest
            ):
                progress("checking_export")
                if cache.vision:
                    cache.details["vision"]["analysis_status"] = "reused_export"
                attempt = _attempt_folder(root, saved["attempt"])
                return record("verified", catalog_digest=cache.catalog_digest, reused_export=True,
                              **_verify_saved_attempt(cache, attempt, saved=saved))
            if cache.vision and profile.scope == "lan":
                progress("approval")
                cache.approved = None
                manifest = read(root / "vision-manifest.json")
                cache.manifest_digest = digest(manifest)
                if vision_approval or not cache.vision.get("reuse"):
                    # Only a grant for this job may permit new requests.
                    def approved(batch):
                        return check_grant(root, vision_approval, profile, manifest, recipe,
                                           [f"{batch.source.sha256}:{n}" for n in batch.samples])
                    check_grant(root, vision_approval, profile, manifest, recipe)
                    cache.approved = approved
            progress("checking_export")
            _confirm_previous_export(root, request, previous)
            recovered = _recover_publication(cache, request)

            def preflight():
                check = run_preflight(
                    source, attempt, request.duration_seconds, None,
                    ToolPaths(request.openshot_path, request.ffmpeg_path, request.ffprobe_path),
                )
                if not check.ok:
                    raise ValueError(" ".join(f.message for f in check.findings))

            report = None
            if recovered:
                attempt, cut = recovered
            else:
                if attempt is None:
                    raise ValueError("No unused attempt name")
                for retry in (False, True):
                    progress("preflight")
                    guard.read_source(preflight)
                    progress("assembling")
                    try:
                        report = pipeline.compose(request, archive=cache)
                        break
                    except pipeline.ExportInterrupted:
                        if retry:
                            raise
                        pipeline._check_archive_before_publish(cache)
                        _confirm_previous_export(root, request)
                        interrupted = dict(stage=stage, attempt=str(attempt), unverified_export=True)
                        attempt = fresh(root, "attempt")
                        request = replace(request, work_dir=attempt)
                cut = getattr(cache, "selected_cut", None)
            progress("publishing")
            result = _verify_saved_attempt(cache, attempt, expected=report, cut=cut)
            return record(
                "verified",
                catalog_digest=cache.catalog_digest,
                **result,
                reused_export=bool(recovered),
            )
        except pipeline.ExportInterrupted as exc:
            exc.trip_report = record("interrupted", reason="archive_unavailable")
            raise
        except KeyboardInterrupt as exc:
            exc.trip_report = record("interrupted", reason="interrupted")
            raise
        except InsufficientMaterial as exc:
            details = exc.to_dict()
            advice = "Add eligible footage before resuming."
            if exc.suggested_duration_seconds is not None:
                advice += f" For a shorter film, start a new job with --seconds {exc.suggested_duration_seconds}."
            details["advice"] = advice
            exc.trip_report = record("insufficient_material", reason="insufficient_material", **details)
            raise
        except pipeline.SelectionUnavailable as exc:
            result = exc.result
            frames = {}
            if result.shortfall:
                frames = dict(available_frames=result.shortfall.available_frames,
                              missing_frames=result.shortfall.missing_frames)
            elif result.status == "no_matches":
                frames = dict(available_frames=0, missing_frames=cache.target)
            exc.trip_report = record(result.status, reason=result.status, **frames)
            raise
        except Exception as exc:
            from .vision_provider import VisionError
            job = read(attempt / "job.json") if attempt else {}
            state = "failed"
            reason = _safe_reason(exc)
            if isinstance(exc, VisionError):
                state = "vision_failed"
            elif job.get("status") == "review_failed":
                state = "review_failed"
                reason = _safe_reason(job.get("reason", state))
            if isinstance(exc, pipeline.UnconfirmedExport) or job.get("stage") == "export_unconfirmed":
                stage = reason = "export_unconfirmed"
                unverified = True
            elif stage == "approval" and reason == "failed":
                reason = "approval_required"
            elif stage == "checkpoint":
                # Keep the previous success even when migration cannot finish.
                if previous.get("status") == "verified":
                    pipeline.write_json_atomic(root / "last-verified-run.json", previous)
                reason = "invalid_checkpoint"
            cleanup = reason == "export_unconfirmed"
            exc.trip_report = record(state, error=str(exc), reason=reason, cleanup_required=cleanup,
                                     **({"remediation": pipeline.UnconfirmedExport.trip_guidance} if cleanup else {}))
            raise


def brief_report(root, report):
    """Allowlist the fields needed to drive a local job from a terminal agent."""
    indexed = [row for row in report["files"] if row["status"] == "indexed"]
    photos = [row for row in report["files"] if row["status"] == "photo"]
    result = {
        "status": report["status"],
        "job": root.name,
        "indexed": len(indexed),
        "skipped": len(report["files"]) - len(indexed) - len(photos),
        "available_frames": sum(row["duration_frames"] for row in indexed + photos),
        "fps": FPS,
    }
    if "vision" in report:
        result["selection"] = "vision"
        for key in ("analysis_status", "vision_calls", "probe_calls", "bytes_sent", "sent_frames",
                    "accepted_frames", "cached_frames", "retries", "base_batches", "refined_batches",
                    "denied_batches", "probe_bytes", "vision_bytes"):
            if key in report["vision"]:
                result[key] = report["vision"][key]
    if photos:
        result["photos"] = len(photos)
    disabled = sum(row.get("reason") == "photo_disabled" for row in report["files"])
    if disabled:
        result["photos_disabled"] = disabled
    if "groups" in report:
        result.update(groups=report["groups"], check_clock=report["check_clock"])
    if report["status"] == "verified":
        for key in ("adjusted_windows", "flagged_windows", "photos_used"):
            if key in report:
                result[key] = report[key]
        if report.get("edit"):
            result["edit"] = report["edit"]
        for key in ("dark_intervals", "still_intervals"):
            if report.get(key):
                result[key] = len(report[key])
        result.update(
            attempt=Path(report["attempt"]).name,
            actual_frames=report["actual_frames"],
            reused_export=report["reused_export"],
        )
    return result


@contextmanager
def _summary_output(enabled):
    """Keep diagnostics from native children off both public descriptors."""
    if not enabled:
        yield
        return
    sys.stdout.flush()
    sys.stderr.flush()
    with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
        original = (os.dup(1), os.dup(2))
        try:
            os.dup2(sink.fileno(), 1)
            os.dup2(sink.fileno(), 2)
            yield
        finally:
            for target, saved in enumerate(original, 1):
                os.dup2(saved, target)
                os.close(saved)


def _failure_summary(root, report):
    state = report.get("status")
    if state not in {"interrupted", "review_failed", "vision_failed", "no_matches",
                     "insufficient_allowed_material", "insufficient_material"}:
        state = "failed"
    result = dict(status=state, reason=_safe_reason(report.get("reason")), job=root.name,
                  resume="See resume in the local run-report.json.")
    for key in ("available_frames", "missing_frames"):
        value = report.get(key)
        result[key] = value if type(value) is int and value >= 0 else None
    result["unverified_export"] = report.get("unverified_export") is True
    result["cleanup_required"] = report.get("cleanup_required") is True
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, help="default ~/Movies/video-composer/current-source")
    parser.add_argument("--work", type=Path, help="new trip folder")
    parser.add_argument("--resume", type=Path, help="trip folder with a saved recipe")
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--setup-seconds", type=float)
    parser.add_argument("--analysis-brief")
    parser.add_argument("--prepare-vision", action="store_true")
    parser.add_argument("--vision-approval", type=Path)
    parser.add_argument("--vision-profile", type=Path)
    parser.add_argument("--vision-rules", type=Path)
    parser.add_argument("--vision-sampling", choices=("adaptive", "dense", "action"),
                        help="action samples twice a second and refines motion peaks and open edges")
    parser.add_argument("--vision-reuse", type=Path)
    parser.add_argument("--vision-max-calls", type=int)
    parser.add_argument("--outfit", action="append", default=[])
    parser.add_argument("--outfit-sample", action="append", default=[])
    parser.add_argument("--outfit-day", action="append", default=[])
    parser.add_argument("--index-only", action="store_true")
    parser.add_argument("--selection", choices=("quality", "time", "vision"), help="screen local shots or sample by time only")
    parser.add_argument("--photos", choices=("still", "motion", "off"), help="include local JPEG photos (default off)")
    parser.add_argument("--group", help="auto (default), a numbered date group or all")
    parser.add_argument("--summary", action="store_true", help="print job names and counts without the source inventory")
    parser.add_argument("--keep", type=Path, help="JSON file of confirmed source ranges to include intact")
    parser.add_argument("--review-mode", choices=("codex", "none"), default="none")
    parser.add_argument("--review-approval", type=Path)
    parser.add_argument("--review-codex-home", type=Path)
    annotations.add_options(parser)
    soundtrack.add_options(parser)
    args = parser.parse_args(argv)
    try:
        annotations.check_options(args)
        soundtrack.check_options(args)
        if (args.annotations != "off" or args.music) and (args.index_only or args.prepare_vision):
            parser.error("Annotations and soundtracks require an exported film.")
        if args.resume and (
            args.source
            or args.vision_rules or args.vision_sampling or args.vision_reuse
            or args.vision_profile
            or args.vision_max_calls is not None
            or args.work
            or args.analysis_brief
            or args.keep
            or args.selection
            or args.photos
            or args.group
            or args.outfit
            or args.outfit_day
            or args.outfit_sample
            or args.setup_seconds is not None
            or args.seconds != 60
            or args.review_mode != "none"
        ):
            parser.error("Resume reads saved settings. Use a new job to change the selection.")
        with _summary_output(args.summary):
            root = args.resume or start(args)
            report = execute(
                root,
                index_only=args.index_only,
                review_home=args.review_codex_home,
                approval=args.review_approval,
                summary=args.summary,
                prepare_vision=args.prepare_vision, vision_approval=args.vision_approval,
            )
            # Annotation requests are an explicit delivery pass, never part of the
            # pinned selection or an implicit model call on the next resume.
            if args.annotations != "off" and report["status"] == "verified":
                movie = Path(report["mp4_path"])
                annotation_folder = fresh(movie.parent, "annotations")
                report["annotations"] = annotations.deliver(args, movie, annotation_folder / "annotated.mp4")
            if args.music and report["status"] == "verified":
                movie = Path(report.get("annotations", report)["mp4_path"])
                sound_folder = fresh(movie.parent, "soundtrack")
                report["soundtrack"] = soundtrack.deliver(args, movie, sound_folder, cues=report.get("annotations"))
        if args.summary:
            brief = brief_report(root, report)
            if "annotations" in report:
                brief["annotations"] = {"folder": annotation_folder.name, "cues": report["annotations"]["cues"]}
            if "soundtrack" in report:
                music = report["soundtrack"]
                brief["soundtrack"] = {
                    "folder": sound_folder.name, "status": music["status"], "previews": music.get("previews", 0),
                }
            print(json.dumps(brief))
            return 0
        print(json.dumps(report, ensure_ascii=False, indent=2))
        if report["status"] == "verified":
            watch = report.get("annotations", report)
            print("open " + shlex.quote(report.get("soundtrack", {}).get("output", watch["mp4_path"])), file=sys.stderr)
            print(
                'open -na "OpenShot Video Editor" --args ' + shlex.quote(report["osp_path"]), file=sys.stderr
            )
        return 0
    except (KeyboardInterrupt, OSError, KeyError, ValueError, TypeError, RuntimeError,
            subprocess.SubprocessError) as exc:
        failure = getattr(exc, "trip_report", None)
        if args.summary:
            if failure:
                print(json.dumps(_failure_summary(root, failure)))
            else:
                print("Trip failed. Check scripts/doctor and the local run-report.json if present.", file=sys.stderr)
        elif failure:
            reason = failure["reason"]
            if reason == "export_unconfirmed":
                detail = pipeline.UnconfirmedExport.trip_guidance
            elif reason == "insufficient_material" and isinstance(exc, InsufficientMaterial):
                detail = (f"Available {exc.available_frames} of {exc.target_frames} frames. "
                          f"Missing {exc.missing_frames} frames. {failure['advice']}")
            else:
                detail = str(exc)
            print(f"Trip stopped ({reason}). {detail}", file=sys.stderr)
            print(failure["resume"], file=sys.stderr)
        else:
            print(f"Trip failed. {exc}", file=sys.stderr)
        return 130 if isinstance(exc, KeyboardInterrupt) else 1
