"""Public command-line contract checks."""

from __future__ import annotations

import contextlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from video_composer import cli
from video_composer.cli import build_parser
from video_composer.preflight import PreflightResult, ToolPaths


class CliContractTest(unittest.TestCase):
    def test_parser_rejects_duration_below_one_minute(self) -> None:
        parser = build_parser()

        with self.assertRaises(SystemExit) as exit_code:
            parser.parse_args(
                [
                    "compose",
                    "--source", "/tmp/sources",
                    "--work", "/tmp/work",
                    "--duration-seconds", "59",
                ]
            )

        self.assertEqual(2, exit_code.exception.code)

    def test_main_accepts_inclusive_duration_boundaries_before_compose(self) -> None:
        with tempfile.TemporaryDirectory(prefix="video-composer-cli-") as temporary:
            root = Path(temporary)
            source = root / "sources"
            work = root / "work"
            source.mkdir()
            tools = ToolPaths(root / "openshot", root / "ffmpeg", root / "ffprobe")

            def preflight(source_dir: Path, work_dir: Path, duration: int, description: str | None, passed_tools: ToolPaths) -> PreflightResult:
                return PreflightResult(source_dir, work_dir, duration, description, passed_tools, ())

            def compose(request: object) -> dict[str, str]:
                request.work_dir.mkdir(parents=True, exist_ok=True)  # type: ignore[attr-defined]
                (request.work_dir / "job.json").write_text("{}", encoding="utf-8")  # type: ignore[attr-defined]
                return {"status": "verified"}

            with patch.object(cli, "run_preflight", side_effect=preflight), patch.object(cli, "compose", side_effect=compose) as mocked_compose, contextlib.redirect_stdout(io.StringIO()):
                for duration in (60, 300):
                    with self.subTest(duration=duration):
                        result = cli.main(
                            ["compose", "--source", str(source), "--work", str(work), "--duration-seconds", str(duration)]
                        )
                        self.assertEqual(0, result)

            self.assertEqual([60, 300], [call.args[0].duration_seconds for call in mocked_compose.call_args_list])

    def test_main_rejects_invalid_duration_before_preflight(self) -> None:
        arguments = ["compose", "--source", "/tmp/sources", "--work", "/tmp/work", "--duration-seconds"]
        with patch.object(cli, "run_preflight") as preflight, contextlib.redirect_stderr(io.StringIO()):
            for value in ("59", "301", "60.5", "minutes"):
                with self.subTest(value=value):
                    self.assertEqual(2, cli.main([*arguments, value]))

        preflight.assert_not_called()

    def test_description_is_optional_and_unicode_reaches_the_job(self) -> None:
        with tempfile.TemporaryDirectory(prefix="video-composer-description-") as temporary:
            root = Path(temporary)
            source = root / "sources"
            work = root / "work"
            source.mkdir()
            tools = ToolPaths(root / "openshot", root / "ffmpeg", root / "ffprobe")

            def preflight(source_dir: Path, work_dir: Path, duration: int, description: str | None, passed_tools: ToolPaths) -> PreflightResult:
                return PreflightResult(source_dir, work_dir, duration, description, passed_tools, ())

            with patch.object(cli, "run_preflight", side_effect=preflight), patch.object(
                    cli, "compose", return_value={"status": "verified"}) as compose, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(0, cli.main(["compose", "--source", str(source), "--work", str(work), "--duration-seconds", "60"]))
                self.assertIsNone(compose.call_args.args[0].description)
                description = "Семья и горы — без дороги"
                self.assertEqual(
                    0,
                    cli.main(
                        [
                            "compose", "--source", str(source), "--work", str(work), "--duration-seconds", "60",
                            "--description", description,
                        ]
                    ),
                )

            self.assertEqual(description, compose.call_args.args[0].description)

    def test_main_maps_pipeline_failures_to_stable_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="video-composer-exits-") as temporary:
            root = Path(temporary)
            source = root / "sources"
            work = root / "work"
            source.mkdir()
            tools = ToolPaths(root / "openshot", root / "ffmpeg", root / "ffprobe")

            def preflight(source_dir: Path, work_dir: Path, duration: int, description: str | None, passed_tools: ToolPaths) -> PreflightResult:
                return PreflightResult(source_dir, work_dir, duration, description, passed_tools, ())

            arguments = ["compose", "--source", str(source), "--work", str(work), "--duration-seconds", "60"]
            cases = (
                (ValueError("Insufficient unique source frames for the requested duration."), cli.EXIT_MATERIAL),
                (RuntimeError("OpenShot export failed"), cli.EXIT_OPENSHOT),
                (RuntimeError("Fresh OpenShot timeline mismatch"), cli.EXIT_VERIFY),
            )
            with patch.object(cli, "run_preflight", side_effect=preflight), contextlib.redirect_stderr(io.StringIO()):
                for error, expected_code in cases:
                    with self.subTest(error=error):
                        with patch.object(cli, "compose", side_effect=error):
                            self.assertEqual(expected_code, cli.main(arguments))

    def test_help_shows_copyable_macos_command_with_absolute_tool_paths(self) -> None:
        help_text = build_parser().format_help()

        self.assertIn("PYTHONPATH=src python3 -B -m video_composer.cli compose --source /absolute/path/to/sources", help_text)
        for tool in ("openshot", "ffmpeg", "ffprobe"):
            self.assertIn(f'--{tool} "{getattr(cli, "DEFAULT_" + tool.upper())}"', help_text)

    def test_default_help_and_progress_are_in_english(self) -> None:
        for args, text in (
            (["compose"], "external thumbnail review (off by default)"),
            (["review-approval", "write"], "when you checked Data Controls"),
        ):
            with self.subTest(args=args), contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(0, cli.main([*args, "--help"]))
                self.assertIn(text, " ".join(out.getvalue().split()))
        with contextlib.redirect_stderr(io.StringIO()) as err:
            for stage in ("preparing", "project_saved", "exporting", "verifying", "verified"):
                cli._show_progress(stage)
        lines = err.getvalue().splitlines()
        self.assertEqual(5, len(lines))
        self.assertNotRegex(err.getvalue(), r"[\u0400-\u04ff]")
        self.assertIn("Verification passed", lines[-1])


if __name__ == "__main__":
    unittest.main()
