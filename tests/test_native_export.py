"""Native OpenShot acceptance contracts for verified exports."""

from __future__ import annotations

import importlib.util
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from fixtures import create_boundary_media
from video_composer.model import CutList, Scene, Source
from video_composer.openshot_cli import OpenShotCLI
from video_composer.pipeline import ComposeRequest, compose


from video_composer.preflight import (
    DEFAULT_OPENSHOT as OPENSHOT,
    DEFAULT_FFMPEG as FFMPEG,
    DEFAULT_FFPROBE as FFPROBE,
)
NATIVE = os.environ.get("VC_NATIVE") == "1"


def clip_signature(clip: dict) -> dict:
    """Only timeline properties are stable across OpenShot asset-thumbnail regeneration."""
    return {
        "id": clip.get("id"),
        "file_id": clip.get("file_id"),
        "timeline": clip.get("timeline"),
        "source": clip.get("source"),
    }


class VerifierPublicContractTest(unittest.TestCase):
    """The production verifier must be a public module, not pipeline-only glue."""

    def test_exposes_independent_verification_api(self) -> None:
        module = importlib.util.find_spec("video_composer.verify")
        self.assertIsNotNone(module, "native export verification requires video_composer.verify")


@unittest.skipUnless(NATIVE, "requires VC_NATIVE=1")
class NativeExportTest(unittest.TestCase):
    def _compose(self, root: Path) -> tuple[dict, Path, Path, Path]:
        source = root / "sources"
        work = root / "work"
        create_boundary_media(FFMPEG, source, 60)
        report = compose(ComposeRequest(source, work, 60, openshot_path=OPENSHOT, ffmpeg_path=FFMPEG, ffprobe_path=FFPROBE))
        return report, source, work, work / "first-film.osp"

    def test_reopen_audio_silence_boundaries_and_edit_isolation(self) -> None:
        from video_composer.verify import verify_freshness, verify_movie, verify_project

        with tempfile.TemporaryDirectory(prefix="video-composer-native-verify-") as temporary:
            report, _source, work, osp = self._compose(Path(temporary))
            cut_list = CutList.from_dict(json.loads((work / "cut-list.json").read_text(encoding="utf-8")))
            reopened = verify_project(OpenShotCLI(OPENSHOT), osp, cut_list)
            movie = verify_movie(FFMPEG, FFPROBE, work / "first-film.mp4", cut_list)
            verify_freshness(osp, work / "first-film.mp4", report)
            self.assertEqual(len(cut_list.scenes), len(reopened))
            self.assertEqual(len({scene["clip_id"] for scene in reopened}), len(cut_list.scenes))
            self.assertEqual(1800, movie["actual_frames"])
            self.assertEqual(2, movie["audio_channels"])
            self.assertEqual("stereo", movie["audio_layout"])
            self.assertTrue(movie["silence_intervals"])
            self.assertEqual({"1", "2"}, set(movie["audio_rms_db"]))
            self.assertTrue(all(value > -45 for value in movie["audio_rms_db"].values()))
            self.assertTrue(any(abs(item["frame"] - 930) <= 1 for item in movie["boundary_observations"]))
            self.assertEqual(len(cut_list.sources), len(report["source_integrity"]))

            copied = work / "edited-copy.osp"
            original_digest = hashlib.sha256(osp.read_bytes()).hexdigest()
            shutil.copy2(osp, copied)
            adapter = OpenShotCLI(OPENSHOT)
            session = adapter.start_session(copied)
            try:
                overview = adapter.call("timeline", "overview", session_id=session)
                data = overview.get("data", overview)
                clips = sorted((item for item in data["items"] if item.get("kind") == "clip"), key=lambda item: item["sequence"])
                adapter.call("clip", "get", clips[0]["id"], session_id=session)
                adapter.call("clip", "get", clips[1]["id"], session_id=session)
                first_before = clip_signature(clips[0])
                second_before = clip_signature(clips[1])
                adapter.call("clip", "set", clips[1]["id"], "--json", json.dumps({"position": 32.0}), session_id=session)
                adapter.call("project", "save", str(copied), "--overwrite", session_id=session)
            finally:
                adapter.stop_session(session, discard=True)
            reopened_session = adapter.start_session(copied)
            try:
                reopened = adapter.call("timeline", "overview", session_id=reopened_session)
                reopened_data = reopened.get("data", reopened)
                reopened_clips = sorted((item for item in reopened_data["items"] if item.get("kind") == "clip"), key=lambda item: item["sequence"])
                first_after = clip_signature(reopened_clips[0])
                second_after = clip_signature(reopened_clips[1])
            finally:
                adapter.stop_session(reopened_session)
            self.assertEqual(first_before, first_after)
            self.assertNotEqual(second_before, second_after)
            self.assertEqual(original_digest, hashlib.sha256(osp.read_bytes()).hexdigest())

    def test_stale_pair_is_rejected_with_verification_exit_code(self) -> None:
        from video_composer import cli
        from video_composer.verify import VerificationError, verify_freshness

        with tempfile.TemporaryDirectory(prefix="video-composer-native-stale-") as temporary:
            report, _source, work, osp = self._compose(Path(temporary))
            mp4 = work / "first-film.mp4"
            with mp4.open("r+b") as handle:
                handle.seek(0)
                handle.write(b"stale")
            with self.assertRaises(VerificationError):
                verify_freshness(osp, mp4, report)
            self.assertEqual(cli.EXIT_VERIFY, cli._classify_compose_error(VerificationError("stale")))

    def test_same_size_source_mutation_with_restored_mtime_is_detected_selected_only(self) -> None:
        from video_composer import verify
        from video_composer.verify import VerificationError

        with tempfile.TemporaryDirectory(prefix="video-composer-integrity-") as temporary:
            root = Path(temporary)
            selected = root / "selected.mp4"
            decoy = root / "decoy.mp4"
            selected.write_bytes(b"selected-source-bytes")
            decoy.write_bytes(b"not-selected")
            stat = selected.stat()
            digest = hashlib.sha256(selected.read_bytes()).hexdigest()
            source = Source(selected, stat.st_size, stat.st_mtime_ns, 30, True, digest)
            cut_list = CutList(1, 30, 30, (Scene(str(selected.resolve()), 0, 30, 0, 30, True),), (source,))
            reads: list[Path] = []
            original_hash = verify.hash_file

            def observe(path: Path) -> str:
                reads.append(path)
                return original_hash(path)

            with patch.object(verify, "hash_file", side_effect=observe):
                self.assertEqual([str(selected.resolve())], [item["path"] for item in verify.verify_source_integrity(cut_list)])
            self.assertEqual([selected], reads)
            selected.write_bytes(b"CHANGED!-source-bytes")
            os.utime(selected, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            with self.assertRaises(VerificationError):
                verify.verify_source_integrity(cut_list)

    def test_post_export_source_mutation_prevents_verified_report(self) -> None:
        from video_composer import cli, pipeline
        from video_composer.verify import VerificationError

        with tempfile.TemporaryDirectory(prefix="video-composer-post-export-integrity-") as temporary:
            root = Path(temporary)
            source = root / "sources"
            work = root / "work"
            create_boundary_media(FFMPEG, source, 60)
            target = source / "01-audio-blue.mp4"
            original_integrity = pipeline.verify_source_integrity

            def mutate_before_final_check(cut_list: CutList) -> list[dict]:
                before = target.stat()
                content = target.read_bytes()
                target.write_bytes(bytes([content[0] ^ 1]) + content[1:])
                os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
                return original_integrity(cut_list)

            request = ComposeRequest(source, work, 60, openshot_path=OPENSHOT, ffmpeg_path=FFMPEG, ffprobe_path=FFPROBE)
            with patch.object(pipeline, "verify_source_integrity", side_effect=mutate_before_final_check):
                with self.assertRaises(VerificationError) as raised:
                    compose(request)
            self.assertEqual(cli.EXIT_VERIFY, cli._classify_compose_error(raised.exception))
            self.assertFalse((work / "report.json").exists())


if __name__ == "__main__":
    unittest.main()
