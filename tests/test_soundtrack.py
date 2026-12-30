"""Soundtrack workflow tests with synthetic pictures and nonmusical noise."""

import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from video_composer import soundtrack as st
from video_composer import trip


class LocalChoices(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.library = self.root / "library"
        self.library.mkdir()

    @staticmethod
    def features(**values):
        return {
            "title": "Track", "artist": "Artist", "genre": "", "instrumental": None, "db": -17,
            "duration": 120, "energy": 0.5, "brightness": 0.2, "dynamics": 0.4, "bpm": None,
            "bpm_source": "unknown", "bpm_confidence": 0.0, **values,
        }

    def test_reject_cache_inside_new_work_before_scan(self):
        work = self.root / "listen"
        movie = self.root / "film.mp4"
        movie.touch()
        with patch.object(st, "_pool") as scan, patch.object(st, "probe") as probe, patch("sys.stderr", io.StringIO()):
            for cache in [work, work / "measurements"]:
                self.assertEqual(st.main([str(movie), "--work", str(work), "--music", "auto",
                                          "--music-library", str(self.library), "--music-cache", str(cache)]), 1)
        scan.assert_not_called()
        probe.assert_not_called()
        self.assertFalse(work.exists())

    def test_invalid_cache_is_remeasured_and_repaired(self):
        track = self.library / "sample.wav"
        track.touch()
        cache = self.root / "cache"
        cache.mkdir()
        path = cache / (st._identity(track) + ".json")
        corrupt = ["[", "[]", '{"version":1}', '{"version":1, "features":{}}']
        for values in ({"duration": -1}, {"artist": []}, {"db": float("nan")}, {"bpm": "fast"}):
            corrupt.append(json.dumps({"version": 1, "features": self.features(**values)}))
        for raw in corrupt:
            with self.subTest(raw=raw), patch.object(st, "analyze", return_value=self.features()) as analyze:
                path.write_text(raw)
                self.assertFalse(st._measure(track, cache, "ff", "fp")[2])
                self.assertTrue(st._measure(track, cache, "ff", "fp")[2])
                analyze.assert_called_once()

    def test_select_requires_preview_digest(self):
        option = {"number": 1, "preview": "preview-01.mp4"}
        (self.root / "choices.json").write_text(json.dumps({"version": 1, "choices": [option]}))
        (self.root / "preview-01.mp4").touch()
        with patch.object(st, "finish") as render, self.assertRaisesRegex(ValueError, "preview changed"):
            st.select(self.root, 1)
        render.assert_not_called()

    def test_pool_bounds_links_and_hidden_files(self):
        sub = self.library / "second album"
        sub.mkdir()
        for path in (self.library / "first.MP3", sub / "next.m4a", sub / "readme.txt", sub / ".song.wav"):
            path.touch()
        (sub / "link.wav").symlink_to(self.library / "first.MP3")
        (sub / "loop").symlink_to(self.library, target_is_directory=True)
        self.assertEqual(set(st._pool(self.library, 0)), {self.library / "first.MP3", sub / "next.m4a"})
        self.assertEqual(st._pool(self.library, 1), st._pool(self.library, 0)[:1])

    def test_broken_intro_does_not_claim_an_artist_or_replay_on_second_pass(self):
        paths = [self.library / f"piece-{i}.wav" for i in range(3)]
        for i, path in enumerate(paths):
            path.write_bytes(bytes([i]))
        rows = [self.features(), self.features(), self.features(title="Another")]
        with (
            patch.object(st, "analyze", side_effect=rows) as analyze,
            patch.object(st, "_playable_intro", side_effect=[False, True, True]) as check,
        ):
            choices, stats = st._choose(paths, "calm", 60, 3, False, None, "ff", "fp", preview_seconds=24)
        self.assertEqual([x["music"] for x in choices], [str(p) for p in paths[1:]])
        self.assertEqual([x["number"] for x in choices], [1, 2])
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual(analyze.call_count, 3)
        self.assertEqual(check.call_count, 3)

    def test_ranking_is_distinct_and_cache_rechecks_changed_files(self):
        paths = [self.library / f"piece-{n}.mp3" for n in range(4)]
        for path, value in zip(paths, [b"a", b"b", b"a", b"c"]):
            path.write_bytes(value)

        def analyze(path, *_):
            i = paths.index(path)
            return self.features(title=str(i), artist="two" if i == 3 else "one", instrumental=True if i == 1 else None)

        def choose(instrumental=False):
            return st._choose(paths, "calm", 60, 4, instrumental, self.root / "cache", "ff", "fp")

        with patch.object(st, "analyze", side_effect=analyze) as test, patch.object(st, "score", return_value=50):
            tracks, stats = choose()
            self.assertEqual([x["title"] for x in tracks], ["0", "3", "1"])
            self.assertEqual(stats["cached"], 0)
            self.assertEqual(choose()[1]["cached"], 4)
            paths[2].write_bytes(b"longer")
            tracks, stats = choose(True)
            self.assertEqual(stats["cached"], 3)
            self.assertEqual([x["title"] for x in tracks], ["1"])
            self.assertEqual(test.call_count, 5)

    def test_theme_requires_matching_video(self):
        f = self.root / "sports.mp4"
        plan = self.root / "annotations.json"
        plan.write_text(json.dumps({"source_sha256": "abc", "cues": [{"emoji": "🛶"}]}))
        self.assertEqual(st._theme(f, "abc"), "calm")
        self.assertEqual(st._theme(f, "def"), "balanced")
        report = {"status": "verified", "sha256": "def", "source_sha256": "abc"}
        self.assertEqual(st._theme(f, "def", report), "calm")
        report["status"] = "failed"
        self.assertEqual(st._theme(f, "def", report), "balanced")

    def test_rendered_theme_uses_the_selected_plan_or_its_snapshot(self):
        movie = self.root / "annotated.mp4"
        approved = self.root / "plans" / "selected.json"
        approved.parent.mkdir()
        approved.write_text(json.dumps({"source_sha256": "src", "cues": [{"emoji": "🎆"}]}))
        receipt = {"status": "verified", "sha256": "copy", "source_sha256": "src", "plan": str(approved)}
        report = self.root / "result.json"
        report.write_text(json.dumps(receipt))
        self.assertEqual(st._theme(movie, "copy"), "energetic")
        other = self.root / "annotations.json"
        other.write_text(json.dumps({"source_sha256": "src", "cues": [{"emoji": "🛶"}]}))
        self.assertEqual(st._theme(movie, "copy"), "energetic")
        self.assertEqual(st._theme(movie, "copy", {**receipt, "source_sha256": "different"}), "balanced")
        approved.unlink()
        self.assertEqual(st._theme(movie, "copy"), "balanced")
        report.write_text(json.dumps({**receipt, "topics": ["🎆"]}))
        self.assertEqual(st._theme(movie, "copy"), "energetic")
        self.assertEqual(st._theme(movie, "another-copy"), "balanced")
        self.assertEqual(st._theme(movie, "src"), "calm")

    def test_delayed_picture_rejected_before_library_scan(self):
        movie = self.root / "delayed.mp4"
        movie.touch()
        for rate in ("30/1", "30000/1001"):
            info = {"format": {"start_time": "0"}, "streams": [{
                "codec_type": "video", "start_time": "1", "avg_frame_rate": rate,
                "r_frame_rate": rate, "nb_frames": "120",
            }]}
            with self.subTest(rate=rate), patch.object(st, "probe", return_value=info), \
                    patch.object(st, "_pool") as pool, patch("sys.stderr", io.StringIO()) as err:
                work = self.root / "listen"
                self.assertEqual(st.main([str(movie), "--work", str(work), "--music", "auto",
                                          "--music-library", str(self.library)]), 1)
                self.assertIn("first picture", err.getvalue())
                self.assertFalse(work.exists())
                pool.assert_not_called()

    def test_trip_adds_only_requested_previews_and_hides_file_names(self):
        report = {"status": "verified", "mp4_path": str(self.root / "film.mp4")}
        opts = ["--resume", str(self.root), "--summary"]
        with (
            patch.object(trip, "execute", side_effect=lambda *a, **k: report.copy()),
            patch.object(st, "deliver", return_value={"status": "previewed", "previews": 3}) as run,
            patch.object(trip, "brief_report", return_value={}),
            redirect_stdout(io.StringIO()) as log,
        ):
            self.assertEqual(trip.main(opts), 0)
            run.assert_not_called()
            self.assertEqual(trip.main(opts + ["--music", "auto", "--music-library", str(self.library)]), 0)
            run.assert_called_once()
            self.assertNotIn(str(self.root), log.getvalue())
            self.assertIn("soundtrack-001", log.getvalue())


@unittest.skipUnless(Path(st.DEFAULT_FFMPEG).is_file() and Path(st.DEFAULT_FFPROBE).is_file(), "Requires FFmpeg")
class SoundtrackWorkflow(unittest.TestCase):
    def ff(self, *args):
        return subprocess.check_output([st.DEFAULT_FFMPEG, "-v", "error", "-nostdin", "-n", *map(str, args)])

    def picture(self, path):
        return self.ff("-i", path, "-map", "0:v:0", "-c:v", "copy", "-f", "hash", "-")

    def test_corrupt_opening_replaced_only_for_library_previews(self):
        with tempfile.TemporaryDirectory() as d, redirect_stdout(io.StringIO()):
            root = Path(d)
            library = root / "music"
            library.mkdir()
            movie, work = root / "film.mp4", root / "review"
            self.ff("-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=3", "-c:v", "libx264", movie)
            bad, good = library / "a.flac", library / "b.flac"
            self.ff("-f", "lavfi", "-i", "anoisesrc=d=48:c=pink:s=1:r=16000", bad)
            data = bytearray(bad.read_bytes())
            at = len(data) // 48
            data[at:at + 8192] = bytes(8192)
            bad.write_bytes(data)
            self.ff("-f", "lavfi", "-i", "anoisesrc=d=4:c=pink:s=2", good)
            # Both interior samples pass. Tie the scores so the damaged file is tried first.
            with patch.object(st, "score", return_value=50) as score:
                self.assertEqual(st.main([str(movie), "--work", str(work), "--music", "auto",
                                          "--music-library", str(library), "--music-preview", "1"]), 0)
            self.assertEqual(score.call_count, 2)
            plan = json.loads((work / "choices.json").read_text())
            self.assertEqual(plan["skipped"], 1)
            self.assertEqual(plan["choices"][0]["music"], str(good.resolve()))
            self.assertEqual(plan["choices"][0]["preview_sha256"], st.hash_file(work / "preview-01.mp4"))
            self.assertEqual(st.select(work, 1)["status"], "verified")
            manual = root / "manual"
            with patch("sys.stderr", io.StringIO()):
                self.assertEqual(st.main([str(movie), "--work", str(manual), "--music", str(bad),
                                          "--music-preview", "1"]), 1)
            self.assertFalse((manual / "choices.json").exists())

    def test_audition_select_and_guards(self):
        with tempfile.TemporaryDirectory() as d, redirect_stdout(io.StringIO()):
            root = Path(d)
            library = root / "music"
            library.mkdir()
            media = root / "film.mp4"
            self.ff(
                "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30000/1001:duration=3", "-c:v", "libx264", media
            )
            sha = st.hash_file(media)
            for n in range(3):
                self.ff(
                    "-f",
                    "lavfi",
                    "-i",
                    f"anoisesrc=d={n + 2}:c=pink:s={n + 1}",
                    "-metadata",
                    f"title=Track {n}",
                    library / f"sound-{n}.wav",
                )
            work = root / "review"
            self.assertEqual(
                st.main([str(media), "--music", "auto", "--music-library", str(library), "--work", str(work)]), 0
            )
            p = json.loads((work / "choices.json").read_text())
            self.assertEqual(len(p["choices"]), 3)
            self.assertNotIn(str(root), (work / "index.html").read_text())
            self.assertEqual(len({self.picture(work / o["preview"]) for o in p["choices"]}), 1)
            self.assertEqual(st.main(["--work", str(work), "--select", "2"]), 0)
            self.assertEqual(self.picture(media), self.picture(work / "scored-02.mp4"))
            self.assertEqual(st.hash_file(media), sha)
            with self.assertRaises(FileExistsError):
                st.select(work, 2)
            Path(p["choices"][0]["music"]).write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "music_sha256"):
                st.select(work, 1)
            (work / "preview-03.mp4").write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "preview changed"):
                st.select(work, 3)
            self.assertFalse((work / "scored-01.mp4").exists())
            self.assertFalse((work / "scored-03.mp4").exists())
            manual = root / "manual"
            self.assertEqual(st.main([str(media), "--music", p["choices"][1]["music"], "--work", str(manual)]), 0)
            self.assertEqual(self.picture(media), self.picture(manual / "scored-01.mp4"))
