"""Synthetic tones and tag fixtures for local soundtrack measurement."""

import json
import math
import subprocess
import tempfile
import unittest
from array import array
from pathlib import Path
from unittest.mock import patch

from video_composer import music_analysis as music
from video_composer.preflight import DEFAULT_FFMPEG as FF
from video_composer.preflight import DEFAULT_FFPROBE as PROBE


class Measurements(unittest.TestCase):
    def test_pulsed_signal_and_tempo_octaves(self):
        for bpm in (60, 75, 90, 100, 120, 135, 160, 180):
            levels = [1.0 if (i * bpm / 6000) % 1 < 0.12 else 0.01 for i in range(1800)]
            estimate, confidence = music._tempo(levels)
            self.assertAlmostEqual(estimate, bpm, delta=1)
            self.assertGreater(confidence, 0.7)
        self.assertEqual(music._tempo([1.0] * 700), (None, 0.0))

    def test_signal_statistics_and_tag_priority(self):
        # Eight seconds of an unpitched square pulse every half second.
        pcm = array("h", [12000, -12000] * 400 + [0] * 3200) * 16
        raw = pcm.tobytes()
        measured = music._measure(raw, {})
        self.assertAlmostEqual(measured["db"], 20 * math.log10(12000 / 32768) + 10 * math.log10(0.2), places=2)
        self.assertAlmostEqual(measured["bpm"], 120, delta=1)
        self.assertEqual(measured["bpm_source"], "estimate")
        self.assertGreater(measured["brightness"], 0.65)
        tagged = music._measure(raw, {"bpm": "NaN", "tbpm": "80"})
        self.assertEqual((tagged["bpm_source"], tagged["bpm"]), ("tag", 80))
        for bad in (b"", bytes(16000)):
            with self.assertRaises(ValueError):
                music._measure(bad, {})

    def test_unknown_instrumentation_stays_unknown(self):
        self.assertIsNone(music._instrumental({"title": "Instrumental lessons"}))
        self.assertTrue(music._instrumental({"title": "Theme (Instrumental)"}))
        self.assertFalse(music._instrumental({"vocals": "yes"}))
        self.assertTrue(music._instrumental({"instrumental": "1"}))

    def test_bounded_decode_local_input_and_first_audio_only(self):
        meta = {"format": {"duration": "400", "tags": {"title": "A\nTitle"}},
                "streams": [{"duration": "300", "tags": {"artist": "Artist"}}]}
        pcm = array("h", [1234, -1234] * (8000 * 12)).tobytes()
        with patch.object(music, "_run", side_effect=[json.dumps(meta).encode(), pcm]) as run:
            t = music.analyze(Path(__file__), "ffmpeg", "ffprobe")
        self.assertEqual((t["duration"], t["title"], t["artist"]), (300, "A Title", "Artist"))
        check, decode = [call.args[0] for call in run.call_args_list]
        for cmd in (check, decode):
            self.assertEqual(cmd[cmd.index("-protocol_whitelist") + 1], "file")
        self.assertEqual(check[check.index("-select_streams") + 1], "a:0")
        self.assertEqual(decode[decode.index("-map") + 1], "0:a:0")
        self.assertLessEqual(float(decode[decode.index("-t") + 1]), 24)
        with (patch.object(music, "_run", side_effect=[json.dumps(meta).encode(), pcm[:16000]]),
              self.assertRaisesRegex(ValueError, "ended before")):
            music.analyze(Path(__file__), "ffmpeg", "ffprobe")

    def test_theme_fits_and_excessive_loops(self):
        slow = {"duration": 180, "energy": 0.25, "bpm": 78, "genre": "Ambient"}
        fast = {"duration": 180, "energy": 0.82, "bpm": 144, "genre": "Techno"}
        self.assertGreater(music.score(slow, "calm", 180), music.score(fast, "calm", 180))
        self.assertGreater(music.score(fast, "energetic", 180), music.score(slow, "energetic", 180))
        for theme in ("calm", "cinematic", "playful", "energetic", "balanced"):
            fit = music.score(slow, theme, 180)
            self.assertTrue(0 <= fit <= 100)
            self.assertGreater(fit, music.score({**slow, "duration": 6}, theme, 180))
        for theme, length in (("unsupported", 30), ("calm", float("nan"))):
            with self.assertRaises(ValueError):
                music.score(slow, theme, length)


@unittest.skipUnless(Path(FF).is_file() and Path(PROBE).is_file(), "FFmpeg required")
class NativeAnalysis(unittest.TestCase):
    def test_m4a_and_mp3_cover_art_are_excluded_from_analysis(self):
        encoders = subprocess.check_output([FF, "-v", "error", "-encoders"])
        with tempfile.TemporaryDirectory() as d:
            bad = Path(d) / "invalid.mp3"
            bad.write_bytes(b"invalid")
            with self.assertRaises(ValueError):
                music.analyze(bad, FF, PROBE)
            for suffix, codec in (("m4a", "aac"), ("mp3", "libmp3lame")):
                if codec.encode() not in encoders:
                    continue
                path = Path(d) / f"signal.{suffix}"
                subprocess.run([FF, "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                                "sine=f=500:r=48000:d=3", "-f", "lavfi", "-i",
                                "color=black:s=64x64:d=0.04", "-map", "0:a", "-map", "1:v",
                                "-c:a", codec, "-c:v", "mjpeg", "-disposition:v",
                                "attached_pic", "-metadata", "title=Fixture", "-metadata", "genre=Jazz",
                                "-metadata", "artist=Example", str(path)], check=True, timeout=15)
                result = music.analyze(path, FF, PROBE)
                self.assertAlmostEqual(result["duration"], 3, delta=0.1)
                self.assertEqual((result["title"], result["artist"], result["genre"]), ("Fixture", "Example", "Jazz"))
                self.assertIsNone(result["instrumental"])
                self.assertIsNone(result["bpm"])
                self.assertTrue(-24 < result["db"] < -18)
