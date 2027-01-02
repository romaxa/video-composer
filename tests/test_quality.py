"""Synthetic screening, grouping and photo regressions. No personal footage."""

import json
import random
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from video_composer import quality, trip_media
from video_composer.archive import TripCache, read
from video_composer.model import Source
from video_composer.moments import Moment
from video_composer.preflight import DEFAULT_FFMPEG as FF
from video_composer.preflight import DEFAULT_FFPROBE as PROBE
from video_composer.verify import _boundary_observations, hash_file


def media(name, day=None, length=1800):
    return Source(Path(name), 100, 1, length, False, name[0] * 64, day)


class ScreeningTests(unittest.TestCase):
    def test_invalid_cached_measure_is_recomputed(self):
        from video_composer.archive import digest

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = media("a.mp4")
            args = FF, source, 0, 60, root
            with patch.object(subprocess, "check_output", return_value=bytes(quality.SIZE * 12)) as decode:
                expected = quality._inspect(*args)
                slot, = root.glob("screen-*.json")
                for field, value in (("samples", True), ("samples", 1), ("penalty", -1.0),
                                     ("flags", ["unknown"]), ("flags", [False])):
                    changed = dict(expected, **{field: value})
                    key = slot.stem[len("screen-"):]
                    slot.write_text(json.dumps(dict(key=key, result=changed, digest=digest([key, changed]))))
                    decode.reset_mock()
                    self.assertEqual(quality._inspect(*args), expected)
                    decode.assert_called_once()

    def test_partial_cover_freeze_and_blur(self):
        covered = bytes([5] * 2100 + [200] * 204)
        self.assertIn("dark", quality.measure(covered * 8)["flags"])
        self.assertNotIn("dark", quality.measure(covered + bytes([95] * 2304) * 8)["flags"])
        static = bytes([85] * 2304) * 9
        self.assertIn("frozen", quality.measure(static)["flags"])
        self.assertIn("soft", quality.measure(static)["flags"])

    def test_rapid_reversal_is_different_from_a_pan(self):
        rng = random.Random(42)
        pattern = [bytes(rng.randrange(255) for _ in range(128)) for _ in range(36)]

        def motion(offsets):
            return b"".join(row[x : x + 64] for x in offsets for row in pattern)

        self.assertIn("shake", quality.measure(motion([0, 3] * 5))["flags"])
        self.assertFalse(quality.measure(motion(range(0, 30, 3)))["flags"])

    def test_screen_avoids_dark_shot_keeps_protected_and_unique_ranges(self):
        def inspect(_, source, start, length, cache):
            return quality.measure(bytes([0 if start == 300 else 220] * 2304) * 8)

        with patch.object(quality, "_inspect", side_effect=inspect):
            result, audit = quality.screen(
                "tool", [media("a.mp4")], [(300, 600), (900, 1200)], [(970, 1000)], None
            )
        self.assertNotEqual(result[0], (300, 600))
        self.assertEqual(result[1], (900, 1200))
        self.assertLessEqual(result[0][1], result[1][0])
        self.assertEqual(sum(b - a for a, b in result), 600)
        self.assertEqual(audit["windows"][1]["reason"], "protected")

    def test_separate_groups_and_keep_without_date_rewriting(self):
        a, b, c = media("a.mov", 1), media("b.mp4", 3650, 2700), media("c.jpg", 3651, 90)
        pinned = [Moment(a.sha256, 0, 30)]
        chosen, info = trip_media.groups([a, b, c], "auto", [], 1800)
        self.assertEqual(chosen, [b, c])
        self.assertTrue(info["check_clock"])
        self.assertEqual(info["groups"][1]["photos"], 1)
        self.assertEqual(trip_media.groups([a, b], "auto", pinned, 1800)[0], [a])
        self.assertEqual(trip_media.groups([a, b], "all", [], 1800)[0], [a, b])
        self.assertEqual(trip_media.groups([a, b], "1", [], 1800)[0], [a])
        with self.assertRaises(ValueError):
            trip_media.groups([a, b], "2", pinned, 1800)
        with self.assertRaises(ValueError):
            trip_media.groups([a, b], "3", [], 1800)

    def test_undated_is_separate_and_nearby_days_stay_together(self):
        a, b, c = media("a.mov", 2), media("b.mp4", 9), media("c.mp4")
        result, details = trip_media.groups([a, b, c], "auto", [], 1800)
        self.assertEqual(result, [a, b])
        self.assertTrue(details["groups"][1]["undated"])
        self.assertFalse(details["check_clock"])

    def test_stills_allow_shortfalls_without_overwriting_reservations(self):
        photos = [media(f"a{i}.jpg", 1, 90) for i in range(30)]
        for available, protected, expected in [
            (0, 0, 1800),
            (2100, 0, 270),
            (1800, 1800, 0),
            (1750, 1750, 50),
            (1600, 1550, 250),
        ]:
            plan = trip_media.photo_plan(photos, 1800, available, protected)
            self.assertEqual(sum(n for _, n in plan), expected)
            self.assertEqual(len(set(s.path for s, _ in plan)), len(plan))

    @unittest.skipUnless(Path(FF).is_file() and Path(PROBE).is_file(), "FFmpeg required")
    def test_partial_cover_in_real_decode_and_cached_preview(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            video = root / "partial.mp4"
            subprocess.run(
                [
                    FF,
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=black:s=320x180:r=30:d=2,drawbox=w=32:h=180:color=white:t=fill",
                    "-c:v",
                    "libx264",
                    str(video),
                ],
                check=True,
            )
            _, dark, still = _boundary_observations(FF, video, 2)
            self.assertEqual(dark[0]["start_seconds"], 0)
            self.assertGreater(dark[0]["end_seconds"], 1.9)
            self.assertTrue(still)
            source = Source(video, 1, 1, 60, False, hash_file(video))
            result = quality._inspect(FF, source, 0, 60, root)
            self.assertIn("dark", result["flags"])
            with patch.object(subprocess, "check_output", side_effect=AssertionError):
                self.assertEqual(quality._inspect(FF, source, 0, 60, root), result)

    @unittest.skipUnless(Path(FF).is_file() and Path(PROBE).is_file(), "FFmpeg required")
    def test_jpeg_index_and_both_precise_render_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            src, dest = root / "pictures", root / "job"
            src.mkdir()
            dest.mkdir()
            path = src / "photo%02d.JPG"
            subprocess.run(
                [
                    FF,
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=s=180x320",
                    "-frames:v",
                    "1",
                    "-update",
                    "1",
                    str(path),
                ],
                check=True,
            )
            (src / "duplicate.jpeg").write_bytes(path.read_bytes())
            cache = TripCache(dest)
            cache.photo_mode = "motion"
            self.assertFalse(cache.index(src, PROBE))
            self.assertEqual(len(cache.photos), 1)
            self.assertEqual(len(read(dest / "index.json")["files"]), 2)
            for mode in ("still", "motion"):
                cut, evidence = trip_media.insert_photos(
                    None, [(cache.photos[0], 90)], 90, dest / mode, FF, mode
                )
                self.assertEqual(cut.target_frames, 90)
                self.assertFalse(cut.scenes[0].has_audio)
                self.assertEqual(evidence[0]["original"]["sha256"], hash_file(path))
                output = cut.scenes[0].source_path
                meta = json.loads(
                    subprocess.check_output(
                        [PROBE, "-v", "error", "-show_streams", "-of", "json", output]
                    )
                )
                self.assertEqual(meta["streams"][0]["nb_frames"], "90")
                self.assertEqual(len(meta["streams"]), 1)
                frames = subprocess.check_output(
                    [
                        FF,
                        "-v",
                        "error",
                        "-i",
                        output,
                        "-vf",
                        "scale=64:36,format=gray",
                        "-f",
                        "rawvideo",
                        "-",
                    ]
                )
                diff = sum(abs(a - b) for a, b in zip(frames[:2304], frames[-2304:])) / 2304
                self.assertEqual(diff > 1, mode == "motion")
