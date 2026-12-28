"""External source snapshots and work-root confinement for the CLI boundary."""

from __future__ import annotations

import contextlib
import hashlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from video_composer import cli
from video_composer.preflight import PreflightResult, ToolPaths


def snapshot(root: Path) -> dict[Path, tuple[str, int, int]]:
    return {
        path.relative_to(root): (
            hashlib.sha256(path.read_bytes()).hexdigest(),
            path.stat().st_size,
            path.stat().st_mtime_ns,
        )
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def is_under(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


class SourceImmutabilityTest(unittest.TestCase):
    def test_success_and_injected_failure_leave_source_unchanged_and_confine_outputs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="video-composer-immutable-") as temporary:
            root = Path(temporary)
            source = root / "sources"
            work = root / "work"
            source.mkdir()
            (source / "clip.bin").write_bytes(b"original-video-bytes")
            (source / "nested").mkdir()
            (source / "nested" / "notes.txt").write_text("original metadata", encoding="utf-8")
            before = snapshot(source)
            tools = ToolPaths(root / "openshot", root / "ffmpeg", root / "ffprobe")

            def preflight(source_dir: Path, work_dir: Path, duration: int, description: str | None, passed_tools: ToolPaths) -> PreflightResult:
                return PreflightResult(source_dir, work_dir, duration, description, passed_tools, ())

            def success(request: object) -> dict[str, str]:
                request.work_dir.mkdir(parents=True, exist_ok=True)  # type: ignore[attr-defined]
                (request.work_dir / "job.json").write_text('{"status":"verified"}', encoding="utf-8")  # type: ignore[attr-defined]
                (request.work_dir / "report.json").write_text("{}", encoding="utf-8")  # type: ignore[attr-defined]
                return {"status": "verified"}

            def failure(request: object) -> dict[str, str]:
                request.work_dir.mkdir(parents=True, exist_ok=True)  # type: ignore[attr-defined]
                (request.work_dir / "job.json").write_text('{"status":"failed"}', encoding="utf-8")  # type: ignore[attr-defined]
                raise RuntimeError("injected OpenShot export failure")

            arguments = ["compose", "--source", str(source), "--work", str(work), "--duration-seconds", "60"]
            with patch.object(cli, "run_preflight", side_effect=preflight), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                with patch.object(cli, "compose", side_effect=success):
                    self.assertEqual(0, cli.main(arguments))
                with patch.object(cli, "compose", side_effect=failure):
                    self.assertEqual(cli.EXIT_OPENSHOT, cli.main(arguments))

            self.assertEqual(before, snapshot(source))
            self.assertFalse(is_under(work, source))
            created = list(work.rglob("*"))
            self.assertTrue(created)
            self.assertTrue(all(is_under(path, work) for path in created))


if __name__ == "__main__":
    unittest.main()
