"""Fast checks for failures that must stop before composition begins."""

from __future__ import annotations

import contextlib
import io
from pathlib import Path
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from video_composer import cli
from video_composer import preflight
from video_composer.preflight import ToolPaths, run_preflight


class ProbeRunner:
    def __init__(self) -> None:
        self.commands: list[list[str]] = []

    def __call__(self, command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        self.commands.append(command)
        name = Path(command[0]).name
        banner = "OpenShot: editing" if name == "openshot" else f"{name} version 7.0"
        return subprocess.CompletedProcess(command, 0, banner, "")


def executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | 0o111)
    return path


def valid_tools(root: Path) -> ToolPaths:
    return ToolPaths(
        executable(root / "bin" / "openshot"),
        executable(root / "bin" / "ffmpeg"),
        executable(root / "bin" / "ffprobe"),
    )


class PreflightTest(unittest.TestCase):
    def test_missing_source_returns_preflight_code_without_calling_compose(self) -> None:
        """A bad source must not create a work root or enter the pipeline."""
        with tempfile.TemporaryDirectory(prefix="video-composer-preflight-") as temporary:
            root = Path(temporary)
            source = root / "missing-source"
            work = root / "work"

            stderr = io.StringIO()
            with patch.object(cli, "compose", return_value={}) as compose, contextlib.redirect_stderr(stderr):
                result = cli.main(
                    [
                        "compose",
                        "--source",
                        str(source),
                        "--work",
                        str(work),
                        "--duration-seconds",
                        "60",
                        "--openshot",
                        str(root / "missing-openshot"),
                        "--ffmpeg",
                        str(root / "missing-ffmpeg"),
                        "--ffprobe",
                        str(root / "missing-ffprobe"),
                    ]
                )

            self.assertEqual(3, result)
            compose.assert_not_called()
            self.assertFalse(work.exists())
            lines = stderr.getvalue().splitlines()
            self.assertTrue(lines)
            self.assertEqual(0, len(lines) % 2)
            self.assertTrue(all(lines[index].startswith("Preflight error: ") for index in range(0, len(lines), 2)))
            self.assertTrue(all(lines[index].startswith("Fix: ") for index in range(1, len(lines), 2)))
            self.assertIn("Choose an existing source folder you can read.", lines[1])
            for variable in ("VC_OPENSHOT", "VC_FFMPEG", "VC_FFPROBE"):
                self.assertIn(f"Set {variable} to the absolute path", stderr.getvalue())

    def test_rejects_equal_nested_and_containing_work_paths_before_creation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="video-composer-boundary-") as temporary:
            root = Path(temporary)
            source = root / "sources"
            source.mkdir()
            tools = valid_tools(root)
            for work in (source, source / "nested-work", root):
                with self.subTest(work=work):
                    result = run_preflight(source, work, 60, None, tools, runner=ProbeRunner())
                    self.assertFalse(result.ok)
                    self.assertTrue(any("disjoint" in finding.message for finding in result.findings))
                    self.assertFalse((source / "nested-work").exists())

    def test_cli_returns_code_three_for_all_work_root_boundary_errors(self) -> None:
        with tempfile.TemporaryDirectory(prefix="video-composer-boundary-cli-") as temporary:
            root = Path(temporary)
            source = root / "sources"
            source.mkdir()
            tools = valid_tools(root)
            base = [
                "compose", "--source", str(source), "--duration-seconds", "60",
                "--openshot", str(tools.openshot), "--ffmpeg", str(tools.ffmpeg), "--ffprobe", str(tools.ffprobe),
            ]
            with patch.object(cli, "compose") as compose, contextlib.redirect_stderr(io.StringIO()):
                for work in (source, source / "nested-work", root):
                    with self.subTest(work=work):
                        self.assertEqual(3, cli.main([*base, "--work", str(work)]))

            compose.assert_not_called()

    def test_cli_returns_code_three_for_an_unwritable_work_parent(self) -> None:
        with tempfile.TemporaryDirectory(prefix="video-composer-unwritable-cli-") as temporary:
            root = Path(temporary)
            source = root / "sources"
            source.mkdir()
            parent = root / "unwritable"
            parent.mkdir()
            work = parent / "work"
            tools = valid_tools(root)
            actual_access = preflight.os.access

            def access(path: Path | str, mode: int) -> bool:
                if Path(path).resolve() == parent.resolve() and mode & os.W_OK:
                    return False
                return actual_access(path, mode)

            with patch.object(preflight.os, "access", side_effect=access), patch.object(cli, "compose") as compose, contextlib.redirect_stderr(io.StringIO()):
                result = cli.main(
                    [
                        "compose", "--source", str(source), "--work", str(work), "--duration-seconds", "60",
                        "--openshot", str(tools.openshot), "--ffmpeg", str(tools.ffmpeg), "--ffprobe", str(tools.ffprobe),
                    ]
                )

            self.assertEqual(3, result)
            compose.assert_not_called()
            self.assertFalse(work.exists())

    def test_reports_unwritable_work_parent_without_creating_work_root(self) -> None:
        with tempfile.TemporaryDirectory(prefix="video-composer-permissions-") as temporary:
            root = Path(temporary)
            source = root / "sources"
            source.mkdir()
            parent = root / "unwritable"
            parent.mkdir()
            work = parent / "work"
            resolved_parent = parent.resolve()
            actual_access = preflight.os.access

            def access(path: Path | str, mode: int) -> bool:
                if Path(path).resolve() == resolved_parent and mode & os.W_OK:
                    return False
                return actual_access(path, mode)

            with patch.object(preflight.os, "access", side_effect=access):
                result = run_preflight(source, work, 60, None, valid_tools(root), runner=ProbeRunner())

            self.assertTrue(any("--work" in finding.remediation for finding in result.findings))
            self.assertFalse(work.exists())

    def test_reports_every_missing_tool_with_its_override_flag(self) -> None:
        with tempfile.TemporaryDirectory(prefix="video-composer-tools-") as temporary:
            root = Path(temporary)
            source = root / "sources"
            source.mkdir()
            result = run_preflight(
                source,
                root / "work",
                60,
                None,
                ToolPaths(root / "missing-openshot", root / "missing-ffmpeg", root / "missing-ffprobe"),
                runner=ProbeRunner(),
            )

            remediations = "\n".join(finding.remediation for finding in result.findings)
            self.assertIn("--openshot", remediations)
            self.assertIn("--ffmpeg", remediations)
            self.assertIn("--ffprobe", remediations)
            self.assertFalse((root / "work").exists())

    def test_rejects_relative_tool_path_without_using_path_search(self) -> None:
        with tempfile.TemporaryDirectory(prefix="video-composer-relative-tool-") as temporary:
            root = Path(temporary)
            source = root / "sources"
            source.mkdir()
            tools = valid_tools(root)
            runner = ProbeRunner()
            result = run_preflight(
                source,
                root / "work",
                60,
                None,
                ToolPaths(Path("relative-openshot"), tools.ffmpeg, tools.ffprobe),
                runner=runner,
            )

            self.assertTrue(any("absolute" in finding.message for finding in result.findings))
            self.assertFalse(any(command[0].endswith("relative-openshot") for command in runner.commands))

    def test_success_exit_alone_does_not_identify_tools(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            result = run_preflight(source, root / "work", 60, None, valid_tools(root))
            self.assertEqual(3, len(result.findings))
            self.assertFalse((root / "work").exists())

    def test_uses_exact_tool_probes_and_never_starts_long_operations(self) -> None:
        with tempfile.TemporaryDirectory(prefix="video-composer-probes-") as temporary:
            root = Path(temporary)
            source = root / "sources"
            source.mkdir()
            runner = ProbeRunner()

            result = run_preflight(source, root / "work", 60, None, valid_tools(root), runner=runner)

            self.assertTrue(result.ok)
            self.assertEqual(
                [
                    [str(result.tools.openshot), "--cli", "intro"],
                    [str(result.tools.ffmpeg), "-version"],
                    [str(result.tools.ffprobe), "-version"],
                ],
                runner.commands,
            )
            self.assertFalse(any(part in {"decode", "session", "start", "export"} for command in runner.commands for part in command))


if __name__ == "__main__":
    unittest.main()
