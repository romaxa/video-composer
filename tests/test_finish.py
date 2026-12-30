"""Delivery must never restore audio outside approved ranges."""

import array
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from video_composer.finish import finish, parse_recipe, probe
from video_composer.preflight import DEFAULT_FFMPEG, DEFAULT_FFPROBE
from video_composer.verify import hash_file

FF = shutil.which("ffmpeg") or DEFAULT_FFMPEG
PROBE = shutil.which("ffprobe") or DEFAULT_FFPROBE


class RecipeTests(unittest.TestCase):
    def test_probe_keeps_private_tool_diagnostics_out_of_terminal(self):
        with patch("video_composer.finish.subprocess.check_output", return_value=b"{}") as check:
            probe("ffprobe", Path("private.mp4"))
        self.assertEqual(check.call_args.kwargs["stderr"], subprocess.PIPE)

    def test_unsupported_destination_stops_before_encoding(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "film.mp4"
            source.touch()
            recipe = root / "recipe.json"
            recipe.write_text('{"original": []}')
            output = root / "viewing-copy.mp4"
            video = {"codec_type": "video", "avg_frame_rate": "30/1", "nb_frames": "120", "height": 180}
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
            {"original": [], "music_sha256": "a" * 64},
            {"music": "track.mp3", "music_sha256": "bad"},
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

    def test_music_lock_rejects_wrong_or_changed_file(self):
        recipe = {"music": "quiet.wav", "music_sha256": "0" * 64}
        with self.assertRaisesRegex(ValueError, "music_sha256"):
            self.render(recipe)
        with (
            patch("video_composer.finish.hash_file", side_effect=["0" * 64, "1" * 64]),
            self.assertRaisesRegex(ValueError, "changed during"),
        ):
            self.render(recipe)
        self.assertFalse(self.out.exists())

    def test_decode_failure_does_not_publish_a_padded_mix(self):
        track = self.root / "damaged.flac"
        self.ff("-f", "lavfi", "-i", "anoisesrc=d=4:c=pink:s=1", track)
        data = bytearray(track.read_bytes())
        middle = len(data) // 2
        data[middle:middle + 8192] = bytes(8192)
        track.write_bytes(data)
        with self.assertRaises(subprocess.CalledProcessError) as exc:
            self.render({"music": track.name})
        self.assertIn("-xerror", exc.exception.cmd)
        self.assertTrue(exc.exception.stderr)
        self.assertFalse(self.out.exists())

    def test_short_decode_cannot_pass_on_metadata_alone(self):
        def overstated(tool, path):
            info = probe(tool, path)
            if Path(path).name == "quiet.wav":
                info["streams"][0]["duration"] = "4.0"
            return info

        with (
            patch("video_composer.finish.probe", side_effect=overstated),
            self.assertRaisesRegex(ValueError, "mix length"),
        ):
            self.render({"music": "quiet.wav"})
        self.assertFalse(self.out.exists())

    def native_source(self, frames):
        self.src = self.root / "native.mp4"
        self.ff("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30000/1001",
                "-frames:v", frames, "-an", "-c:v", "libx264", self.src)

    def test_native_rate_preserves_picture_and_loops_audio_with_cover_art(self):
        self.native_source(127)
        seconds = 127 * 1001 / 30000

        def picture(path):
            return self.ff("-i", path, "-map", "0:v:0", "-c:v", "copy", "-f", "hash", "-")

        for suffix, codec in (("mp3", "libmp3lame"), ("m4a", "aac")):
            with self.subTest(suffix=suffix):
                track = self.root / ("test." + suffix)
                self.out = self.root / (suffix + ".mp4")
                self.ff("-f", "lavfi", "-i", "sine=frequency=330:sample_rate=44100:duration=1",
                        "-f", "lavfi", "-i", "color=blue:s=64x64:d=0.04",
                        "-map", "0:a", "-map", "1:v", "-c:a", codec, "-c:v", "mjpeg",
                        "-disposition:v:0", "attached_pic", track)
                self.assertTrue(any(s["disposition"]["attached_pic"] for s in probe(PROBE, track)["streams"]))
                self.render({"music": track.name, "music_sha256": hash_file(track), "music_db": -6,
                             "source_sha256": hash_file(self.src)})
                video, audio = probe(PROBE, self.out)["streams"]
                self.assertEqual(video["avg_frame_rate"], "30000/1001")
                self.assertEqual(int(video["nb_frames"]), 127)
                self.assertEqual(picture(self.src), picture(self.out))
                self.assertAlmostEqual(float(audio["duration"]), seconds, delta=0.025)
                pcm = self.audio(self.out)
                # The tone is still present after two loops and attenuates near the end.
                # Measure average power, as AAC can overshoot at individual loop boundaries.
                middle = (sum(x * x for x in pcm[96000:120000]) / 24000) ** 0.5
                self.assertAlmostEqual(middle, 0.043, delta=0.009)
                self.assertLess(max(map(abs, pcm[int((seconds - 0.08) * 48000):])), middle * 0.2)

    def test_native_rate_rejects_frame_based_features_before_sampling(self):
        self.native_source(120)
        for recipe in ({"reactions": "auto"}, {"transitions": [2]}, {"level_audio": True}):
            with self.subTest(recipe=recipe), self.assertRaisesRegex(ValueError, "30 fps"):
                self.render(recipe)
        self.assertFalse(self.out.exists())

    def test_subsecond_movie_does_not_need_an_extra_fade_tail(self):
        self.native_source(17)
        self.render({"music": "quiet.wav"})
        self.assertAlmostEqual(float(probe(PROBE, self.out)["streams"][1]["duration"]),
                               17 * 1001 / 30000, delta=0.025)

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

    def test_delayed_camera_sound_uses_movie_time_for_approved_windows(self):
        for rate in ("30", "30000/1001"):
            with self.subTest(rate=rate):
                self.src = self.root / ("delayed-" + rate.split("/")[0] + ".mp4")
                self.out = self.root / ("mix-" + self.src.name)
                self.ff("-f", "lavfi", "-i", f"color=black:s=320x180:r={rate}:d=4",
                        "-itsoffset", "1", "-f", "lavfi", "-i", "anoisesrc=d=3:r=48000:s=42",
                        "-c:v", "libx264", "-c:a", "aac", self.src)
                audio = probe(PROBE, self.src)["streams"][1]
                self.assertAlmostEqual(float(audio["start_time"]), 1, delta=0.03)
                self.render({"original": [[0, 0.8], [1.2, 1.7], [3.4, 3.8]]})
                samples = self.audio(self.out)
                self.assertLess(max(map(abs, samples[:48000])), 1e-5)
                self.assertGreater(max(map(abs, samples[63000:71000])), 0.02)
                self.assertLess(max(map(abs, samples[90000:144000])), 1e-5)
                self.assertGreater(max(map(abs, samples[169000:176000])), 0.02)

    def test_delayed_picture_rejected_before_any_mix(self):
        delayed = self.root / "delayed.mp4"
        self.ff("-itsoffset", "1", "-i", self.src, "-i", self.src,
                "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", delayed)
        self.src = delayed
        for options in ({"original": [[0, 1]]}, {"music": "quiet.wav"}):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, "first picture"):
                self.render(options)
        self.assertFalse(self.out.exists())

    def test_shifted_mix_is_rejected_before_publication(self):
        def shifted(tool, path):
            info = probe(tool, path)
            if Path(path).name == "movie.mp4":
                info["streams"][1]["start_time"] = "0.25"
            return info

        with (
            patch("video_composer.finish.probe", side_effect=shifted),
            self.assertRaisesRegex(ValueError, "different times"),
        ):
            self.render({"music": "quiet.wav"})
        self.assertFalse(self.out.exists())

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
