"""Annotation planning uses a mocked loopback client and synthetic thumbnails."""
from __future__ import annotations

import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from video_composer import annotation_vision as av
from video_composer import vision_provider as vp
from video_composer.preflight import DEFAULT_FFMPEG


def suggestion(**changes):
    data = {"choice": "a", "title": "Still waters", "topic": "water", "corner": "bottom-right", "confidence": 0.9}
    return {**data, **changes}


def reply(result):
    return {"model": "fixture", "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(result)}}]}


class AnnotationVision(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="suggest-")
        self.addCleanup(tmp.cleanup)
        self.movie = Path(tmp.name) / "private-clip.mp4"
        self.profile = Path(tmp.name) / "vision.json"
        self.data = {"scope": "local", "origin": "http://127.0.0.1:9999", "model": "fixture", "backend": "ollama",
                         "revision": "a"*64, "local_only": True, "format": "json_schema"}
        self.profile.write_text(json.dumps(self.data))
        self.tags = {"models": [{"name": "fixture", "digest": "a"*64}]}
        self.probes = [self.tags, reply({"black_id": "p1"}), reply({"black_id": "p2"})]
        cal = patch.object(vp, "calibration", return_value=[b"black", b"test"])
        request = patch.object(vp.VisionClient, "request")
        self.calibration, self.request = cal.start(), request.start()
        self.addCleanup(cal.stop)
        self.addCleanup(request.stop)

    def plan(self, seconds=12, style="cinematic", calls=5):
        return av.generate_cues(self.movie, seconds, style, self.profile, "ffmpeg", calls)

    def test_invalid_settings_and_nonlocal_profiles_never_sample_or_connect(self):
        with patch.object(av, "_sample") as sample:
            for settings in ({"calls": 2}, {"style": "unknown"}, {"seconds": float("nan")}):
                with self.assertRaises(vp.VisionError):
                    self.plan(**settings)
            for update in ({"scope": "lan", "origin": "http://192.168.2.10:9999"},
                           {"backend": "llama-swap"}, {"local_only": False},
                           {"origin": "http://localhost:9999"}, {"model": "fixture-cloud"}):
                self.profile.write_text(json.dumps({**self.data, **update}))
                with self.assertRaises(vp.VisionError):
                    self.plan()
            self.request.assert_not_called()
            sample.assert_not_called()
            self.calibration.assert_not_called()

    def test_bad_pin_or_calibration_stops_before_thumbnails(self):
        with patch.object(av, "_sample") as sample:
            for responses in ([{"models": []}], [self.tags, reply({"black_id": "p2"})]):
                self.request.side_effect = responses
                with self.assertRaises(vp.VisionError):
                    self.plan()
            sample.assert_not_called()

    def test_schema_positions_and_output(self):
        self.request.side_effect = self.probes + [
            reply(suggestion(choice="b")),
            reply(suggestion(title="A quiet street", topic="neighborhood")),
            reply(suggestion(choice="skip", title="")),
        ]
        with patch.object(av, "_sample", return_value=b"image") as sample:
            cues = self.plan(60)
        self.assertEqual(cues, [
            {"at": 8.4, "duration": 3, "title": "Still waters", "emoji": "🌊", "corner": "bottom-right"},
            {"at": 20.4, "duration": 3, "title": "A quiet street", "emoji": "🏘️", "corner": "bottom-right"},
        ])
        self.assertEqual(sample.call_count, 12)
        self.assertEqual(self.request.call_count, 6)
        payload = json.loads(self.request.call_args.args[-1])
        schema = payload["response_format"]["json_schema"]["schema"]
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(schema["properties"]["choice"]["enum"], ["a", "b", "skip"])
        self.assertEqual(payload["reasoning_effort"], "none")
        self.assertNotIn(self.movie.name, json.dumps(payload))
        self.assertNotIn(self.data["revision"], json.dumps(payload))
        self.assertEqual(len(av.EMOJI), len(set(av.EMOJI)))

    def test_dedupe_confidence_and_style(self):
        self.profile.write_text(json.dumps(dict(self.data, format="json_object")))
        self.request.side_effect = self.probes + [
            reply(suggestion()), reply(suggestion(title="More waves")),
            reply(suggestion(title="Still Waters!", topic="canoe")),
            reply(suggestion(title="Sunset", confidence=0.3)),
            reply(suggestion(title="Kayak", topic="canoe")),
        ]
        with patch.object(av, "_sample", return_value=b"image"):
            cues = self.plan(90, "playful", 7)
        self.assertEqual([c["title"] for c in cues], ["Still waters", "Kayak"])
        payload = json.loads(self.request.call_args.args[-1])
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertIn("playful", str(payload))

    def test_untrusted_reply_rejected(self):
        for data in (suggestion(choice="b"), suggestion(path="anything"), suggestion(topic=["water"]),
                     suggestion(title="GPS 555"), suggestion(title="a" * 57), suggestion(title="bad\nline"),
                     suggestion(title="http://example.org"), suggestion(confidence=True),
                     suggestion(corner="center"), suggestion(topic="unsure"), None):
            with self.assertRaises(vp.VisionError):
                av._validate(data, [0], 3000)

    def test_short_clip_and_limited_budget(self):
        self.request.side_effect = self.probes + [reply(suggestion())]
        with patch.object(av, "_sample", return_value=b"image") as sample:
            cues = self.plan(1.25, "minimal", 3)
        self.assertEqual(cues[0]["at"] + cues[0]["duration"], 1.25)
        self.assertEqual(sample.call_count, 2)
        self.request.side_effect = self.probes + [reply(suggestion()), reply(suggestion(title="Sun", topic="sun"))]
        with patch.object(av, "_sample", return_value=b"image"):
            cues = self.plan(300, "travel", 4)
        self.assertEqual(cues[1]["at"], 150.4)

    def test_retry_cannot_exceed_limit(self):
        self.request.side_effect = self.probes + [vp.VisionError("temporary_failure")]
        with patch.object(av, "_sample", return_value=b"image"), patch.object(vp.time, "sleep"), \
                self.assertRaisesRegex(vp.VisionError, "budget_exhausted"):
            self.plan(calls=3)
        self.assertEqual(self.request.call_count, 4)  # One tags check, three inference requests.

    def test_successful_retry_keeps_earlier_cues_when_budget_is_spent(self):
        self.request.side_effect = self.probes + [vp.VisionError("temporary_failure"), reply(suggestion())]
        with (patch.object(av, "_sample", return_value=b"image") as sample, patch.object(vp.time, "sleep"),
              redirect_stderr(io.StringIO()) as warning):
            cues = self.plan(seconds=60, calls=4)
        self.assertEqual([c["title"] for c in cues], ["Still waters"])
        self.assertEqual(self.request.call_count, 5)  # Tags, two probes, two attempts.
        self.assertEqual(sample.call_count, 4)  # Only the first window was sampled.
        self.assertIn("1 of 2", warning.getvalue())

    def test_failed_last_call_preserves_cues_without_an_extra_retry(self):
        for reason in ("temporary_failure", "connection_timeout", "connection_failed"):
            self.request.reset_mock()
            self.request.side_effect = self.probes + [reply(suggestion()), vp.VisionError(reason)]
            with (self.subTest(reason=reason), patch.object(av, "_sample", return_value=b"image"),
                  patch.object(vp.time, "sleep"), redirect_stderr(io.StringIO()) as warning):
                cues = self.plan(seconds=45, calls=4)
                self.assertEqual([c["title"] for c in cues], ["Still waters"])
                self.assertEqual(self.request.call_count, 5)  # Tags, two probes, two windows.
                self.assertIn("1 of 2", warning.getvalue())
                self.assertNotIn(self.movie.name, warning.getvalue())
                self.assertNotIn("Still waters", warning.getvalue())

    def test_failed_last_call_does_not_mask_empty_or_invalid_results(self):
        for previous, final, reason in (
            (suggestion(choice="skip"), vp.VisionError("temporary_failure"), "budget_exhausted"),
            (suggestion(), vp.VisionError("http_error"), "http_error"),
            (suggestion(), reply(suggestion(topic="unknown")), "invalid_annotation"),
        ):
            self.request.side_effect = self.probes + [reply(previous), final]
            with (self.subTest(reason=reason), patch.object(av, "_sample", return_value=b"image"),
                  patch.object(vp.time, "sleep"), self.assertRaisesRegex(vp.VisionError, reason)):
                self.plan(seconds=45, calls=4)

    def test_photo_metadata_and_failed_seek_do_not_reach_model(self):
        self.request.side_effect = self.probes
        with patch.object(av.subprocess, "check_output", return_value=b"\xff\xd8\xff\xe1X\xff\xd9") as convert:
            with self.assertRaisesRegex(vp.VisionError, "invalid_annotation_sample"):
                self.plan()
            command = convert.call_args.args[0]
            self.assertEqual(command[command.index("-protocol_whitelist") + 1], "file")
            self.assertEqual(command[command.index("-map_metadata") + 1], "-1")
            convert.side_effect = subprocess.TimeoutExpired("private", 30)
            with self.assertRaisesRegex(vp.VisionError, "annotation_sample_failed"):
                av._sample("ffmpeg", self.movie, 0)
        self.assertEqual(self.request.call_count, 3)

    @unittest.skipUnless(Path(DEFAULT_FFMPEG).is_file(), "requires FFmpeg")
    def test_synthetic_ntsc_movie(self):
        subprocess.run([DEFAULT_FFMPEG, "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                        "testsrc2=s=320x180:r=30000/1001", "-t", "3", "-an", "-c:v", "mpeg4",
                        str(self.movie)], check=True, timeout=30)
        self.request.side_effect = self.probes + [reply(suggestion())]
        cues = av.generate_cues(self.movie, 3.003, "travel", self.profile, DEFAULT_FFMPEG, 3)
        self.assertLessEqual(cues[0]["at"] + cues[0]["duration"], 3.003)
