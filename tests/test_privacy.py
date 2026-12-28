"""Privacy-negative tests use synthetic files and the real macOS sandbox probe."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from video_composer import review
from video_composer.model import Source


JPEG = b"\xff\xd8\xff\xda\x00\x02\x00\xff\xd9"


class PrivacyTest(unittest.TestCase):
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
