"""Fast checks for failures that must stop before composition begins."""

from __future__ import annotations

import contextlib
from functools import partial
import io
from pathlib import Path
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from video_composer import cli, pipeline, preflight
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
    def test_cli_rejects_cyclic_source_and_work_paths(self):
        for flag in ("--source", "--work"):
            with self.subTest(flag=flag), tempfile.TemporaryDirectory(prefix="vc-") as temp:
                root = Path(temp).resolve()
                source, work = root / "source", root / "work"
                if flag == "--work":
                    source.mkdir()
                loop = source if flag == "--source" else work
                loop.symlink_to(loop.name, target_is_directory=True)
                tools = valid_tools(root)
                probes = partial(run_preflight, runner=ProbeRunner())
                with patch.object(cli, "run_preflight", probes), patch.object(cli, "compose") as compose, \
                        contextlib.redirect_stderr(io.StringIO()) as errors:
                    code = cli.main(["compose", "--source", str(source), "--work", str(work),
                                     "--duration-seconds", "60", "--openshot", str(tools.openshot),
                                     "--ffmpeg", str(tools.ffmpeg), "--ffprobe", str(tools.ffprobe)])
                self.assertEqual(code, 3, errors.getvalue())
                self.assertIn(str(loop), errors.getvalue())
                self.assertIn(flag, errors.getvalue())
                self.assertRegex(errors.getvalue(), r"Fix: .*link")
                compose.assert_not_called()
                self.assertTrue(loop.is_symlink())
                self.assertEqual(os.path.lexists(work), flag == "--work")

    def test_preflight_reports_both_resolution_errors_and_missing_tools(self):
        with tempfile.TemporaryDirectory(prefix="vc-") as temp:
            root = Path(temp).resolve()
            source, work = root / "source", root / "work"
            resolve = Path.resolve

            def denied(path, **kwargs):
                if path in (source, work):
                    raise PermissionError("unreadable")
                return resolve(path, **kwargs)

            with patch.object(Path, "resolve", denied):
                result = run_preflight(source, work, 60, None, ToolPaths(*(root / "missing",) * 3))
            for flag in ("--source", "--work"):
                self.assertTrue(any(flag in f.message and "link" in f.remediation for f in result.findings))
            self.assertEqual(sum("Set VC_" in f.remediation for f in result.findings), 3)

    def test_auto_work_rechecks_links_before_reservation(self):
        for changed in ("source", "parent"):
            with self.subTest(changed=changed), tempfile.TemporaryDirectory(prefix="vc-") as temp:
                root = Path(temp).resolve()
                source, parent = root / "source", root / "parent"
                source.mkdir()
                parent.mkdir()
                work = parent / "work"
                tools = valid_tools(root)

                def replace_after_check(*args):
                    result = run_preflight(*args, runner=ProbeRunner())
                    self.assertTrue(result.ok)
                    loop = root / changed
                    loop.rmdir()
                    loop.symlink_to(loop.name, target_is_directory=True)
                    return result

                with patch.object(cli, "run_preflight", replace_after_check), patch.object(cli, "compose") as compose, \
                        contextlib.redirect_stderr(io.StringIO()) as errors:
                    code = cli.main(["compose", "--source", str(source), "--work", str(work),
                                     "--duration-seconds", "60", "--openshot", str(tools.openshot),
                                     "--ffmpeg", str(tools.ffmpeg), "--ffprobe", str(tools.ffprobe)], _auto_work=True)
                self.assertEqual(code, 3, errors.getvalue())
                self.assertIn("link", errors.getvalue())
                compose.assert_not_called()
                self.assertFalse(os.path.lexists(work))

    def test_inaccessible_boundary_reports_access_and_tool_errors(self):
        with tempfile.TemporaryDirectory(prefix="vc-") as temp:
            root = Path(temp).resolve()
            source, work = root / "source", root / "work"
            source.mkdir()
            work.mkdir()
            tools = ToolPaths(*(root / "missing",) * 3)
            original_stat = Path.stat
            for blocked in (source, work):
                def denied(path, **kwargs):
                    if path == blocked:
                        raise PermissionError("unreadable")
                    return original_stat(path, **kwargs)

                with self.subTest(blocked=blocked), patch.object(Path, "stat", denied):
                    try:
                        result = run_preflight(source, work, 60, None, tools, runner=ProbeRunner())
                    except PermissionError:
                        self.fail("Access errors must become actionable preflight findings")
                    self.assertTrue(any("disjoint" in f.message and "Restore access" in f.remediation
                                        for f in result.findings))
                    self.assertEqual(sum("Set VC_" in f.remediation for f in result.findings), 3)

    def test_physical_work_boundary(self) -> None:
        for mode in ("volume", "stat", "link"):
            for source_tail, work_tail in (("", ""), ("", "work/new"), ("clips", "")):
                for direct in (False, True):
                    with self.subTest(mode=mode, source=source_tail, work=work_tail, direct=direct):
                        self.check_boundary(mode, source_tail, work_tail, direct)

    def check_boundary(self, mode, source_tail, work_tail, direct):
        with tempfile.TemporaryDirectory(prefix="vc-") as temp:
            root = Path(temp).resolve()
            tools = valid_tools(root)
            base = root / "source"
            source = base / source_tail
            source.mkdir(parents=True)
            if source_tail or work_tail:
                (source / "original").write_bytes(b"unchanged")
            alias = root / ("SOURCE" if mode == "volume" else "alias")
            if mode == "link":
                alias.symlink_to(base, target_is_directory=True)
            elif mode == "stat":
                alias.mkdir()
            elif not alias.exists() or not alias.samefile(base):
                alias.mkdir(exist_ok=True)
                self.assertTrue(run_preflight(source, alias, 60, None, tools, runner=ProbeRunner()).ok)
                return
            work = alias / work_tail
            sibling = root / "source-2"
            sibling.mkdir()
            self.assertTrue(run_preflight(source, sibling, 60, None, tools, runner=ProbeRunner()).ok)
            original_stat = Path.stat

            def alias_stat(path, **kwargs):
                return original_stat(base if path == alias else path, **kwargs)

            def snapshot():
                return {p.relative_to(root): (p.read_bytes() if p.is_file() else None, p.lstat().st_mtime_ns)
                        for p in root.rglob("*")}

            before = snapshot()
            with (
                patch.object(Path, "stat", alias_stat) if mode == "stat" else contextlib.nullcontext(),
                patch.object(pipeline, "_compose_claimed", wraps=pipeline._compose_claimed) as build,
            ):
                if direct:
                    request = pipeline.ComposeRequest(source, work, 60, openshot_path=str(tools.openshot),
                                                      ffmpeg_path=str(tools.ffmpeg), ffprobe_path=str(tools.ffprobe))
                    with self.assertRaises(ValueError) as failure:
                        pipeline.compose(request)
                    self.assertIsInstance(failure.exception, pipeline.WorkUnavailable)
                    self.assertIn("disjoint", str(failure.exception))
                else:
                    probes = partial(run_preflight, runner=ProbeRunner())
                    with patch.object(cli, "run_preflight", probes), contextlib.redirect_stderr(io.StringIO()) as errors:
                        code = cli.main(["compose", "--source", str(source), "--work", str(work),
                                         "--duration-seconds", "60", "--openshot", str(tools.openshot),
                                         "--ffmpeg", str(tools.ffmpeg), "--ffprobe", str(tools.ffprobe)])
                    self.assertEqual(code, 3, errors.getvalue())
                    self.assertIn("Preflight error: work directory must be disjoint", errors.getvalue())
                    self.assertIn("Fix: Choose separate", errors.getvalue())
                build.assert_not_called()
            self.assertEqual(snapshot(), before)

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
