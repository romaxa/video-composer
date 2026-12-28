"""Regression tests for the phase-one review findings."""

import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fixtures import create_media
from video_composer import pipeline, verify
from video_composer.model import CutList, Scene, Source
from video_composer.openshot_cli import OpenShotCLI
from video_composer.preflight import DEFAULT_FFMPEG, DEFAULT_FFPROBE


class ExportGuardsTest(unittest.TestCase):
    def test_rejects_wrong_end_even_if_start_and_trim_match(self):
        path = str(Path("clip.mp4").resolve())
        cut = CutList(1, 30, 1800, (Scene(path, 0, 1800, 0, 1800, True),), ())
        item = {"kind": "clip", "id": "a", "file_id": "f", "timeline": {"start": 0, "end": 59},
                "source": {"trim": {"start": 0, "end": 60}}}
        readback = {"overview": {"items": [item]}, "files": [{"id": "f", "path": path}]}
        with self.assertRaises(verify.VerificationError):
            verify.verify_project(None, Path("test.osp"), cut, readback=readback)

    def test_wait_failure_rechecks_same_job_and_does_not_export_twice(self):
        adapter = OpenShotCLI("/bin/echo")
        responses = [{"data": {"job_id": "job", "state": "queued"}},
                     RuntimeError("timed out"), {"data": {"job_id": "job", "state": "completed"}}]
        with patch.object(adapter, "call", side_effect=responses) as call:
            adapter._export("test", Path("film.mp4"), 1800)
        self.assertEqual([c.args[1] for c in call.call_args_list], ["start", "status", "status"])
        self.assertEqual([c.args[2] for c in call.call_args_list[1:]], ["job", "job"])
        self.assertNotIn("--wait", call.call_args_list[0].args)

    def test_unresolved_wait_cancels_only_own_export(self):
        adapter = OpenShotCLI("/bin/echo")
        running = {"data": {"job_id": "job", "state": "running"}}
        responses = [running, RuntimeError("timed out"), running, {},
                     {"data": {"job_id": "job", "state": "cancelled"}}]
        with patch.object(adapter, "call", side_effect=responses) as call:
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                adapter._export("test", Path("film.mp4"), 1800)
        self.assertEqual(call.call_args_list[3].args, ("export", "cancel", "job"))
        self.assertEqual(call.call_args_list[4].args[0:3], ("export", "status", "job"))

    def test_project_write_failure_is_not_reported_as_saved(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            source.mkdir()
            clip = source / "test.mp4"
            clip.touch()
            selected = Source(clip.resolve(), 0, clip.stat().st_mtime_ns, 1800, False)
            request = pipeline.ComposeRequest(source, root / "work", 60, None, *["/bin/echo"] * 3)
            with patch.object(pipeline, "_probe_video", return_value=selected), patch.object(
                    OpenShotCLI, "create_project", side_effect=RuntimeError("save failure")):
                with self.assertRaisesRegex(RuntimeError, "save failure"):
                    pipeline.compose(request)
            job = json.loads((request.work_dir / "job.json").read_text())
            self.assertEqual(("failed", "creating_project"), (job["status"], job["stage"]))

    @unittest.skipUnless(Path(DEFAULT_FFMPEG).is_file() and Path(DEFAULT_FFPROBE).is_file(), "FFmpeg required")
    def test_rms_measures_entire_movie_including_quiet_first_scene(self):
        with TemporaryDirectory() as temp:
            movie = Path(temp) / "mix.mp4"
            subprocess.run([
                DEFAULT_FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:d=4:r=30",
                "-f", "lavfi", "-i", "sine=d=4:r=48000", "-af", "volume=0.05:enable='lt(t,2)'",
                "-ac", "2", "-c:a", "aac", "-c:v", "libx264", str(movie),
            ], check=True)
            scenes = tuple(Scene(str(movie), n, n + 60, n, n + 60, True) for n in (0, 60))
            report = verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, movie, CutList(1, 30, 120, scenes, ()))
            first, second = [row["output_db"]["1"] for row in report["audio_checks"]]
            measured = report["audio_rms_db"]["1"]
            self.assertGreater(measured, first + 15)
            self.assertAlmostEqual(measured, second - 3, delta=0.25)

    @unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires VC_NATIVE=1")
    def test_missing_signal_fails_but_original_silence_is_valid(self):
        ffmpeg = os.environ.get("VC_FFMPEG", DEFAULT_FFMPEG)
        ffprobe = os.environ.get("VC_FFPROBE", DEFAULT_FFPROBE)
        with TemporaryDirectory() as temp:
            root = Path(temp)
            tone = create_media(ffmpeg, root / "tone.mp4", with_audio=True, duration_seconds=2)
            muted = root / "muted.mp4"
            subprocess.run([ffmpeg, "-v", "error", "-i", str(tone), "-c:v", "copy",
                            "-af", "volume=0", "-ac", "2", str(muted)], check=True, timeout=30)
            def plan(path):
                return CutList(1, 30, 60, (Scene(str(path), 0, 60, 0, 60, True),), ())
            with self.assertRaises(verify.VerificationError):
                verify.verify_movie(ffmpeg, ffprobe, muted, plan(tone))
            self.assertEqual(60, verify.verify_movie(ffmpeg, ffprobe, muted, plan(muted))["actual_frames"])
