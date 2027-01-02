"""Native OpenShot acceptance contracts for verified exports."""

from __future__ import annotations

from fractions import Fraction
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

from fixtures import create_boundary_media, create_media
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


class SourceCandidateTest(unittest.TestCase):
    def test_last_sample_uses_one_in_window_picture(self) -> None:
        from video_composer.verify import _source_candidates

        # OpenShot maps each group of five output frames to source 0,1,2,3,3.
        # At 40/30 the next group's first PTS rounds down to 1333 ms.
        video = {"r_frame_rate": "24/1", "avg_frame_rate": "24/1"}
        pts = [round(Fraction(n * 1000, 24)) for n in range(36)]

        def last(stop, stamps):
            scene = Scene("source.mkv", 5, stop, 10, stop + 5, False)
            frames = json.dumps({"frames": [{"pts": 2000 + t} for t in stamps]})
            result = subprocess.CompletedProcess([], 0, frames, "")
            with patch.object(subprocess, "run", return_value=result):
                return _source_candidates(FFPROBE, scene, scene.timeline_out_frame - 1,
                                          (2000, Fraction(1, 1000)), video)

        for stop, frame in ((32, 25), (33, 26), (34, 27)):
            with self.subTest(stop=stop):
                self.assertEqual((Fraction(pts[frame], 1000),), last(stop, pts))
        self.assertEqual((Fraction(39, 30),), last(40, pts))
        self.assertEqual((Fraction(30, 30),), last(31, pts))
        self.assertEqual((Fraction(31, 30),), last(32, pts[:23] + pts[24:]))


@unittest.skipUnless(NATIVE, "requires VC_NATIVE=1")
class NativeExportTest(unittest.TestCase):
    def _compose(self, root: Path) -> tuple[dict, Path, Path, Path]:
        source = root / "sources"
        work = root / "work"
        create_boundary_media(FFMPEG, source, 60)
        report = compose(ComposeRequest(source, work, 60, openshot_path=OPENSHOT, ffmpeg_path=FFMPEG, ffprobe_path=FFPROBE))
        return report, source, work, work / "first-film.osp"

    def test_native_frame_rate_conversion(self) -> None:
        self._check_native_conversion(13)

    def test_native_last_frame_conversion(self) -> None:
        self._check_native_conversion(25)

    def _check_native_conversion(self, change: int) -> None:
        from video_composer.verify import VerificationError, verify_freshness

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            source, work = root / "source", root / "work"
            source.mkdir()
            first = source / "01-change.mp4"
            subprocess.run([
                FFMPEG, "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                f"color=red:s=320x180:r=24,drawbox=color=blue:t=fill:enable='gte(n,{change})'",
                "-frames:v", "26", "-c:v", "libx264", "-preset", "ultrafast", str(first),
            ], check=True, timeout=30)
            second = create_media(FFMPEG, source / "02-green.mp4", with_audio=False, duration_seconds=60,
                                  color="green")
            for path, count in ((first, 26), (second, 1800)):
                decoded = subprocess.check_output([
                    FFPROBE, "-v", "error", "-count_frames", "-select_streams", "V:0",
                    "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", str(path),
                ], timeout=30)
                self.assertEqual(count, int(decoded))

            try:
                report = compose(ComposeRequest(source, work, 60, openshot_path=OPENSHOT,
                                                ffmpeg_path=FFMPEG, ffprobe_path=FFPROBE))
            except VerificationError as error:
                self.fail(f"Correct frame-rate conversion rejected: {error}")
            self.assertEqual("verified", report["status"])
            self.assertEqual(1800, report["actual_frames"])
            self.assertEqual(report, json.loads((work / "report.json").read_text()))
            movie, project = work / "first-film.mp4", work / "first-film.osp"
            self.assertEqual((str(movie), str(project)), (report["mp4_path"], report["osp_path"]))
            verify_freshness(project, movie, report)
            reopened = report["reopened_scenes"]
            self.assertEqual(2, len({row["clip_id"] for row in reopened}))
            self.assertEqual([(str(first), 0, 32), (str(second), 32, 1800)], [
                (row["source_path"], row["timeline_start_frame"], row["timeline_end_frame"]) for row in reopened
            ])

            positions = "between(n,15,17)+between(n,31,32)" if change == 13 else "between(n,29,33)"
            rgb = subprocess.check_output([
                FFMPEG, "-v", "error", "-nostdin", "-i", str(movie), "-vf",
                f"select='{positions}',scale=1:1", "-frames:v", "5",
                "-fps_mode", "passthrough", "-pix_fmt", "rgb24", "-f", "rawvideo", "-",
            ], timeout=30)
            self.assertEqual(15, len(rgb))
            colors = [tuple(rgb[i:i + 3]) for i in range(0, 15, 3)]
            red, blue, green = (255, 0, 0), (0, 0, 255), (0, 128, 0)
            expected = (((red,), (red, blue), (blue,), (blue,), (green,)) if change == 13 else
                        ((red,), (red,), (blue,), (green,), (green,)))
            for observed, choices in zip(colors, expected):
                self.assertTrue(any(max(abs(x - y) for x, y in zip(observed, color)) <= 10
                                    for color in choices), colors)
            print(f"24 to 30 fps RGB with change at source frame {change}: {colors}")

    def test_last_frame_cut_controls(self) -> None:
        from test_export_guards import _picture_case
        from video_composer.verify import VerificationError, verify_movie

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            blue = ",drawbox=color=blue:t=fill:enable='gte(n,{})'"
            first = _picture_case(root / "change.mp4", seconds=None, picture=(
                "color=red:s=160x90:r=24:d=2" + blue.format(25) + ",trim=end_frame=26"))
            second = _picture_case(root / "green.mp4", seconds=None, picture="color=green:s=160x90:r=30:d=60")
            cut = CutList(1, 30, 1800, (Scene(str(first), 0, 32, 0, 32, False),
                                       Scene(str(second), 0, 1768, 32, 1800, False)), ())
            for change, green, error in ((31, 32, None), (32, 32, 31), (31, 31, 31), (31, 33, 32)):
                with self.subTest(change=change, green=green):
                    picture = ("color=red:s=160x90:r=30:d=60" + blue.format(change)
                               + f",drawbox=color=green:t=fill:enable='gte(n,{green})'")
                    movie = _picture_case(root / f"film-{change}-{green}.mp4", picture=picture)
                    if error is None:
                        self.assertEqual(1800, verify_movie(FFMPEG, FFPROBE, movie, cut)["actual_frames"])
                    else:
                        with self.assertRaisesRegex(VerificationError, rf"Scene image.*frame {error}\b"):
                            verify_movie(FFMPEG, FFPROBE, movie, cut)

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
