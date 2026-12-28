"""Regressions for complete actions and review of unused source time."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from video_composer import action, motion, trip
from video_composer.archive import TripCache, read
from video_composer.model import Source
from video_composer.moments import Moment, parse_moments, sample_windows
from video_composer.preflight import DEFAULT_FFMPEG
from video_composer.verify import hash_file


class TestAction(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.key = "a" * 64
        self.moment = Moment(self.key, 510, 900)
        self.folder = self.root / "clips"
        self.folder.mkdir()
        self.path = self.folder / "test.mp4"

    @unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires installed OpenShot and FFmpeg")
    def test_native_protected_event_and_resume(self):
        # An eight-second green event between ordinary blue frames.
        subprocess.run(
            [
                DEFAULT_FFMPEG,
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=blue:s=320x180:r=30:d=132,drawbox=t=fill:c=lime:enable='between(n,570,809)'",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                str(self.path),
            ],
            check=True,
        )
        keep = self.root / "keep.json"
        data = {"moments": [{"sha256": hash_file(self.path), "start_s": 17, "end_s": 30}]}
        keep.write_text(json.dumps(data))
        job = self.root / "job"
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(
                trip.main(
                    ["--source", str(self.folder), "--work", str(job), "--keep", str(keep), "--index-only"]
                ),
                0,
                err.getvalue(),
            )
            keep.unlink()  # the saved recipe owns the decision
            self.assertEqual(trip.main(["--resume", str(job)]), 0, err.getvalue())
            report = read(job / "run-report.json")
            self.assertEqual(report["actual_frames"], 1800)
            plan = read(Path(report["attempt"]) / "cut-list.json")
            self.assertEqual(action.check(plan, parse_moments(data))["moments"][0]["status"], "covered")
            item = next(
                r for r in plan["scenes"] if r["source_in_frame"] <= 510 and r["source_out_frame"] >= 900
            )
            shift = item["timeline_in_frame"] - item["source_in_frame"]
            raw = subprocess.check_output(
                [
                    DEFAULT_FFMPEG,
                    "-v",
                    "error",
                    "-i",
                    report["mp4_path"],
                    "-an",
                    "-vf",
                    "scale=1:1:flags=area,format=rgb24",
                    "-f",
                    "rawvideo",
                    "-",
                ]
            )
            green = [i for i, value in enumerate(raw[1::3]) if value > 160]
            self.assertEqual(green, list(range(570 + shift, 810 + shift)))
            self.assertEqual(trip.main(["--resume", str(job)]), 0, err.getvalue())
            self.assertTrue(read(job / "run-report.json")["reused_export"])

    def test_four_second_intro_and_corrected_portrait(self):
        source = {"src": str(self.path), "kind": "video", "hash": self.key, "offset": 0.1, "end": 4.1}
        scene = {"number": 1, "frames": 120, "sources": [{"kind": "photo"}, source]}
        plan = {"fps": 30, "scenes": [scene]}
        keep = self.root / "keep.json"
        keep.write_text(json.dumps({"moments": [{"sha256": self.key, "start_s": 17, "end_s": 30}]}))
        path = self.root / "cut-list.json"
        path.write_text(json.dumps(plan))
        with contextlib.redirect_stdout(io.StringIO()) as result:
            self.assertEqual(action.main([str(path), "--keep", str(keep)]), 2)
        self.assertEqual(json.loads(result.getvalue())["moments"][0]["status"], "missing")
        scene.update(
            frames=720,
            speed_segments=[
                {"src_frame": a, "source_end_exclusive": b, "step": step}
                for a, b, step in [(0, 75, 1), (75, 383, 3), (383, 925, 1)]
            ],
        )
        source.update(offset=0, end=30.826)
        checked = action.check(plan, [self.moment, Moment(self.key, 70, 120)])
        self.assertEqual([m["status"] for m in checked["moments"]], ["covered", "retimed"])
        scene["frames"] -= 1
        with self.assertRaises(ValueError):
            action.check(plan, [self.moment])

    def test_trimmed_reordered_and_wrong_identity(self):
        clips = [action.Take(self.path, self.key, a, b) for a, b in [(600, 900), (510, 600)]]
        self.assertEqual(action.coverage(clips, self.moment), "partial")
        self.assertEqual(action.coverage(clips, Moment("b" * 64, 510, 900)), "missing")
        self.assertEqual(action.coverage(clips, Moment(self.key, 900, 910)), "missing")
        self.assertEqual(action.coverage(clips, Moment(self.key, 600, 900)), "covered")

    def test_exact_boundaries_and_malformed_entries(self):
        def parse(a, b):
            return parse_moments({"moments": [{"sha256": self.key, "start_s": a, "end_s": b}]})[0]

        self.assertEqual(parse(16.999, 29.999), Moment(self.key, 509, 900))
        for bad in [(True, 2), (1, 1), (2, 1), (0, float("inf")), (0, float("nan")), (-1, 1)]:
            with self.assertRaises(ValueError):
                parse(*bad)
        with self.assertRaises(ValueError):
            parse_moments({"moments": []})

    def test_reservations_in_two_sources_and_deficits(self):
        cache = TripCache(self.root)
        a = Source(self.path, 1, 1, 1200, False, self.key)
        b = Source(self.folder / "z.mp4", 1, 1, 1200, True, "b" * 64)
        cache.catalog = (a, b)
        cache.moments = (self.moment, Moment(self.key, 650, 910), Moment(b.sha256, 0, 100))
        for target in (500, 501, 1800, 2399, 2400):
            plan = cache.local_cut(target).to_dict()
            self.assertEqual(plan["scenes"][-1]["timeline_out_frame"], target)
            self.assertTrue(
                all(r["status"] == "covered" for r in action.check(plan, cache.moments)["moments"])
            )
        with self.assertRaisesRegex(ValueError, "exceed"):
            cache.local_cut(499)
        cache.catalog = (a,)
        with self.assertRaisesRegex(ValueError, "missing or changed"):
            cache.local_cut(600)
        cache.moments = (Moment(self.key, 600, 1201),)
        with self.assertRaisesRegex(ValueError, "beyond"):
            cache.local_cut(600)

    def test_undecided_trips_keep_same_temporal_bins(self):
        self.assertEqual(
            sample_windows(18000, 1800), [(1350 + i * 3000, 1650 + i * 3000) for i in range(6)]
        )

    def test_sustained_motion_after_opening_and_unstable_camera(self):
        scores = [[1, 0.9] for _ in range(185)]
        scores[114:162] = [[45, 0.9]] * 48
        scores[42:74] = [[110, 0.2]] * 32
        scores[100] = [120, 0.9]
        review = motion.suggestions(scores, 0, 925, [(3, 123)])
        self.assertEqual(len(review), 1)
        self.assertLessEqual(review[0][0], 570)
        self.assertGreaterEqual(review[0][1], 810)
        self.assertEqual(motion.suggestions(scores, 0, 925, [(510, 900)]), [])
        self.assertEqual(motion.contexts(925, [(3, 123)]), [(0, 925)])
        self.assertEqual(motion.contexts(7200, [(1800, 5400)]), [(900, 2700), (4500, 6300)])

    def test_cache_corruption_and_changed_source(self):
        import sys
        from types import SimpleNamespace

        self.path.write_bytes(b"stub")
        key = hash_file(self.path)
        probe = SimpleNamespace(duration_frames=925)
        args = (self.path, key, [(3, 123)], self.root / "cache", "ffmpeg", "ffprobe")
        with (
            patch.dict(sys.modules, cv2=SimpleNamespace(__version__="stub")),
            patch.object(motion, "_probe_video", return_value=probe),
            patch.object(motion, "_decode", return_value=[[0, 0]] * 184) as decode,
        ):
            self.assertEqual(motion.scan(*args)["reused_windows"], 0)
            self.assertEqual(motion.scan(*args)["reused_windows"], 1)
            next(args[3].glob("*.json")).write_text("{")
            self.assertEqual(motion.scan(*args)["reused_windows"], 0)
            self.path.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "Changed video"):
                motion.scan(*args)
            self.assertEqual(decode.call_count, 2)

    def test_reject_pins_without_source_or_with_filters(self):
        keep = self.root / "keep.json"
        keep.write_text(json.dumps({"moments": [{"sha256": self.key, "start_s": 17, "end_s": 30}]}))
        job = self.root / "job"
        args = ["--source", str(self.folder), "--work", str(job), "--keep", str(keep), "--index-only"]
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(trip.main(args + ["--outfit", "A=blue jacket"]), 1)
            self.assertIn("--keep", err.getvalue())
            self.assertFalse(job.exists())
            self.assertEqual(trip.main(args), 1)
            self.assertIn("missing or changed", err.getvalue())

    @unittest.skipUnless(os.environ.get("VC_MOTION") == "1", "requires OpenCV")
    def test_real_flow_separates_independent_motion_from_pan(self):
        import numpy as np

        rng = np.random.default_rng(46)
        base = rng.integers(25, 220, (384, 384), dtype=np.uint8)
        subject = rng.integers(0, 255, (84, 84), dtype=np.uint8)
        frame = base.copy()
        frame[120:204, 80:164] = subject
        pan = np.roll(frame, 4, axis=1)
        moving = np.roll(base, 4, axis=1)
        moving[120:204, 91:175] = subject
        still_score, _ = motion._movement(frame, pan)
        subject_score, stability = motion._movement(frame, moving)
        self.assertGreaterEqual(stability, 0.5)
        self.assertGreater(subject_score, max(12, still_score * 2))
