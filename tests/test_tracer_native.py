"""Native OpenShot tracer: save, stop, reopen, and export synthetic media."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from fixtures import create_media
from video_composer import pipeline
from video_composer.pipeline import ComposeRequest, compose


from video_composer.preflight import (
    DEFAULT_OPENSHOT as OPENSHOT,
    DEFAULT_FFMPEG as FFMPEG,
    DEFAULT_FFPROBE as FFPROBE,
)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires VC_NATIVE=1")
class TracerNativeTest(unittest.TestCase):
    def test_compose_saves_reopens_and_exports_exact_native_film(self) -> None:
        with tempfile.TemporaryDirectory(prefix="video-composer-native-") as temporary:
            root = Path(temporary)
            source = root / "sources"
            work = root / "work"
            audio = create_media(FFMPEG, source / "audio.mp4", with_audio=True, rate=60)
            silent = create_media(FFMPEG, source / "silent.mp4", with_audio=False)
            before = {path.name: sha256(path) for path in (audio, silent)}

            report = compose(
                ComposeRequest(
                    source_dir=source,
                    work_dir=work,
                    duration_seconds=60,
                    description="synthetic tracer",
                    openshot_path=OPENSHOT,
                    ffmpeg_path=FFMPEG,
                    ffprobe_path=FFPROBE,
                )
            )

            osp = work / "first-film.osp"
            mp4 = work / "first-film.mp4"
            self.assertTrue(osp.is_file())
            self.assertTrue(mp4.is_file())
            self.assertEqual(before, {path.name: sha256(path) for path in (audio, silent)})
            self.assertEqual(1800, report["actual_frames"])
            self.assertEqual(str(osp.resolve()), report["osp_path"])
            self.assertEqual(str(mp4.resolve()), report["mp4_path"])

            metadata = json.loads(
                subprocess.run(
                    [
                        FFPROBE,
                        "-v",
                        "error",
                        "-count_frames",
                        "-show_streams",
                        "-of",
                        "json",
                        str(mp4),
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=60,
                ).stdout
            )
            video = next(stream for stream in metadata["streams"] if stream["codec_type"] == "video")
            audio_stream = next(stream for stream in metadata["streams"] if stream["codec_type"] == "audio")
            self.assertEqual("1800", video["nb_read_frames"])
            self.assertEqual(2, int(audio_stream["channels"]))

            cut_list = json.loads((work / "cut-list.json").read_text(encoding="utf-8"))
            self.assertEqual(2, len(cut_list["scenes"]))
            first, second = cut_list["scenes"]
            self.assertEqual(0, first["timeline_in_frame"])
            self.assertEqual(31 * 30, first["timeline_out_frame"])
            self.assertEqual(first["timeline_out_frame"], second["timeline_in_frame"])
            self.assertEqual(1800, second["timeline_out_frame"])
            self.assertEqual(
                1800,
                sum(scene["source_out_frame"] - scene["source_in_frame"] for scene in cut_list["scenes"]),
            )

    def test_records_atomic_states_and_readback_before_publishing_report(self) -> None:
        with tempfile.TemporaryDirectory(prefix="video-composer-state-") as temporary:
            root = Path(temporary)
            source = root / "sources"
            work = root / "work"
            create_media(FFMPEG, source / "audio.mp4", with_audio=True)
            create_media(FFMPEG, source / "silent.mp4", with_audio=False)
            job_states: list[str] = []
            original_write = pipeline.write_json_atomic

            def observe_write(path: Path, payload: dict) -> None:
                if path.name == "job.json":
                    job_states.append(payload["status"])
                original_write(path, payload)

            with patch.object(pipeline, "write_json_atomic", side_effect=observe_write):
                report = compose(
                    ComposeRequest(
                        source_dir=source,
                        work_dir=work,
                        duration_seconds=60,
                        openshot_path=OPENSHOT,
                        ffmpeg_path=FFMPEG,
                        ffprobe_path=FFPROBE,
                    )
                )

            self.assertEqual(["preparing", "project_saved", "exporting", "verified"], job_states)
            job = json.loads((work / "job.json").read_text(encoding="utf-8"))
            cut_list = json.loads((work / "cut-list.json").read_text(encoding="utf-8"))
            disk_report = json.loads((work / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(1, job["schema_version"])
            self.assertEqual(1, cut_list["schema_version"])
            self.assertEqual(1, disk_report["schema_version"])
            self.assertEqual("verified", job["status"])
            self.assertGreaterEqual(disk_report["verified_at_ns"], (work / "first-film.osp").stat().st_mtime_ns)
            self.assertGreaterEqual(disk_report["verified_at_ns"], (work / "first-film.mp4").stat().st_mtime_ns)
            self.assertEqual(sha256(work / "first-film.osp"), disk_report["osp_sha256"])
            self.assertEqual(sha256(work / "first-film.mp4"), disk_report["mp4_sha256"])
            self.assertTrue(report["fresh_readback"]["files"])
            self.assertEqual(len(cut_list["scenes"]), report["fresh_readback"]["overview"]["data"]["counts"]["clips"])

    def test_export_failure_is_observable_without_success_report(self) -> None:
        with tempfile.TemporaryDirectory(prefix="video-composer-failure-") as temporary:
            root = Path(temporary)
            source = root / "sources"
            work = root / "work"
            create_media(FFMPEG, source / "audio.mp4", with_audio=True)
            create_media(FFMPEG, source / "silent.mp4", with_audio=False)
            request = ComposeRequest(source, work, 60, openshot_path=OPENSHOT, ffmpeg_path=FFMPEG, ffprobe_path=FFPROBE)
            with patch.object(pipeline.OpenShotCLI, "reopen_and_export", side_effect=RuntimeError("injected export failure")):
                with self.assertRaisesRegex(RuntimeError, "injected export failure"):
                    compose(request)
            job = json.loads((work / "job.json").read_text(encoding="utf-8"))
            self.assertEqual("failed", job["status"])
            self.assertEqual("exporting", job["stage"])
            self.assertFalse((work / "report.json").exists())


if __name__ == "__main__":
    unittest.main()
