"""Offline tests for archive identities, failure recovery and native mixed media."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from video_composer import pipeline, review, trip
from video_composer.archive import TripCache, read
from video_composer.model import Source
from video_composer.preflight import DEFAULT_FFMPEG
from video_composer.verify import VerificationError, hash_file

if __package__:
    from .fixtures import create_media
else:
    from fixtures import create_media


def fake_probe(_, path):
    if not path.stat().st_size:
        raise ValueError("damaged video")
    return Source(path, path.stat().st_size, path.stat().st_mtime_ns, 960, True)


class TripTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.src, self.work = root / "clips", root / "job"
        self.a, self.b = (self.src / camera / "clip.mp4" for camera in ("a", "b"))
        for i, p in enumerate((self.a, self.b)):
            p.parent.mkdir(parents=True)
            p.write_bytes(bytes([i]) * 100)

    def test_resume_changes_only_modified_file_and_rejects_duplicates(self):
        (self.src / "a" / "copy.mp4").write_bytes(self.a.read_bytes())
        (self.src / "loop").symlink_to(self.src)
        (self.src / "bad.mov").touch()
        with (
            patch.object(pipeline, "_probe_video", side_effect=fake_probe) as probe,
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            self.assertEqual(
                trip.main(["--source", str(self.src), "--work", str(self.work), "--index-only"]), 0
            )
            self.assertEqual(4, probe.call_count)
            self.assertIn("To resume, run scripts/trip --resume", err.getvalue())
            first = read(self.work / "index.json")
            self.assertEqual(
                [r["path"] for r in first["files"] if r["status"] == "indexed"],
                list(map(str, (self.a, self.b))),
            )
            self.assertEqual(sum(r["status"] == "skipped" for r in first["files"]), 3)
            self.assertEqual(trip.main(["--resume", str(self.work), "--index-only"]), 0)
            self.assertEqual(read(self.work / "run-report.json")["counts"]["probes_reused"], 3)
            before = self.b.stat()
            self.b.write_bytes(b"x" * 100)
            os.utime(self.b, ns=(before.st_atime_ns, before.st_mtime_ns))
            self.assertEqual(trip.main(["--resume", str(self.work), "--index-only"]), 0)
            self.assertEqual(read(self.work / "run-report.json")["counts"]["probes_reused"], 2)
            self.assertNotEqual(first["catalog_digest"], read(self.work / "index.json")["catalog_digest"])

    def test_local_unattended_edit_covers_start_middle_end(self):
        self.work.mkdir()
        cache = TripCache(self.work)
        cache.catalog = (Source(self.a, 100, 1, 18000, True), Source(self.b, 100, 1, 18000, True))
        cut = cache.local_cut(1800)
        self.assertEqual(cut.scenes[-1].timeline_out_frame, 1800)
        self.assertEqual(len(cut.scenes), 6)
        self.assertEqual(cut.scenes[0].source_path, str(self.a))
        self.assertEqual(cut.scenes[-1].source_path, str(self.b))
        self.assertGreater(cut.scenes[-1].source_in_frame, 12000)

    def test_sampling_across_sources_keeps_windows_and_audio_on_both_sides(self):
        from video_composer.moments import Moment

        self.work.mkdir()
        cache = TripCache(self.work)
        cache.catalog = (
            Source(self.a, 100, 1, 900, True, "a" * 64),
            Source(self.b, 100, 1, 1800, False, "b" * 64),
        )
        cache.moments = (
            Moment("a" * 64, 0, 260), Moment("a" * 64, 790, 900),
            Moment("b" * 64, 0, 430), Moment("b" * 64, 800, 1800),
        )
        cut = cache.local_cut(1800)
        self.assertEqual(
            [(s.source_path, s.source_in_frame, s.source_out_frame, s.timeline_in_frame, s.has_audio)
             for s in cut.scenes],
            [(str(self.a), 0, 260, 0, True), (str(self.a), 790, 900, 260, True),
             (str(self.b), 0, 430, 370, False), (str(self.b), 800, 1800, 800, False)],
        )

    def verified_job(self):
        """Create a synthetic completed trip using real indexing and file hashes."""
        def compose(request, *, archive):
            folder = request.work_dir
            folder.mkdir()
            request.progress("exporting")
            self.assertNotIn("files", read(self.work / "run-report.json"))
            osp, mp4 = folder / "first-film.osp", folder / "first-film.mp4"
            osp.write_bytes(b"project")
            mp4.write_bytes(b"movie")
            report = dict(
                status="verified", actual_frames=request.duration_seconds * trip.FPS,
                osp_path=str(osp), mp4_path=str(mp4),
                osp_sha256=hash_file(osp), mp4_sha256=hash_file(mp4), verified_at_ns=time.time_ns(),
            )
            pipeline.write_json_atomic(folder / "report.json", report)
            request.progress("verified")
            return report

        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(pipeline, "_probe_video", side_effect=fake_probe))
        stack.enter_context(patch.object(trip, "run_preflight"))
        render = stack.enter_context(patch.object(pipeline, "compose", side_effect=compose))
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.assertEqual(trip.main(["--source", str(self.src), "--work", str(self.work)]), 0)
        return render

    def test_reindex_and_interruption_preserve_verified_export(self):
        render = self.verified_job()
        self.assertEqual(trip.execute(self.work, index_only=True)["status"], "indexed")
        with patch.object(TripCache, "index", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            trip.execute(self.work)
        self.assertEqual(read(self.work / "run-report.json")["status"], "interrupted")
        result = trip.execute(self.work)
        self.assertTrue(result["reused_export"])
        self.assertEqual(Path(result["attempt"]).name, "attempt-001")
        render.assert_called_once()

    def test_legacy_verified_report_survives_reindex_and_rejects_manual_edits(self):
        render = self.verified_job()
        (self.work / "verified-export.json").unlink(missing_ok=True)
        trip.execute(self.work, index_only=True)
        self.assertTrue(trip.execute(self.work)["reused_export"])
        prior = self.work / "attempt-001"
        (prior / "first-film.osp").write_bytes(b"manual edit")
        for _ in range(2):
            with self.assertRaises(VerificationError):
                trip.execute(self.work)
        self.assertEqual((prior / "first-film.osp").read_bytes(), b"manual edit")
        render.assert_called_once()

    def test_resume_rejects_modified_movie_after_reindex(self):
        render = self.verified_job()
        trip.execute(self.work, index_only=True)
        (self.work / "attempt-001" / "first-film.mp4").write_bytes(b"other")
        with self.assertRaises(VerificationError):
            trip.execute(self.work)
        render.assert_called_once()

    def test_latest_shortened_edit_survives_reindex_and_skips_interrupted_edit(self):
        render = self.verified_job()
        root = self.work / "attempt-001"
        for n in (1, 2, 3):
            folder = root / f"edit-{n:03d}"
            folder.mkdir()
            osp, mp4 = folder / "film.osp", folder / "film.mp4"
            osp.write_bytes(b"saved project")
            if n == 3:
                break
            mp4.write_bytes(b"short movie")
            source = root / ("first-film.osp" if n == 1 else "edit-001/film.osp")
            pipeline.write_json_atomic(folder / "changes.json", dict(output=str(osp), source=str(source)))
            pipeline.write_json_atomic(folder / "report.json", dict(
                status="verified", osp_path=str(osp), mp4_path=str(mp4), actual_frames=1800 - n * 30,
                verified_at_ns=time.time_ns(), osp_sha256=hash_file(osp), mp4_sha256=hash_file(mp4),
            ))
        trip.execute(self.work, index_only=True)
        result = trip.execute(self.work)
        self.assertEqual(result["actual_frames"], 1740)
        self.assertEqual(result["original"]["actual_frames"], 1800)
        self.assertEqual(result["mp4_path"], str(root / "edit-002/film.mp4"))
        self.assertEqual(trip.brief_report(self.work, result)["edit"], "edit-002")
        (root / "edit-002/film.osp").write_bytes(b"manually modified")
        with self.assertRaises(VerificationError):
            trip.execute(self.work)
        render.assert_called_once()

    def test_changed_source_or_recipe_requires_new_export(self):
        render = self.verified_job()
        self.a.write_bytes(b"new clip")
        trip.execute(self.work, index_only=True)
        self.assertFalse(trip.execute(self.work)["reused_export"])
        recipe = read(self.work / "trip.json")
        recipe["seconds"] = 61
        pipeline.write_json_atomic(self.work / "trip.json", recipe)
        self.assertFalse(trip.execute(self.work)["reused_export"])
        self.assertTrue(trip.execute(self.work)["reused_export"])
        self.assertEqual(render.call_count, 3)

    def test_broken_checkpoint_or_attempt_does_not_trigger_a_new_render(self):
        render = self.verified_job()
        checkpoint = self.work / "verified-export.json"
        saved = read(checkpoint)
        checkpoint.write_text("{")
        with self.assertRaisesRegex(ValueError, "verified-export"):
            trip.execute(self.work)
        pipeline.write_json_atomic(checkpoint, dict(saved, attempt=str(self.work.parent / "attempt-001")))
        with self.assertRaisesRegex(ValueError, "folder"):
            trip.execute(self.work)
        pipeline.write_json_atomic(checkpoint, saved)
        (self.work / "attempt-001" / "report.json").unlink()
        with self.assertRaises(VerificationError):
            trip.execute(self.work)
        render.assert_called_once()

    def test_summary_keeps_the_source_inventory_in_the_job(self):
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(pipeline, "_probe_video", side_effect=fake_probe),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = trip.main(["--source", str(self.src), "--work", str(self.work), "--summary", "--index-only"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue()), {
            "job":"job", "status":"indexed", "indexed":2, "skipped":0, "available_frames":1920, "fps":30,
        })
        report = read(self.work / "run-report.json")
        self.assertIn("--summary", report["resume"])
        for row in report["files"]:
            self.assertNotIn(row["sha256"], out.getvalue() + err.getvalue())
        self.assertNotIn("clip.mp4", out.getvalue() + err.getvalue())
        self.assertNotIn(str(self.work.parent), out.getvalue() + err.getvalue())
        report.update(status="verified", actual_frames=1800, reused_export=True)
        brief = trip.brief_report(self.work, report)
        self.assertEqual(brief["attempt"], "attempt-001")
        self.assertTrue(brief["reused_export"])
        self.assertNotIn("files", brief)

    def test_summary_failure_does_not_echo_the_source_path(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            result = trip.main(["--source", str(self.src / "personal-folder"), "--summary"])
        self.assertEqual(result, 1)
        self.assertNotIn("personal-folder", stderr.getvalue())

    def test_summary_postprocessing_does_not_leak_probe_diagnostics(self):
        # Capture the inherited process descriptors as well as Python's sys.stderr.
        program = """
from video_composer import trip
from unittest.mock import patch
import sys
with patch.object(trip, 'execute', return_value={'status': 'verified', 'mp4_path': sys.argv[1]}):
    raise SystemExit(trip.main(['--resume', '.', '--summary', *sys.argv[2:]]))
"""
        probe = self.work.parent / "probe"
        probe.write_text("#!/bin/sh\necho private-media-path >&2\nexit 1\n")
        probe.chmod(0o700)
        source = self.src / "private-media-path.mp4"
        source.write_bytes(b"synthetic")
        env = dict(os.environ, VC_FFPROBE=str(probe), PYTHONPATH=str(Path(trip.__file__).parents[1]))
        for options in (["--music", "score.wav"], ["--annotations", "titles", "--annotation-profile", "local.json"]):
            with self.subTest(options=options):
                result = subprocess.run(
                    [sys.executable, "-B", "-c", program, str(source), *options],
                    env=env, capture_output=True, text=True, check=False,
                )
                self.assertEqual(result.returncode, 1)
                self.assertIn("Trip failed", result.stderr)
                self.assertNotIn("private-media-path", result.stdout + result.stderr)
                self.assertNotIn(str(self.src), result.stdout + result.stderr)

    def test_trip_soundtrack_uses_the_annotated_copy(self):
        parent = self.work / "attempt-001"
        report = {
            "status": "verified", "mp4_path": str(parent / "first-film.mp4"), "files": [],
            "attempt": str(parent), "actual_frames": 1800, "reused_export": True,
        }
        copy = parent / "annotations-001" / "annotated.mp4"
        cues = {"status": "verified", "mp4_path": str(copy), "cues": 3}
        with (
            patch.object(trip, "execute", return_value=report),
            patch.object(trip.annotations, "deliver", return_value=cues),
            patch.object(trip.soundtrack, "deliver", return_value={"status": "previewed", "previews": 2}) as mix,
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            result = trip.main(["--resume", str(self.work), "--summary", "--annotations", "both",
                                "--annotation-profile", "local.json", "--music", "auto",
                                "--music-library", str(self.src)])
        self.assertEqual(result, 0)
        self.assertEqual(mix.call_args.args[1:], (copy, copy.parent / "soundtrack-001"))
        self.assertEqual(mix.call_args.kwargs["cues"], cues)
        summary = json.loads(out.getvalue())
        self.assertEqual(summary["annotations"], {"folder": "annotations-001", "cues": 3})
        self.assertEqual(summary["soundtrack"], {"folder": "soundtrack-001", "status": "previewed", "previews": 2})
        self.assertNotIn(str(self.work), out.getvalue())

    def test_resume_keeps_partial_export_and_uses_new_attempt(self):
        from video_composer.preflight import PreflightResult, ToolPaths

        preflight = PreflightResult(self.src, self.work, 60, None, ToolPaths(*["/bin/echo"] * 3), ())

        def fail(req, *, archive):
            req.work_dir.mkdir()
            (req.work_dir / "first-film.mp4").write_bytes(b"partial")
            pipeline.write_json_atomic(
                req.work_dir / "job.json", dict(status="failed", stage="export_unconfirmed")
            )
            raise RuntimeError("export unconfirmed")

        with (
            patch.object(pipeline, "_probe_video", side_effect=fake_probe),
            patch.object(trip, "run_preflight", return_value=preflight),
            patch.object(pipeline, "compose", side_effect=fail),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(trip.main(["--source", str(self.src), "--work", str(self.work)]), 1)
            self.assertEqual(trip.main(["--resume", str(self.work)]), 1)
        report = read(self.work / "run-report.json")
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["stage"], "export_unconfirmed")
        self.assertTrue(report["unverified_export"])
        self.assertEqual(report["counts"]["probes_reused"], 2)
        self.assertEqual(report["attempt"], str(self.work / "attempt-002"))
        self.assertEqual((self.work / "attempt-001" / "first-film.mp4").read_bytes(), b"partial")

    def test_shortage_is_exact_and_no_export(self):
        self.b.unlink()
        with (
            patch.object(pipeline, "_probe_video", side_effect=fake_probe),
            patch.object(pipeline, "OpenShotCLI") as adapter,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(trip.main(["--source", str(self.src), "--work", str(self.work)]), 1)
        report = read(self.work / "run-report.json")
        self.assertEqual(report["missing_frames"], 840)
        self.assertIn("--resume", report["resume"])
        adapter.assert_not_called()

    def test_interrupt_inside_one_long_source_skips_completed_vision_chunk(self):
        from video_composer.outfits import OutfitSpec

        self.work.mkdir()
        cache = TripCache(self.work)
        cache.catalog = (Source(self.a, 100, 1, 4500, True),)
        request = pipeline.ComposeRequest(
            self.src, self.work, 60, outfit_specs=(OutfitSpec("A", "blue jacket"),)
        )
        decoded = []

        def frames(tool, media, folder, *, reuse):
            for chunk in range(2):
                if reuse(chunk):
                    yield None
                else:
                    decoded.append(chunk)
                    yield ((media.path, chunk * 3600),)

        with (
            patch.object(pipeline, "_outfit_frame_batches", side_effect=frames),
            patch.object(pipeline.VisionOutfitRunner, "run", side_effect=[(), KeyboardInterrupt(), ()]),
        ):
            with self.assertRaises(KeyboardInterrupt):
                cache.outfits(request, set())
            self.assertEqual(cache.outfits(request, set()), ())
        self.assertEqual(decoded, [0, 1, 1])
        self.assertEqual(cache.counts["outfits_reused"], 1)

    def test_interrupted_review_reuses_only_validated_batches(self):
        self.work.mkdir()
        cache = TripCache(self.work)
        with patch.object(pipeline, "_probe_video", side_effect=fake_probe):
            catalog = cache.index(self.src, "unused")
        root = self.work.parent
        home, receipt = root / "home", root / "approval.json"
        home.mkdir()
        review.write_review_approval(
            receipt,
            review.ReviewApproval(
                1,
                "approved",
                "synthetic",
                "synthetic",
                "2000-01-03T00:00:00Z",
                home,
                "codex 9.9",
                review.isolation_profile_digest(),
                True,
            ),
        )
        calls = []

        def reply(batch, *_, **kw):
            first = batch.assets[0]
            calls.append(first.asset_id)
            if len(calls) == 3:
                raise review.ReviewFailure("simulated outage")
            return review.validate_evidence(
                {
                    "items": [
                        dict(
                            asset_id=first.asset_id,
                            in_ms=0,
                            out_ms=8000 if first.source_frame == 720 else 12000,
                        )
                    ]
                },
                batch.assets,
            )

        def run(n):
            attempt = self.work / f"attempt-{n}"
            attempt.mkdir()
            req = pipeline.ComposeRequest(
                self.src,
                attempt,
                60,
                review_mode="codex",
                review_codex_home=home,
                review_approval=receipt,
                review_runner=lambda *a, **k: self.fail("unexpected process"),
            )
            return pipeline._review_cut_list(req, self.src, attempt, 1800, catalog=catalog, archive=cache)

        with (
            patch.object(pipeline, "run_review", side_effect=reply),
            patch.object(pipeline, "_write_preview") as preview,
        ):
            with self.assertRaises(review.ReviewFailure):
                run(1)
            self.assertEqual(cache.counts["review_completed"], 2)
            preview.reset_mock()
            result = run(2)
            self.assertEqual(result.status, "selected")
            self.assertEqual(cache.counts["review_reused"], 2)
            self.assertEqual(preview.call_count, 48)
            self.assertEqual(calls, ["a0001", "a0013", "a0025", "a0025", "a0037", "a0049", "a0061"])
            list(cache.cache.glob("batch-*.json"))[0].write_text("{")
            self.assertEqual(run(3).status, "selected")
            self.assertEqual(len(calls), 8)

    @unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires VC_NATIVE=1")
    def test_native_same_name_landscape_and_portrait(self):
        for path, rate, color in ((self.a, 24, "red"), (self.b, 60, "blue")):
            path.unlink()
            if path == self.a:
                create_media(
                    DEFAULT_FFMPEG, path, with_audio=True, duration_seconds=32, rate=rate, color=color
                )
            else:
                subprocess.run(
                    [
                        DEFAULT_FFMPEG,
                        "-v",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        "color=c=blue:s=180x320:r=60:d=34",
                        "-c:v",
                        "libx264",
                        "-preset",
                        "ultrafast",
                        str(path),
                    ],
                    check=True,
                )
        with contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                trip.main(["--source", str(self.src), "--work", str(self.work), "--setup-seconds", "3"]),
                0,
                err.getvalue(),
            )
            self.assertEqual(trip.main(["--resume", str(self.work), "--index-only"]), 0, err.getvalue())
            self.assertEqual(trip.main(["--resume", str(self.work)]), 0, err.getvalue())
        report = read(self.work / "run-report.json")
        self.assertTrue(report["reused_export"])
        self.assertEqual(report["setup_seconds"], 3)
        self.assertEqual(report["counts"]["probes_reused"], 2)
        for seconds in (10, 45):
            frame = subprocess.check_output(
                [
                    DEFAULT_FFMPEG,
                    "-v",
                    "error",
                    "-ss",
                    str(seconds),
                    "-i",
                    report["mp4_path"],
                    "-frames:v",
                    "1",
                    "-f",
                    "rawvideo",
                    "-pix_fmt",
                    "rgb24",
                    "-",
                ]
            )
            self.assertEqual(len(frame), 1280 * 720 * 3)
            line = frame[360 * 1280 * 3 : 361 * 1280 * 3]
            if seconds == 10:
                self.assertGreater(min(line[::3]), 200)
            else:
                self.assertAlmostEqual(sum(b > 200 for b in line[2::3]), 720 * 180 / 320, delta=4)
                self.assertLess(max(line[: 400 * 3]), 20)
                self.assertLess(max(line[880 * 3 :]), 20)
