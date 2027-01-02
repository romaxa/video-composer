"""Privacy-negative tests use synthetic files and the real macOS sandbox probe."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import traceback
import unittest
from unittest.mock import patch, Mock

from video_composer import pipeline, review, trip
from video_composer.model import Source


JPEG = b"\xff\xd8\xff\xda\x00\x02\x00\xff\xd9"


class PrivacyTest(unittest.TestCase):
    def test_review_resume_redaction(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            process, _, request = self._process(root)
            home = Path(process.environment["CODEX_HOME"])
            receipt, job = root / "approval.json", root / "job"
            review.write_review_approval(receipt, review.ReviewApproval(
                1, "approved", "private-account", "private-workspace", "2000-01-03T00:00:00Z",
                home, "codex-cli 0.180.0", review.isolation_profile_digest(), True))
            traces, calls = [], []
            execute = trip.execute

            def runner(argv, **kwargs):
                if argv[-1] == "--version":
                    return Mock(returncode=0, stdout="codex-cli 0.180.0")
                if argv[-1] == "--help":
                    return Mock(returncode=0, stdout=" ".join(review.REQUIRED_CODEX_OPTIONS))
                calls.append(kwargs["input"])
                if len(calls) == 1:
                    event = dict(type="turn.failed", error=dict(message="You’ve hit your usage limit. provider-private"))
                    return Mock(returncode=1, stdout=json.dumps(event), stderr="secret-token")
                raise RuntimeError("provider-private secret-token")

            def run(*args, **kwargs):
                try:
                    return execute(*args, **kwargs, review_runner=runner)
                except review.ReviewFailure:
                    traces.append(traceback.format_exc())
                    raise

            def probe(_, path):
                return Source(path, 1, path.stat().st_mtime_ns, 1800, False)

            def preview(_, path, frame, out):
                out.write_bytes(JPEG)

            flags = ["--review-codex-home", str(home), "--review-approval", str(receipt), "--summary"]
            source = request.assets[0].source.path.parent
            with (patch.object(trip, "execute", side_effect=run), patch.object(trip, "run_preflight"),
                  patch.object(pipeline, "_probe_video", side_effect=probe),
                  patch.object(pipeline, "_write_preview", side_effect=preview),
                  patch.object(review.shutil, "which", return_value="/bin/echo"),
                  patch.object(review, "probe_os_isolation")):
                for args, reason in [
                    (["--source", str(source), "--work", str(job), "--review-mode", "codex"], "codex_usage_limit"),
                    (["--resume", str(job)], "review_failed"),
                ]:
                    out, err = io.StringIO(), io.StringIO()
                    with redirect_stdout(out), redirect_stderr(err):
                        self.assertEqual(trip.main(args + flags), 1)
                    self.assertEqual(json.loads(out.getvalue())["reason"], reason)
                    self.assertNotIn(str(root), out.getvalue() + err.getvalue())
                    traces.extend((out.getvalue(), err.getvalue()))
            self.assertEqual(len(calls), 2)
            traces.extend(p.read_text() for p in job.rglob("*.json"))
            for marker in ("provider-private", "secret-token", "private-account", "private-workspace"):
                self.assertNotIn(marker, "".join(traces + calls))

    def _process(self, root: Path) -> tuple[review.ReviewProcess, dict[str, Path], review.ReviewRequest]:
        stage, home = root / "stage", root / "dedicated-home"
        stage.mkdir()
        home.mkdir()
        (stage / "home").mkdir()
        (stage / "tmp").mkdir()
        image = stage / "a0001.jpg"
        image.write_bytes(JPEG)
        source_path = root / "source" / "secret-name.mov"
        source_path.parent.mkdir()
        source_path.write_bytes(b"x")
        source = Source(source_path.resolve(), 1, source_path.stat().st_mtime_ns, 120, False)
        request = review.ReviewRequest(
            "mountains", (review.ReviewAsset("a0001", image, 0, source, 0),), stage
        )
        binary = root / "codex"
        binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        binary.chmod(0o755)
        process = review.build_review_process(
            stage, home, request.assets, request.analysis_brief, codex_path=binary
        )
        sentinels: dict[str, Path] = {}
        for key, directory in (
            ("stage", stage),
            ("source", root / "source"),
            ("work", root / "work"),
            ("repository", root / "repository"),
            ("ordinary_home", root / "ordinary-home"),
        ):
            directory.mkdir(exist_ok=True)
            sentinels[key] = directory / "sentinel"
            sentinels[key].write_text(key, encoding="utf-8")
        return process, sentinels, request

    def test_actual_sandbox_exec_reads_stage_and_denies_all_host_sentinels(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            process, sentinels, _ = self._process(Path(temporary))
            review.probe_os_isolation(process, sentinels)

    def test_metadata_symlink_and_local_markers_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            process, _, request = self._process(root)
            exif = request.stage_dir / "exif.jpg"
            exif.write_bytes(b"\xff\xd8\xff\xe1\x00\x04xx\xff\xda\x00\x02\x00\xff\xd9")
            with self.assertRaises(review.ReviewFailure):
                review.validate_review_jpeg(exif)
            escaped = request.stage_dir / "escape.jpg"
            escaped.symlink_to(root / "source" / "secret-name.mov")
            with self.assertRaises(review.ReviewFailure):
                review.validate_review_attachment(escaped, request.stage_dir)
            leaked = review.ReviewRequest(
                str(request.assets[0].source.path), request.assets, request.stage_dir
            )
            with self.assertRaises(review.ReviewFailure):
                review.validate_review_manifest(leaked)

    def test_rejects_overlapping_home_and_untrusted_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            process, _, request = self._process(root)
            with self.assertRaises(review.ReviewFailure):
                review.build_review_process(
                    request.stage_dir,
                    request.stage_dir / "home",
                    request.assets,
                    request.analysis_brief,
                    codex_path=Path(process.argv[0]),
                )
            with self.assertRaises(review.ReviewFailure):
                review.validate_evidence(
                    {"items": [{"asset_id": "other", "in_ms": 0, "out_ms": 1}]}, request.assets
                )
            with self.assertRaises(review.ReviewFailure):
                review.validate_evidence(
                    {"items": [{"asset_id": "a0001", "in_ms": 0, "out_ms": float("inf")}]}, request.assets
                )
