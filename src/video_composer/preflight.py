"""Read-only validation for the local ``video-composer compose`` command."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess
from typing import Callable, Sequence


def _executable(variable: str, name: str, fallback: str) -> str:
    """Honor explicit settings; never search the current working directory."""
    override = os.environ.get(variable)
    if override:
        return os.path.expanduser(override)
    directories = os.environ.get("PATH", os.defpath).split(os.pathsep)
    search = os.pathsep.join(p for p in directories if os.path.isabs(p))
    return shutil.which(name, path=search) or fallback


DEFAULT_OPENSHOT = _executable(
    "VC_OPENSHOT", "openshot-qt", "/Applications/OpenShot Video Editor.app/Contents/MacOS/openshot-qt"
)
DEFAULT_FFMPEG = _executable("VC_FFMPEG", "ffmpeg", "/Applications/Jellyfin.app/Contents/MacOS/ffmpeg")
DEFAULT_FFPROBE = _executable("VC_FFPROBE", "ffprobe", "/Applications/Jellyfin.app/Contents/MacOS/ffprobe")
PROBE_TIMEOUT_SECONDS = 10


@dataclass(frozen=True)
class ToolPaths:
    """Absolute executables used by the composition pipeline."""

    openshot: Path
    ffmpeg: Path
    ffprobe: Path


@dataclass(frozen=True)
class PreflightFinding:
    """One actionable failure found before the pipeline may mutate its work root."""

    message: str
    remediation: str


@dataclass(frozen=True)
class PreflightResult:
    """Resolved command inputs and all independently discovered findings."""

    source_dir: Path
    work_dir: Path
    duration_seconds: int
    description: str | None
    tools: ToolPaths
    findings: tuple[PreflightFinding, ...]

    @property
    def ok(self) -> bool:
        return not self.findings


Runner = Callable[..., subprocess.CompletedProcess[str]]


def _resolved_path(value: Path | str) -> Path:
    return Path(value).expanduser().resolve(strict=False)


def _nearest_existing_parent(path: Path) -> Path:
    candidate = path
    while not candidate.exists() and candidate != candidate.parent:
        candidate = candidate.parent
    return candidate


def _tool_finding(label: str, flag: str, path: Path, default: str, detail: str) -> PreflightFinding:
    return PreflightFinding(
        f"{label} is unavailable at {path}: {detail}",
        f"Set VC_{label.upper()} to the absolute path of the executable. "
        f"The Python CLI also accepts {flag}. The current default is {default}",
    )


def _check_tool(
    label: str,
    flag: str,
    raw_path: Path,
    path: Path,
    default: str,
    probe_arguments: Sequence[str],
    runner: Runner,
) -> PreflightFinding | None:
    if not raw_path.is_absolute():
        return _tool_finding(label, flag, raw_path, default, "path must be absolute")
    if not path.is_file():
        return _tool_finding(label, flag, path, default, "file does not exist")
    if not os.access(path, os.X_OK):
        return _tool_finding(label, flag, path, default, "file is not executable")
    try:
        completed = runner(
            [str(path), *probe_arguments],
            check=False,
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return _tool_finding(label, flag, path, default, str(error))
    if completed.returncode != 0:
        output = (completed.stderr or completed.stdout or "probe returned a non-zero status").strip()
        return _tool_finding(label, flag, path, default, output[-300:])
    expected = "openshot:" if label == "OpenShot" else f"{label.lower()} version "
    if not any(line.strip().lower().startswith(expected) for line in completed.stdout.splitlines()):
        return _tool_finding(label, flag, path, default, f"unexpected response to {' '.join(probe_arguments)}")
    return None


def check_tools(tools: ToolPaths, *, runner: Runner = subprocess.run):
    """Use the same real CLI probes for diagnostics and composition."""
    resolved = ToolPaths(
        openshot=_resolved_path(tools.openshot),
        ffmpeg=_resolved_path(tools.ffmpeg),
        ffprobe=_resolved_path(tools.ffprobe),
    )
    findings = []
    for label, raw, path, default, args in (
        ("OpenShot", tools.openshot, resolved.openshot, DEFAULT_OPENSHOT, ("--cli", "intro")),
        ("FFmpeg", tools.ffmpeg, resolved.ffmpeg, DEFAULT_FFMPEG, ("-version",)),
        ("ffprobe", tools.ffprobe, resolved.ffprobe, DEFAULT_FFPROBE, ("-version",)),
    ):
        finding = _check_tool(
            label, "--" + label.lower(), Path(raw).expanduser(), path, default, args, runner
        )
        if finding:
            findings.append(finding)
    return resolved, tuple(findings)


def output_conflict(work: Path) -> PreflightFinding | None:
    """Reserve every native output, including dangling links to missing files."""
    for name in (
        "job.json", "cut-list.json", "report.json", "first-film.osp", "first-film.mp4", "first-film_assets",
        "selection-trace.json", "review.json", "review-audit", "quality-report.json", "appearance-list.json",
    ):
        if os.path.lexists(work / name):
            return PreflightFinding(
                f"Output already exists at {work / name}.",
                "Choose a new output name or a fresh --work folder to keep the previous output.",
            )
    return None


def run_preflight(
    source_dir: Path | str,
    work_dir: Path | str,
    duration_seconds: int,
    description: str | None,
    tools: ToolPaths,
    *,
    runner: Runner = subprocess.run,
) -> PreflightResult:
    """Validate paths and tools without creating the work directory or starting compose."""
    source = _resolved_path(source_dir)
    work = _resolved_path(work_dir)
    findings: list[PreflightFinding] = []

    if not source.is_dir() or not os.access(source, os.R_OK | os.X_OK):
        findings.append(
            PreflightFinding(
                f"source directory is missing or unreadable: {source}",
                "Choose an existing source folder you can read.",
            )
        )

    if work == source or work in source.parents or source in work.parents:
        findings.append(
            PreflightFinding(
                f"work directory must be disjoint from source directory: source={source}, work={work}",
                "Choose separate source and output folders. Neither can contain the other.",
            )
        )

    conflict = output_conflict(work)
    if conflict:
        findings.append(conflict)

    existing_work_parent = _nearest_existing_parent(work)
    if not existing_work_parent.is_dir() or not os.access(existing_work_parent, os.W_OK | os.X_OK):
        findings.append(
            PreflightFinding(
                f"work parent is unavailable or not writable: {existing_work_parent}",
                "Restore write access to the output folder or use --work with a writable location in the Python CLI.",
            )
        )

    resolved_tools, tool_findings = check_tools(tools, runner=runner)
    findings.extend(tool_findings)

    return PreflightResult(
        source_dir=source,
        work_dir=work,
        duration_seconds=duration_seconds,
        description=description,
        tools=resolved_tools,
        findings=tuple(findings),
    )
