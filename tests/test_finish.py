"""Delivery must never restore audio outside approved ranges."""

import array
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from video_composer.finish import finish, parse_recipe
from video_composer.preflight import DEFAULT_FFMPEG, DEFAULT_FFPROBE
from video_composer.verify import hash_file

FF = shutil.which("ffmpeg") or DEFAULT_FFMPEG
PROBE = shutil.which("ffprobe") or DEFAULT_FFPROBE


class RecipeTests(unittest.TestCase):
    def test_unsupported_destination_stops_before_encoding(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "film.mp4"
            source.touch()
            recipe = root / "recipe.json"
            recipe.write_text('{"original": []}')
            output = root / "viewing-copy.mp4"
            video = dict(codec_type="video", avg_frame_rate="30/1", nb_frames="120", height=180)
            with (
                patch("video_composer.finish.probe", return_value={"streams": [video]}),
                patch("video_composer.finish.os.link", side_effect=OSError("unsupported")),
                patch("video_composer.finish.subprocess.run") as encode,
                self.assertRaisesRegex(ValueError, "hard links"),
            ):
                finish(source, output, recipe)
            encode.assert_not_called()
            self.assertEqual(set(root.iterdir()), {recipe, source})

    def test_soundtrack_blocks_all_originals_by_default(self):
        self.assertEqual(parse_recipe({"music": "local.wav"}, 10, Path("film.mp4"))[0], [])
        self.assertIsNone(parse_recipe({"transitions": [2]}, 10, Path("film.mp4"))[0])

    def test_fail_closed_on_bad_ranges_and_unrecognized_cues(self):
        bad = [
            {"original": v}
            for v in (
                None,
                True,
                [[-1, 2]],
                [[1, 3], [2, 4]],
                [[3, 2]],
                [[0, float("nan")]],
                [[0, 11]],
                [[False, 4]],
                [[0.5]],
            )
        ]
        bad += [
            {"transitions": [0.01]},
            {"transitions": [3, 3.1]},
            {"music": None},
            {"level_audio": 1},
            {"level_audio": False},
            {"reactions": [{"at": 2, "activity": "fall"}]},
            {"origina1": []},
        ]
        for recipe in bad:
            with self.subTest(recipe=recipe), self.assertRaises(ValueError):
                parse_recipe(recipe, 10, Path("film.mp4"))

    def test_labels_skip_falls_and_limit_reaction_frequency(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "film.mp4"
            source.with_name("shots.csv").write_text(
                "name,timeline_seconds,duration_seconds\nFall,0,3\nSnowfall,3,6\nSummit,10,3\nBack on skis,30,5\n"
            )
            events = parse_recipe({"reactions": "auto"}, 40, source)[2]
            self.assertEqual([e["activity"] for e in events], ["snowfall", "recovery"])

    def test_basic_composer_labels(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "first-film.mp4"
            source.with_name("cut-list.json").write_text(
                json.dumps(
                    {
                        "scenes": [
                            {
                                "timeline_in_frame": 0,
                                "timeline_out_frame": 180,
                                "source_path": "back-on-skis.mp4",
                            }
                        ]
                    }
                )
            )
            self.assertEqual(parse_recipe({"reactions": "auto"}, 6, source)[2][0]["activity"], "recovery")


@unittest.skipUnless(Path(FF).is_file() and Path(PROBE).is_file(), "FFmpeg required")
class RenderTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.src = self.root / "first-film.mp4"
        self.recipe = self.root / "recipe.json"
        self.out = self.root / "finished.mp4"
        self.ff(
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x180:rate=30:duration=4",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=330:sample_rate=48000:duration=4",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            self.src,
        )
        self.ff("-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", "1", self.root / "quiet.wav")

    def ff(self, *args):
        return subprocess.check_output([FF, "-v", "error", "-nostdin", "-n", *map(str, args)])

    def render(self, recipe):
        self.recipe.write_text(json.dumps(recipe))
        return finish(self.src, self.out, self.recipe, FF, PROBE)

    def audio(self, p):
        return array.array("f", self.ff("-i", p, "-vn", "-ar", "48000", "-ac", "1", "-f", "f32le", "-"))

    def test_music_only_no_leaks_and_no_overwrite(self):
        digest = hash_file(self.src)
        self.render({"music": "quiet.wav"})
        self.assertLess(max(map(abs, self.audio(self.out))), 1e-5)
        self.assertEqual(digest, hash_file(self.src))
        with self.assertRaises(FileExistsError):
            self.render({"original": []})

    def test_approved_windows_and_exact_frames(self):
        recipe = {"music": "quiet.wav", "original": [[0.5, 1.4], [2, 3]], "transitions": [1.5, 3.25]}
        self.assertEqual(self.render(recipe)["frames"], 120)
        a = self.audio(self.out)
        for i, want in enumerate([False, True, False, True, True, False]):
            start = [0.05, 0.7, 1.55, 2.1, 2.6, 3.3][i]
            peak = max(map(abs, a[int(start * 48000) : int((start + 0.2) * 48000)]))
            self.assertEqual(peak > 0.01, want)

    def test_original_only_and_source_lock(self):
        with self.assertRaises(ValueError):
            self.render({"original": [[1, 2]], "source_sha256": "wrong"})
        self.assertFalse(self.out.exists())
        self.render({"original": [[1, 2]], "source_sha256": hash_file(self.src)})
        a = self.audio(self.out)
        self.assertLess(max(map(abs, a[:40000])), 1e-5)
        self.assertGreater(max(map(abs, a[60000:80000])), 0.02)

    def test_visual_only_preserves_audio(self):
        self.render({"transitions": [2]})
        self.assertEqual(self.audio(self.src), self.audio(self.out))

    def test_leveling_respects_allowlist_and_fades_at_the_cut(self):
        self.src.with_name("cut-list.json").write_text(json.dumps({
            "fps": 30, "scenes": [
                {"timeline_in_frame": 0, "timeline_out_frame": 60},
                {"timeline_in_frame": 60, "timeline_out_frame": 120},
            ],
        }))
        result = self.render({"level_audio": True, "original": [[0.5, 3.5]]})
        self.assertEqual(len(result["scene_gains_db"]), 2)
        samples = self.audio(self.out)
        self.assertLess(max(map(abs, samples[:20000])), 1e-5)
        self.assertLess(max(map(abs, samples[175000:])), 1e-5)
        self.assertLess(max(map(abs, samples[95900:96100])), 0.015)
        self.assertGreater(max(map(abs, samples[48000:49000])), 0.02)

    def test_leveling_never_restores_a_muted_track(self):
        self.render({"level_audio": True, "original": []})
        self.assertFalse(any(self.audio(self.out)))

    def test_leveling_with_wrong_cut_fails_closed(self):
        self.src.with_name("cut-list.json").write_text(json.dumps({
            "fps": 30, "scenes": [{"timeline_in_frame": 0, "timeline_out_frame": 50}],
        }))
        with self.assertRaisesRegex(ValueError, "match"):
            self.render({"level_audio": True})
        self.assertFalse(self.out.exists())
