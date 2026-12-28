"""Regression cases for timestamps, input selection and safe publication."""

import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from video_composer import pipeline
from video_composer.model import Source


class MediaClockTest(unittest.TestCase):
    def test_measure_video_in_project_frames(self):
        for rate, frames in ((60, 1920), (24, 768), (30, 960)):
            with self.subTest(rate=rate):
                stream = {"duration": "32.0", "nb_frames": frames, "avg_frame_rate": f"{rate}/1"}
                self.assertEqual(pipeline._available_frames(stream), 960)

    def test_fractional_rate_and_rounded_metadata(self):
        self.assertEqual(pipeline._available_frames({
            "duration_ts": "32032", "time_base": "1/1000",
            "nb_frames": "960", "avg_frame_rate": "30000/1001"
        }), 960)
        self.assertEqual(pipeline._available_frames({"nb_frames": 1440, "avg_frame_rate": "24/1"}), 1800)
        with self.assertRaises(ValueError):
            pipeline._available_frames({"nb_frames": 1500, "avg_frame_rate": "0/0"})

    def test_probe_only_unique_sources_until_duration_is_met(self):
        with TemporaryDirectory() as temp:
            source = Path(temp)
            a, b, last = [source / name for name in ("a.mp4", "c.mp4", "d.mp4")]
            for path in (a, b, last):
                path.touch()
            os.link(a, source / "b.mp4")
            def probe(_tool, path):
                return Source(path, 0, path.stat().st_mtime_ns, 960, False)
            with patch.object(pipeline, "_probe_video", side_effect=probe) as mock:
                cuts = pipeline._select_sources("ffprobe", source, 1800)
            self.assertEqual([a, b], [call.args[1] for call in mock.call_args_list])
            self.assertEqual([960, 840], [scene.duration_frames for scene in cuts.scenes])

    def test_bad_video_has_clear_error_without_decoding_entire_file(self):
        with patch.object(pipeline.subprocess, "run", side_effect=subprocess.CalledProcessError(1, ["ffprobe"])) as run:
            with self.assertRaisesRegex(ValueError, "bad.mp4"):
                pipeline._probe_video("ffprobe", Path("bad.mp4"))
        self.assertNotIn("-count_frames", run.call_args.args[0])

    def test_earlier_work_and_output_links_are_not_overwritten(self):
        with TemporaryDirectory() as temp:
            source, work = Path(temp) / "source", Path(temp) / "work"
            source.mkdir()
            work.mkdir()
            clip = source / "clip.mp4"
            clip.write_bytes(b"original")
            (work / "first-film.mp4").symlink_to(clip)
            (work / "report.json").write_text("earlier report")
            request = pipeline.ComposeRequest(source, work, 60, openshot_path="/bin/echo",
                                              ffmpeg_path="/bin/echo", ffprobe_path="/bin/echo")
            with self.assertRaisesRegex(ValueError, "--work"):
                pipeline.compose(request)
            self.assertEqual((work / "report.json").read_text(), "earlier report")
            self.assertEqual(clip.read_bytes(), b"original")
