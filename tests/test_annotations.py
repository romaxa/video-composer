"""Viewing-copy contracts using synthetic media only."""

import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from fractions import Fraction
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

from video_composer import annotations as a
from video_composer import trip


def plan(sha="a" * 64):
    return {
        "schema_version": 1,
        "source_sha256": sha,
        "style": "cinematic",
        "cues": [
            {"at": 0.5, "duration": 1, "title": "On the water", "emoji": "🌊", "subtitle": "July"},
            {"at": 2, "duration": 1.5, "title": "The hills", "emoji": "🌲", "corner": "top-right"},
        ],
    }


class AnnotationTest(unittest.TestCase):
    def check(self, data, mode="both"):
        return a.validate_plan(data, "a" * 64, 120, Fraction(30000, 1001), mode)

    def test_layers_have_no_side_effects(self):
        p = plan()
        self.assertEqual(self.check(p, "titles")[0]["emoji"], "")
        badge = self.check(p, "emoji")[0]
        self.assertEqual((badge["title"], badge["subtitle"]), ("", ""))
        self.assertEqual((badge["start"], badge["end"]), (15, 45))
        self.assertEqual(p, plan())
        self.assertEqual(a.annotate("missing", "missing", mode="off"), {"status": "off"})

    def test_unsafe_or_mistimed_cues(self):
        with self.assertRaisesRegex(ValueError, "different movie"):
            self.check(plan("b" * 64))
        for change in (
            {"at": True},
            {"at": 1},
            {"duration": 7},
            {"at": float("nan")},
            {"at": -1},
            {"title": "bad\ntext"},
            {"title": "a" * 57},
            {"emoji": "not a glyph"},
            {"corner": "any"},
            {"extra": True},
        ):
            p = plan()
            p["cues"][1].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.check(p)

    def test_generate_then_edit_does_not_contact_model_again(self):
        with (
            tempfile.TemporaryDirectory() as d,
            patch("video_composer.annotation_vision.generate_cues") as generate,
        ):
            root = Path(d)
            original = root / "source.mp4"
            original.write_bytes(b"original")
            target = root / "annotated.mp4"
            generate.return_value = plan()["cues"]
            media = {
                "streams": [
                    {
                        "codec_type": "video",
                        "nb_frames": 120,
                        "avg_frame_rate": "30/1",
                        "r_frame_rate": "30/1",
                        "width": 640,
                        "height": 360,
                        "pix_fmt": "yuv420p",
                    }
                ]
            }
            with patch.object(a, "probe", return_value=media):
                result = a.annotate(
                    original, target, mode="both", plan_only=True, profile=root / "model.json"
                )
                self.assertEqual(result["status"], "planned")
                self.assertFalse(target.exists())
                path = Path(result["plan"])
                data = json.loads(path.read_text())
                data["cues"][0]["title"] = "A new title"
                path.write_text(json.dumps(data))
                with self.assertRaisesRegex(ValueError, "Preserve"):
                    a.annotate(original, target, mode="both", profile=root / "model.json")
                original.write_bytes(b"changed")
                with self.assertRaisesRegex(ValueError, "different movie"):
                    a.annotate(original, target, mode="both", plan_path=path)
                generate.assert_called_once()
                self.assertFalse(target.exists())

    def test_trip_resume_is_opt_in_and_preserves_the_job(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            report = {
                "status": "verified",
                "mp4_path": str(root / "first-film.mp4"),
                "osp_path": "project.osp",
            }
            with (
                patch.object(trip, "execute", side_effect=lambda *a, **k: report.copy()),
                patch.object(trip, "brief_report", return_value={}),
                patch.object(a, "deliver") as run,
                redirect_stdout(io.StringIO()) as output,
            ):
                run.return_value = {"cues": 2}
                args = ["--resume", d, "--summary"]
                self.assertEqual(trip.main(args), 0)
                run.assert_not_called()
                self.assertEqual(
                    trip.main(args + ["--annotations", "both", "--annotation-profile", "local.json"]), 0
                )
                run.assert_called_once()
                self.assertNotIn(d, output.getvalue())
                self.assertEqual(run.call_args.args[2], root / "annotations-001/annotated.mp4")

    def test_delayed_picture_and_shifted_audio_do_not_verify(self):
        video = {
            "codec_type": "video", "nb_frames": 120, "avg_frame_rate": "30/1", "r_frame_rate": "30/1",
            "width": 640, "height": 360, "pix_fmt": "yuv420p", "start_time": "0",
        }
        audio = {
            "codec_type": "audio", "codec_name": "aac", "sample_rate": "48000", "channels": 2,
            "start_time": "0.25", "duration": "3.75",
        }
        with self.assertRaisesRegex(ValueError, "movie clock"):
            a._media({"format": {"start_time": "0"}, "streams": [dict(video, start_time="1"), audio]})
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            src, out, cues = root / "source.mp4", root / "out.mp4", root / "annotations.json"
            src.write_bytes(b"original")
            cues.write_text(json.dumps(plan(a.hash_file(src))))
            for change in ({"start_time": "0"}, {"duration": "1"}):
                before = {"streams": [video, audio]}
                after = {"streams": [video, dict(audio, **change)]}
                with self.subTest(change=change), patch.object(a, "probe", side_effect=[before, after]), \
                        patch.object(a, "_render"), self.assertRaisesRegex(ValueError, "audio timing"):
                    a.annotate(src, out, mode="titles", plan_path=cues)
                self.assertFalse(out.exists())

    def test_render_does_not_print_private_tool_errors(self):
        with patch("video_composer.annotation_tile.render_tile"), patch.object(a.subprocess, "run") as run:
            a._render(Path("source.mp4"), Path("movie.mp4"), (120, Fraction(30), 640, 360, []),
                      self.check(plan()), "minimal", "ffmpeg", "libx264")
        self.assertEqual(run.call_args.kwargs["stderr"], subprocess.PIPE)


@unittest.skipUnless(
    find_spec("PIL") and Path(a.DEFAULT_FFMPEG).is_file() and Path(a.DEFAULT_FFPROBE).is_file(),
    "optional Pillow and FFmpeg",
)
class AnnotationRender(unittest.TestCase):
    def test_ntsc_real_frames_audio_positions_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            src, out, cues = root / "source.mp4", root / "out.mp4", root / "annotations.json"
            subprocess.run(
                [
                    a.DEFAULT_FFMPEG,
                    "-nostdin",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=black:s=512x288:r=30000/1001:d=4",
                    "-f",
                    "lavfi",
                    "-i",
                    "anullsrc=r=48000:d=4",
                    "-c:v",
                    "libx264",
                    "-c:a",
                    "aac",
                    str(src),
                ],
                check=True,
            )
            sha = a.hash_file(src)
            data = plan(sha)
            data["cues"][0]["title"] = "It's [safe] %1, even here"
            cues.write_text(json.dumps(data))
            result = a.annotate(src, out, mode="titles", plan_path=cues)
            self.assertEqual(result["fps"], "30000/1001")
            self.assertEqual(result["topics"], ["🌊", "🌲"])
            self.assertEqual(result["frames"], 120)
            self.assertEqual(a.hash_file(src), sha)
            raw = subprocess.check_output(
                [
                    a.DEFAULT_FFMPEG,
                    "-v",
                    "error",
                    "-i",
                    str(out),
                    "-an",
                    "-vf",
                    "scale=128:72,format=gray",
                    "-f",
                    "rawvideo",
                    "-",
                ]
            )
            pixels = 128 * 72
            self.assertEqual(len(raw), 120 * pixels)
            for i in (0, 14, 45, 59, 105, 119):
                self.assertLess(max(raw[i * pixels : (i + 1) * pixels]), 15)
            for i, lower in [(30, True), (80, False)]:
                frame = raw[i * pixels : (i + 1) * pixels]
                top, bottom = max(frame[: pixels // 2]), max(frame[pixels // 2 :])
                self.assertGreater(bottom if lower else top, 60)
                self.assertLess(top if lower else bottom, 15)
            with self.assertRaisesRegex(ValueError, "fresh"):
                a.annotate(src, out, plan_path=cues, mode="titles")
