"""Command line entry point for local Video Composer jobs."""

from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
import shutil
import tempfile
import subprocess
import sys

from . import annotations, soundtrack
from .finish import finish
from .pipeline import ComposeRequest, SelectionUnavailable, WorkConflict, WorkUnavailable, compose
from .outfits import OutfitSpec
from .review import (
    ReviewApproval, ReviewFailure, isolation_profile_digest, read_codex_version,
    validate_review_approval, validate_review_home, write_review_approval,
)
from .verify import VerificationError
from .preflight import (
    DEFAULT_FFMPEG,
    DEFAULT_FFPROBE,
    DEFAULT_OPENSHOT,
    ToolPaths,
    output_conflict,
    run_preflight,
    work_boundary_finding,
)


EXIT_USAGE = 2
EXIT_PREFLIGHT = 3
EXIT_MATERIAL = 4
EXIT_OPENSHOT = 5
EXIT_VERIFY = 6


def _duration_seconds(value: str) -> int:
    try:
        duration = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("--duration-seconds must be an integer from 60 through 300") from error
    if not 60 <= duration <= 300:
        raise argparse.ArgumentTypeError("--duration-seconds must be an integer from 60 through 300")
    return duration


def _outfit_specs(words: list[str], samples: list[str], days: list[str]) -> tuple[OutfitSpec, ...]:
    """Parse explicit, local-only wardrobe inputs before preflight creates work."""
    values: dict[tuple[str | None, str], dict[str, object]] = {}
    def entry(day_key: str | None, label: str) -> dict[str, object]:
        if not re.fullmatch(r"[\w-]{1,40}",label) or label.casefold()=="participant_unknown":
            raise ValueError("outfit label must be one non-empty word")
        return values.setdefault((day_key, label), {"description": None, "sample_path": None, "sample_box": None})
    for value in words:
        if value.count("=") != 1:
            raise ValueError("--outfit must be LABEL=DESCRIPTION")
        label, description = value.split("=", 1)
        row = entry(None, label)
        if not description.strip() or row["description"] is not None:
            raise ValueError("outfit description is invalid or repeated")
        row["description"] = description
    for value in days:
        if ":" not in value or value.count("=") != 1:
            raise ValueError("--outfit-day must be DAY:LABEL=DESCRIPTION")
        day_key, rest = value.split(":", 1)
        label, description = rest.split("=", 1)
        row = entry(day_key, label)
        if not day_key.strip() or not description.strip() or row["description"] is not None:
            raise ValueError("day outfit is invalid or repeated")
        row["description"] = description
    for value in samples:
        if value.count("=") != 1:
            raise ValueError("--outfit-sample must be LABEL=/absolute/sample.jpg:x,y,width,height")
        label, target = value.split("=", 1)
        if ":" not in target:
            raise ValueError("--outfit-sample requires an explicit normalized box")
        sample_name, box_text = target.rsplit(":", 1)
        sample = Path(sample_name).expanduser()
        try:
            box = tuple(float(part) for part in box_text.split(","))
        except ValueError as error:
            raise ValueError("outfit sample box must contain four numbers") from error
        if not sample.is_absolute() or sample.is_symlink() or not sample.is_file() or len(box) != 4:
            raise ValueError("outfit sample requires an existing absolute local file and box")
        row = entry(None, label)
        if row["sample_path"] is not None:
            raise ValueError("outfit sample is repeated")
        row["sample_path"], row["sample_box"] = sample, box
    return tuple(OutfitSpec(label, row["description"], row["sample_path"], row["sample_box"], day_key)
                 for (day_key, label), row in sorted(values.items(), key=lambda item: ((item[0][0] or ""), item[0][1])))


def _classify_compose_error(error: Exception) -> int:
    if isinstance(error, VerificationError):
        return EXIT_VERIFY
    if isinstance(error, SelectionUnavailable):
        return EXIT_OPENSHOT if error.result.status == "review_failed" else EXIT_MATERIAL
    if isinstance(error, ReviewFailure):
        return EXIT_OPENSHOT
    message = str(error).lower()
    if any(term in message for term in ("insufficient unique", "source changed", "cannot read source video")):
        return EXIT_MATERIAL
    if "mismatch" in message:
        return EXIT_VERIFY
    return EXIT_OPENSHOT


def _show_progress(stage: str) -> None:
    messages = {
        "preparing": "Reading metadata and checking the selected source files…",
        "project_saved": "OpenShot project saved.",
        "exporting": "Reopening the project and exporting the MP4…",
        "verifying": "Checking cuts, audio, duration and source file integrity…",
        "verified": "Verification passed. Report saved to report.json.",
    }
    if stage in messages:
        print(messages[stage], file=sys.stderr, flush=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="video-composer",
        epilog=(
            "PYTHONPATH=src python3 -B -m video_composer.cli compose --source /absolute/path/to/sources "
            "--work /absolute/path/to/work --duration-seconds 60 "
            "--analysis-brief \"family and mountains\" --review-mode none "
            f'--openshot "{DEFAULT_OPENSHOT}" --ffmpeg "{DEFAULT_FFMPEG}" --ffprobe "{DEFAULT_FFPROBE}"\n'
            "--description stores a local note that is never sent for review."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = parser.add_subparsers(dest="command", required=True)
    approval_parser = commands.add_parser("review-approval", help="save or verify a local approval receipt for external review")
    approval_commands = approval_parser.add_subparsers(dest="approval_command", required=True)
    for name in ("write", "verify"):
        receipt = approval_commands.add_parser(name)
        receipt.add_argument("--approval", "--path", required=True, type=Path)
        receipt.add_argument("--review-codex-home", type=Path)
    write_receipt = approval_commands.choices["write"]
    write_receipt.add_argument("--account-label")
    write_receipt.add_argument("--workspace-label")
    write_receipt.add_argument("--data-controls-checked-at", help="when you checked Data Controls (ISO 8601 with time zone)")
    write_receipt.add_argument("--status", choices=("approved", "rejected"), required=True)
    write_receipt.add_argument("--recognizable-thumbnails-acknowledged", action="store_true")
    finish_parser = commands.add_parser("finish", help="apply a local soundtrack and optional visual cues to an existing cut")
    finish_parser.add_argument("movie", type=Path)
    finish_parser.add_argument("--recipe", type=Path, required=True)
    finish_parser.add_argument("--output", type=Path, required=True)
    finish_parser.add_argument("--ffmpeg", default=DEFAULT_FFMPEG)
    finish_parser.add_argument("--ffprobe", default=DEFAULT_FFPROBE)
    compose_parser = commands.add_parser("compose", help="create a movie and an editable OpenShot project locally")
    compose_parser.add_argument("--source", required=True, type=Path, help="folder of videos (subfolders are ignored)")
    compose_parser.add_argument("--work", required=True, type=Path, help="new output folder separate from the source folder")
    compose_parser.add_argument(
        "--duration-seconds", required=True, type=_duration_seconds, help="movie length in whole seconds from 60 to 300"
    )
    compose_parser.add_argument("--description", help="local project note that does not affect scene selection")
    compose_parser.add_argument("--analysis-brief", help="selection instructions that may be shared during thumbnail review")
    compose_parser.add_argument("--review-mode", choices=("none", "codex"), default="none", help="external thumbnail review (off by default)")
    compose_parser.add_argument("--review-codex-home", type=Path, help="isolated CODEX_HOME for thumbnail review")
    compose_parser.add_argument("--review-approval", type=Path, help="local approval receipt for external review")
    compose_parser.add_argument("--outfit", action="append", default=[], metavar="LABEL=DESCRIPTION", help="local clothing description, never sent for review")
    compose_parser.add_argument("--outfit-sample", action="append", default=[], metavar="LABEL=/absolute/sample.jpg:x,y,width,height", help="local reference image with a required normalized bounding box")
    compose_parser.add_argument("--outfit-day", action="append", default=[], metavar="DAY:LABEL=DESCRIPTION", help="clothing description for a date (YYYY-MM-DD) or exact source filename")
    compose_parser.add_argument("--finish", type=Path, help="optional JSON recipe for a separate finished.mp4")
    annotations.add_options(compose_parser)
    soundtrack.add_options(compose_parser)
    for flag, default in (("--openshot", DEFAULT_OPENSHOT), ("--ffmpeg", DEFAULT_FFMPEG), ("--ffprobe", DEFAULT_FFPROBE)):
        compose_parser.add_argument(flag, default=default, help="absolute path to the executable (default %(default)s)")
    return parser


def _approval_command(args: argparse.Namespace) -> int:
    """Record an explicit decision locally. Verification never sends a prompt."""
    if not args.approval.is_absolute() or args.approval.is_symlink():
        raise ReviewFailure("Use an absolute, non-symlink approval path.")
    writing = args.approval_command == "write"
    if writing and args.status == "rejected":
        receipt = ReviewApproval(1, "rejected")
    else:
        receipt = None if writing else ReviewApproval.from_dict(json.loads(args.approval.read_text(encoding="utf-8")))
        if receipt is None or receipt.status == "approved":
            home = args.review_codex_home or (receipt and receipt.review_codex_home)
            if home is None or not home.is_absolute():
                raise ReviewFailure("An approved receipt requires an absolute dedicated --review-codex-home.")
            home = validate_review_home(home, forbidden_roots=(Path(__file__).resolve().parents[2],))
            executable = shutil.which("codex")
            if not executable:
                raise ReviewFailure("Codex executable unavailable.")
            with tempfile.TemporaryDirectory(prefix="vc-version-") as tmp:
                version = read_codex_version(Path(executable).resolve(), Path(tmp), home)
            if writing:
                receipt = ReviewApproval(
                    1, "approved", args.account_label, args.workspace_label, args.data_controls_checked_at,
                    home, version, isolation_profile_digest(), args.recognizable_thumbnails_acknowledged,
                )
            validate_review_approval(receipt.to_dict(), home, version)
    if writing:
        write_review_approval(args.approval, receipt)
    print(json.dumps({"status": receipt.status}))
    return 0


def _reserve_auto_work(candidate: Path, work: Path, source: Path) -> None:
    """Reserve the wrapper's original name without following a competing link."""
    def resolve(path: Path, *, strict: bool = False) -> Path:
        try:
            return path.resolve(strict=strict)
        except (OSError, RuntimeError) as error:
            raise WorkUnavailable(
                f"Cannot resolve {path}: {error}. Check access and repair any broken or cyclic symbolic link."
            ) from error

    def check_boundary():
        if resolve(source, strict=True) != source:
            raise WorkUnavailable(f"Source path changed: {source}")
        boundary = work_boundary_finding(source, work)
        if boundary:
            raise WorkUnavailable(f"{boundary.message} {boundary.remediation}")

    try:
        if os.path.lexists(candidate):
            raise WorkConflict(f"Output name already taken: {candidate}")
        if resolve(candidate) != work:
            raise WorkUnavailable(f"Output path changed: {candidate}")
        check_boundary()
        try:
            candidate.mkdir(parents=True, exist_ok=False)
        except FileExistsError as error:
            if os.path.lexists(candidate):
                raise WorkConflict(f"Output name already taken: {candidate}") from error
            raise
        if candidate.is_symlink() or resolve(candidate, strict=True) != work:
            raise WorkUnavailable(f"Unsafe output path: {candidate}")
        check_boundary()
    except OSError as error:
        raise WorkUnavailable(f"Cannot create {candidate}: {error}") from error


def main(argv: list[str] | None = None, *, _auto_work: bool = False) -> int:
    parser = build_parser()
    try:
        arguments = parser.parse_args(argv)
    except SystemExit as error:
        return int(error.code)
    if arguments.command == "review-approval":
        try:
            return _approval_command(arguments)
        except (OSError, ValueError) as error:
            print(f"Review approval error: {error}", file=sys.stderr)
            return EXIT_USAGE
    if arguments.command == "finish":
        try:
            result = finish(arguments.movie, arguments.output, arguments.recipe, arguments.ffmpeg, arguments.ffprobe)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            print(f"Finishing error: {error}", file=sys.stderr)
            return EXIT_VERIFY
        print(json.dumps(result, indent=2))
        return 0
    if arguments.command == "compose":
        try:
            annotations.check_options(arguments)
            soundtrack.check_options(arguments)
        except ValueError as error:
            print(f"Delivery input error: {error}", file=sys.stderr)
            return EXIT_USAGE
        try:
            outfit_specs = _outfit_specs(arguments.outfit, arguments.outfit_sample, arguments.outfit_day)
        except ValueError as error:
            print(f"Outfit input error: {error}", file=sys.stderr)
            return EXIT_USAGE
        preflight = run_preflight(
            arguments.source,
            arguments.work,
            arguments.duration_seconds,
            arguments.description,
            ToolPaths(arguments.openshot, arguments.ffmpeg, arguments.ffprobe),
        )
        if not preflight.ok:
            if (_auto_work and len(preflight.findings) == 1 and os.path.lexists(arguments.work)
                    and output_conflict(preflight.work_dir) == preflight.findings[0]):
                raise WorkConflict(preflight.findings[0].message)
            for finding in preflight.findings:
                print(f"Preflight error: {finding.message}", file=sys.stderr)
                print(f"Fix: {finding.remediation}", file=sys.stderr)
            return EXIT_PREFLIGHT
        try:
            if _auto_work:
                _reserve_auto_work(arguments.work, preflight.work_dir, preflight.source_dir)
            report = compose(
                ComposeRequest(
                    source_dir=preflight.source_dir,
                    work_dir=preflight.work_dir,
                    duration_seconds=preflight.duration_seconds,
                    description=preflight.description,
                    analysis_brief=arguments.analysis_brief,
                    review_mode=arguments.review_mode,
                    review_codex_home=arguments.review_codex_home,
                    review_approval=arguments.review_approval,
                    outfit_specs=outfit_specs,
                    openshot_path=str(preflight.tools.openshot),
                    ffmpeg_path=str(preflight.tools.ffmpeg),
                    ffprobe_path=str(preflight.tools.ffprobe),
                    progress=_show_progress,
                )
            )
        except (WorkConflict, WorkUnavailable) as error:
            if _auto_work and isinstance(error, WorkConflict):
                raise
            print(f"Preflight error: {error}", file=sys.stderr)
            print("Fix: Choose a new, writable --work folder.", file=sys.stderr)
            return EXIT_PREFLIGHT
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            if isinstance(error, SelectionUnavailable):
                print(f"Selection result ({error.result.status}): {error.result.message}", file=sys.stderr)
            elif isinstance(error, ReviewFailure):
                print(f"External review failed: {error}", file=sys.stderr)
            else:
                print(f"Composition error: {error}", file=sys.stderr)
            return _classify_compose_error(error)
        if arguments.finish is not None:
            try:
                delivery = finish(report["mp4_path"], preflight.work_dir / "finished.mp4",
                                  arguments.finish, preflight.tools.ffmpeg, preflight.tools.ffprobe)
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
                print(f"Finishing failed. The editing master retains original audio. {error}", file=sys.stderr)
                return EXIT_VERIFY
            report = {**report, "delivery": delivery}
        if arguments.annotations != "off":
            source = preflight.work_dir / "finished.mp4" if arguments.finish else Path(report["mp4_path"])
            try:
                report["annotations"] = annotations.deliver(
                    arguments, source, preflight.work_dir / "annotated.mp4",
                    preflight.tools.ffmpeg, preflight.tools.ffprobe,
                )
            except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
                print(f"Annotations failed. The clean export is still available. {error}", file=sys.stderr)
                return EXIT_VERIFY
        if arguments.music:
            try:
                report["soundtrack"] = soundtrack.deliver(
                    arguments, report.get("annotations", report)["mp4_path"], preflight.work_dir / "soundtrack",
                    preflight.tools.ffmpeg, preflight.tools.ffprobe, cues=report.get("annotations"),
                )
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
                print(f"Soundtrack failed. Your clean movie remains available. {error}", file=sys.stderr)
                return EXIT_VERIFY
        if report.get("appearance_list_path"):
            print(f"Local appearance list: {report['appearance_list_path']} "
                  f"(participant_unknown: {report['participant_unknown']})", file=sys.stderr)
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    return EXIT_USAGE


if __name__ == "__main__":
    raise SystemExit(main())
