"""Local trip jobs. Each export attempt gets a new folder, including after failure."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import resource
import shlex
import subprocess
import sys
import time

from . import annotations, pipeline, soundtrack
from .archive import TripCache, read, digest
from .cli import _outfit_specs
from .model import InsufficientMaterial, FPS
from .moments import parse_moments, protected_windows
from .outfits import OutfitSpec
from .preflight import run_preflight, ToolPaths
from .verify import verify_freshness, hash_file


def fresh(root, stem):
    for n in range(1, 100000):
        path = root / f"{stem}-{n:03d}"
        if not os.path.lexists(path):
            return path
    raise ValueError("No unused attempt name")


def disjoint(source, root):
    if not source.is_dir() or source == root or root in source.parents or source in root.parents:
        raise ValueError("Choose readable sources and a separate output directory.")


def _export_checkpoint(path, previous):
    """Preserve the last successful attempt before replacing a legacy run report."""
    if os.path.lexists(path):
        saved = read(path)
        if saved.get("schema_version") != 1 or not all(
            isinstance(saved.get(k), str) and saved[k] for k in ("attempt", "input_digest", "catalog_digest")
        ):
            raise ValueError("Invalid verified-export.json. Keep this job and start a separate one.")
        return saved
    if previous.get("status") == "verified" and previous.get("catalog_digest"):
        saved = {k: previous[k] for k in ("schema_version", "attempt", "input_digest", "catalog_digest")}
        pipeline.write_json_atomic(path, saved)
        return saved
    return {}


def latest_version(attempt, original):
    """The edit report is written last, after verification, even for older jobs."""
    candidates = []
    for folder in attempt.glob("edit-*"):
        if not re.fullmatch(r"edit-[0-9]+", folder.name) or folder.is_symlink():
            continue
        path = folder / "report.json"
        if not os.path.lexists(path):
            continue  # Interrupted edit, never published.
        changes = read(folder / "changes.json")
        if changes.get("output") != str(folder / "film.osp"):
            raise ValueError("Invalid saved edit. Inspect the saved project before resuming.")
        source = Path(changes.get("source", ""))
        if source != attempt / "first-film.osp" and not (
            source.parent.parent == attempt and re.fullmatch(r"edit-[0-9]+", source.parent.name)
            and source.name == "film.osp"
        ):
            continue  # Separate OpenShot project saved next to this attempt.
        report = read(path)
        if report.get("status") != "verified" or type(report.get("verified_at_ns")) is not int:
            raise ValueError("Damaged edit report. Inspect the saved edits before resuming.")
        candidates.append((report["verified_at_ns"], folder, report))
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
    source = (args.source or media / "current-source").expanduser().resolve(strict=True)
    root = (args.work or fresh(media, "trip")).expanduser().resolve()
    disjoint(source, root)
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
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    pipeline.write_json_atomic(root / "trip.json", recipe)
    return root


def execute(root, *, index_only=False, review_home=None, approval=None, review_runner=None, summary=False,
            prepare_vision=False, vision_approval=None):
    root = root.expanduser().resolve(strict=True)
    recipe = read(root / "trip.json")
    if recipe.get("schema_version") != 1:
        raise ValueError("Missing or unsupported trip.json")
    source = Path(recipe["source"]).resolve(strict=True)
    disjoint(source, root)
    if recipe["review_mode"] == "codex" and not index_only and not (review_home and approval):
        raise ValueError("Resume requires explicit --review-codex-home and --review-approval.")
    descriptor = os.open(root / "trip.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "r+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("Trip job already running.") from exc
        cache = TripCache(root)
        # Use one frozen profile for the job, from receipt validation to the last request.
        profile = _vision_profile(recipe)
        cache.vision_profile = profile
        cache.vision = recipe.get("vision")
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
        begin = time.monotonic()
        attempt = fresh(root, "attempt")
        path = root / "run-report.json"
        previous = read(path)
        checkpoint = root / "verified-export.json"
        saved = _export_checkpoint(checkpoint, previous)
        input_digest = digest(recipe)
        resume = ["scripts/trip", "--resume", str(root)]
        if summary:
            resume.append("--summary")
        if recipe["review_mode"] == "codex" and review_home and approval:
            resume += ["--review-codex-home", str(review_home), "--review-approval", str(approval)]
        command = shlex.join(resume)
        if summary:
            print(f"Trip job: {root.name}", file=sys.stderr, flush=True)
        else:
            print("Для продолжения выполните " + command, file=sys.stderr, flush=True)

        def record(status, *, interim=False, **extra):
            elapsed = round(time.monotonic() - begin, 3)
            report = dict(
                schema_version=1,
                status=status,
                attempt=str(attempt),
                resume=command,
                setup_seconds=recipe.get("setup_seconds"),
                input_digest=input_digest,
                processing_seconds=elapsed,
                client_peak_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (
                    1 if sys.platform == "darwin" else 1024
                ),
                cumulative_processing_seconds=round(
                    previous.get("cumulative_processing_seconds", 0) + elapsed, 3
                ),
                counts=cache.counts,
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
            # Only announce success once the export checkpoint is durable.
            if status != "verified":
                record(status, interim=True)

        try:
            progress("indexing")
            request = pipeline.ComposeRequest(
                source,
                attempt,
                recipe["seconds"],
                analysis_brief=recipe.get("analysis_brief"),
                outfit_specs=tuple(OutfitSpec.from_dict(s) for s in recipe.get("outfits", [])),
                review_mode=recipe["review_mode"],
                review_approval=approval,
                review_codex_home=review_home,
                review_runner=review_runner,
                progress=progress,
            )
            samples = []
            for spec in request.outfit_specs:
                if spec.sample_path:
                    samples.append(hash_file(spec.sample_path))
                    sidecar = Path(str(spec.sample_path) + ".json")
                    samples.append(hash_file(sidecar) if sidecar.exists() else None)
            input_digest = digest([recipe, samples])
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
                return record("indexed", catalog_digest=cache.catalog_digest)
            if cache.vision:
                from .vision_provider import check_grant, stage_manifest
                from .vision import plan_batches
                rules = cache.vision.get("rules", {})
                for rule in rules.get("exclude", []):
                    if not any(s.sha256 == rule["sha256"] for s in catalog):
                        raise ValueError("Unknown source in exclusion list.")
                from .vision_cache import vision_digest
                input_digest = digest([input_digest, vision_digest(profile, request.ffmpeg_path, cache.vision)])
                if prepare_vision:
                    if profile.scope != "lan":
                        raise ValueError("Preparation requires a LAN profile.")
                    batches = plan_batches(catalog, cache.vision.get("sampling", "adaptive"), allowed=True, rules=cache.vision.get("rules"))
                    manifest = stage_manifest(root, profile, recipe, batches, request.ffmpeg_path)
                    if not summary:
                        print(f"Review {profile.origin} {profile.model} | {len(manifest['images'])} JPEGs | "
                              f"{manifest['bytes']} bytes | digest {digest(manifest)} | recognizable people "
                              "and places. HTTP is unencrypted. Only approve a trusted local backend.",
                              file=sys.stderr)
                    return record("prepared", catalog_digest=cache.catalog_digest)
            available = sum(s.duration_frames for s in (*catalog, *cache.photos))
            if available < target:
                raise InsufficientMaterial(available, target)
            # A completed edit belongs to the user. Repeating resume must neither
            # overwrite it nor silently recreate it after a manual OpenShot save.
            if (
                saved.get("input_digest") == input_digest
                and saved.get("catalog_digest") == cache.catalog_digest
            ):
                if cache.vision:
                    cache.details["vision"]["analysis_status"] = "reused_export"
                prior = Path(saved["attempt"])
                if prior.parent != root or prior.is_symlink() or not prior.name.startswith("attempt-"):
                    raise ValueError("Invalid saved export folder.")
                verified = read(prior / "report.json")
                verify_freshness(prior / "first-film.osp", prior / "first-film.mp4", verified)
                if verified.get("actual_frames") != target:
                    raise ValueError("Saved export does not match the requested duration.")
                for photo in verified.get("photo_clips", []):
                    clip = Path(photo["path"])
                    if (clip.parent != prior / "photos" or clip.parent.is_symlink() or clip.is_symlink()
                            or hash_file(clip) != photo["sha256"]):
                        raise ValueError("A saved photo clip changed. Keep this project and start a new trip.")
                latest = latest_version(prior, verified)
                attempt = prior
                version = {}
                if latest is not verified:
                    version = dict(edit=Path(latest["osp_path"]).parent.name, original=delivery(verified))
                return record(
                    "verified",
                    catalog_digest=cache.catalog_digest,
                    reused_export=True,
                    **version,
                    **delivery(latest),
                )
            if cache.vision and profile.scope == "lan":
                cache.approved = None
                if vision_approval or not cache.vision.get("reuse"):
                    # Only a grant for this job may permit new requests.
                    manifest = read(root/"vision-manifest.json")
                    def approved(batch):
                        return check_grant(root, vision_approval, profile, manifest, recipe,
                                           [f"{batch.source.sha256}:{n}" for n in batch.samples])
                    check_grant(root, vision_approval, profile, manifest, recipe)
                    cache.approved = approved
            check = run_preflight(
                source,
                attempt,
                request.duration_seconds,
                None,
                ToolPaths(request.openshot_path, request.ffmpeg_path, request.ffprobe_path),
            )
            if not check.ok:
                raise ValueError(" ".join(f.message for f in check.findings))
            progress("assembling")
            report = pipeline.compose(request, archive=cache)
            pipeline.write_json_atomic(
                checkpoint,
                dict(
                    schema_version=1,
                    attempt=str(attempt),
                    input_digest=input_digest,
                    catalog_digest=cache.catalog_digest,
                ),
            )
            return record(
                "verified",
                catalog_digest=cache.catalog_digest,
                **delivery(report),
                reused_export=False,
            )
        except KeyboardInterrupt:
            record("interrupted")
            raise
        except InsufficientMaterial as exc:
            record("insufficient_material", **exc.to_dict())
            raise
        except Exception as exc:
            job = read(attempt / "job.json")
            state = job.get("status", "failed")
            if cache.vision:
                from .vision_provider import VisionError
                if isinstance(exc, VisionError):
                    record("vision_failed", error=str(exc))
                    raise
            record(
                state
                if state in {"review_failed", "insufficient_allowed_material", "no_matches"}
                else "failed",
                error=str(exc),
                stage=job.get("stage"),
                available_frames=job.get("available_frames"),
                missing_frames=job.get("missing_frames"),
                unverified_export=(attempt / "first-film.mp4").exists(),
            )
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
    except KeyboardInterrupt:
        return 130
    except (OSError, KeyError, ValueError, TypeError, RuntimeError, subprocess.SubprocessError) as exc:
        if args.summary:
            from .vision_provider import VisionError
            if isinstance(exc, VisionError):
                print(json.dumps({"status": "vision_failed", "reason": str(exc)}))
            elif isinstance(exc, InsufficientMaterial):
                print(json.dumps({"status": "insufficient_material", "missing_frames": exc.missing_frames}))
            else:
                print("Trip failed. Check scripts/doctor and the local run-report.json if present.", file=sys.stderr)
            return 1
        print(f"Обработка остановлена. {exc}", file=sys.stderr)
        return 1
