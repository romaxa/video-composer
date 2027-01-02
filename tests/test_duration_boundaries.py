"""Native duration-boundary acceptance for the public compose command."""

from __future__ import annotations

from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

import fixtures
from fixtures import create_duration_boundary_case


from video_composer.preflight import (
    DEFAULT_OPENSHOT as OPENSHOT,
    DEFAULT_FFMPEG as FFMPEG,
    DEFAULT_FFPROBE as FFPROBE,
)
NATIVE = os.environ.get("VC_NATIVE") == "1"
PROJECT_ROOT = Path(__file__).resolve().parents[1]


def snapshot(paths: tuple[Path, ...]) -> dict[str, tuple[str, int, int]]:
    return {
        str(path.resolve()): (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_size, path.stat().st_mtime_ns)
        for path in paths
    }


class DurationBoundaryContractTest(unittest.TestCase):
    def test_fixture_can_build_a_named_60_or_300_second_boundary_case(self) -> None:
        self.assertTrue(
            hasattr(fixtures, "create_duration_boundary_case"),
            "duration-boundary acceptance requires a reusable synthetic case fixture",
        )


@unittest.skipUnless(NATIVE, "requires VC_NATIVE=1")
class DurationBoundaryTest(unittest.TestCase):
    def _compose_boundary(self, seconds: int, description: str | None) -> None:
        with tempfile.TemporaryDirectory(prefix=f"video-composer-{seconds}s-") as temporary:
            root = Path(temporary)
            case = create_duration_boundary_case(FFMPEG, root, seconds)
            work = root / "work"
            before = snapshot((*case.selected, case.decoy))
            command = [
                sys.executable, "-B", "-m", "video_composer.cli", "compose",
                "--source", str(case.source_dir), "--work", str(work), "--duration-seconds", str(seconds),
                "--openshot", OPENSHOT, "--ffmpeg", FFMPEG, "--ffprobe", FFPROBE,
            ]
            if description is not None:
                command += ["--description", description]
            started = time.monotonic()
            completed = subprocess.run(
                command,
                cwd=PROJECT_ROOT,
                env={**os.environ, "PYTHONPATH": str(PROJECT_ROOT / "src")},
                check=False,
                capture_output=True,
                text=True,
                timeout=1200,
            )
            elapsed = time.monotonic() - started
            self.assertEqual(0, completed.returncode, completed.stderr)
            self.assertIn("exporting the MP4", completed.stderr)
            self.assertIn("Verification passed", completed.stderr)
            self.assertEqual(description, json.loads((work / "job.json").read_text())["description"])
            report = json.loads(completed.stdout)
            cut_list = json.loads((work / "cut-list.json").read_text(encoding="utf-8"))
            expected_frames = seconds * 30
            self.assertEqual(expected_frames, report["target_frames"])
            self.assertEqual(expected_frames, report["actual_frames"])
            self.assertTrue(Path(report["osp_path"]).is_absolute() and Path(report["osp_path"]).is_file())
            self.assertTrue(Path(report["mp4_path"]).is_absolute() and Path(report["mp4_path"]).is_file())
            probe = subprocess.run([
                FFPROBE, "-v", "error", "-select_streams", "V:0", "-show_frames",
                "-show_entries", "stream=time_base:frame=best_effort_timestamp,duration,pkt_duration",
                "-of", "json", report["mp4_path"],
            ], check=True, capture_output=True, text=True, timeout=180)
            self.assertFalse(probe.stderr.strip(), probe.stderr)
            clock = json.loads(probe.stdout)
            tick = Fraction(clock["streams"][0]["time_base"])
            frames = clock["frames"]
            times = [int(row["best_effort_timestamp"]) * tick for row in frames]
            self.assertEqual(expected_frames, len(times))
            self.assertEqual(0, times[0])
            for index, (a, b) in enumerate(zip(times, times[1:])):
                self.assertEqual(Fraction(1, 30), b - a, index)
            duration = int(frames[-1].get("duration", frames[-1].get("pkt_duration"))) * tick
            self.assertEqual(seconds, times[-1] + duration)
            self.assertTrue(str(Path(report["osp_path"])).startswith(str(work.resolve())))
            self.assertTrue(str(Path(report["mp4_path"])).startswith(str(work.resolve())))
            self.assertGreaterEqual(report["verified_at_ns"], max(Path(report["osp_path"]).stat().st_mtime_ns, Path(report["mp4_path"]).stat().st_mtime_ns))
            self.assertEqual(before, snapshot((*case.selected, case.decoy)))
            self.assertEqual(expected_frames, sum(scene["timeline_out_frame"] - scene["timeline_in_frame"] for scene in cut_list["scenes"]))
            tuples = {(scene["source_path"], scene["source_in_frame"], scene["source_out_frame"]) for scene in cut_list["scenes"]}
            self.assertEqual(len(cut_list["scenes"]), len(tuples))
            for left, right in zip(cut_list["scenes"], cut_list["scenes"][1:]):
                self.assertLessEqual(left["source_out_frame"], right["source_in_frame"]) if left["source_path"] == right["source_path"] else None
            selected_paths = {source["path"] for source in cut_list["sources"]}
            self.assertNotIn(str(case.decoy.resolve()), selected_paths)
            self.assertEqual(selected_paths, {item["path"] for item in report["source_integrity"]})
            self.assertEqual(
                {item["path"]: hashlib.sha256(Path(item["path"]).read_bytes()).hexdigest() for item in report["source_integrity"]},
                {item["path"]: item["sha256"] for item in report["source_integrity"]},
            )
            print(f"{expected_frames} frames verified in {elapsed:.1f}s")

    def test_exports_exact_60_and_300_second_boundaries(self) -> None:
        self._compose_boundary(60, None)
        self._compose_boundary(300, "Проверка границы: семейная поездка")


if __name__ == "__main__":
    unittest.main()
