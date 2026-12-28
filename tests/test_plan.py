"""Frame-accurate cut-list contract tests using only synthetic metadata."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from video_composer import cli, pipeline


MODEL_SPEC = importlib.util.find_spec("video_composer.model")
PIPELINE_CUTLIST_AVAILABLE = hasattr(pipeline, "build_cut_list")


@unittest.skipIf(MODEL_SPEC is None, "cut-list module is not available yet")
class CutListTest(unittest.TestCase):
    def setUp(self) -> None:
        from video_composer.model import Source

        self.Source = Source

    def _sources(self, frames: int) -> list[object]:
        return [
            self.Source(Path("/synthetic/z-last.mp4"), 1, 11, frames, True),
            self.Source(Path("/synthetic/a-first.mp4"), 2, 22, frames, False),
        ]

    def test_duration_boundaries_map_to_exact_project_frames(self) -> None:
        from video_composer.model import build_cut_list

        for duration, target in ((60, 1800), (300, 9000)):
            with self.subTest(duration=duration):
                cut_list = build_cut_list(self._sources(target), duration * 30)
                self.assertEqual(target, cut_list.target_frames)
                self.assertEqual(target, sum(scene.duration_frames for scene in cut_list.scenes))

    def test_sorted_sources_are_consumed_once_and_only_final_range_is_trimmed(self) -> None:
        from video_composer.model import build_cut_list

        sources = [
            self.Source(Path("/synthetic/z.mp4"), 1, 1, 1000, True),
            self.Source(Path("/synthetic/a.mp4"), 1, 1, 1000, False),
        ]
        cut_list = build_cut_list(sources, 1500)

        self.assertEqual(
            [
                ("/synthetic/a.mp4", 0, 1000, 0, 1000),
                ("/synthetic/z.mp4", 0, 500, 1000, 1500),
            ],
            [
                (
                    scene.source_path,
                    scene.source_in_frame,
                    scene.source_out_frame,
                    scene.timeline_in_frame,
                    scene.timeline_out_frame,
                )
                for scene in cut_list.scenes
            ],
        )

    def test_validation_rejects_duplicate_overlap_gap_and_zero_length_scenes(self) -> None:
        from video_composer.model import CutList, Scene, validate_cut_list

        source = "/synthetic/source.mp4"
        invalid_lists = (
            CutList(1, 30, 20, (Scene(source, 0, 10, 0, 10, True), Scene(source, 0, 10, 10, 20, True)), ()),
            CutList(1, 30, 20, (Scene(source, 0, 11, 0, 11, True), Scene(source, 10, 19, 11, 20, True)), ()),
            CutList(1, 30, 20, (Scene(source, 0, 10, 1, 11, True), Scene(source, 10, 19, 11, 20, True)), ()),
            CutList(1, 30, 20, (Scene(source, 0, 0, 0, 0, True), Scene(source, 1, 21, 0, 20, True)), ()),
        )
        for cut_list in invalid_lists:
            with self.subTest(cut_list=cut_list):
                with self.assertRaises(ValueError):
                    validate_cut_list(cut_list)

    def test_insufficient_material_reports_measured_deficit_and_allowed_suggestion(self) -> None:
        from video_composer.model import InsufficientMaterial, build_cut_list

        expectations = ((1799, None), (1800, 60), (8999, 299))
        for available, suggestion in expectations:
            with self.subTest(available=available):
                with self.assertRaises(InsufficientMaterial) as raised:
                    build_cut_list([self.Source(Path("/synthetic/a.mp4"), 1, 1, available, True)], 9000)
                error = raised.exception
                self.assertEqual(available, error.available_frames)
                self.assertEqual(9000, error.target_frames)
                self.assertEqual(9000 - available, error.missing_frames)
                self.assertEqual(suggestion, error.suggested_duration_seconds)
                if suggestion is None:
                    self.assertIn("add selected sources", error.advice)
                else:
                    self.assertTrue(60 <= suggestion <= 300)
                    self.assertLessEqual(suggestion * 30, available)


class CutListModuleContractTest(unittest.TestCase):
    def test_model_contract_is_available(self) -> None:
        self.assertIsNotNone(MODEL_SPEC, "frame cut-list model must be available")


@unittest.skipUnless(PIPELINE_CUTLIST_AVAILABLE, "pipeline has not adopted the validated cut-list yet")
class ValidatedCutListPipelineTest(unittest.TestCase):
    def _source(self, path: Path, frames: int, audio: bool) -> object:
        from video_composer.model import Source

        stat = path.stat()
        return Source(path, stat.st_size, stat.st_mtime_ns, frames, audio)

    def test_hashes_only_selected_distinct_sources_before_creating_project_and_persists_readable_cut_list(self) -> None:
        from video_composer.model import CutList

        with tempfile.TemporaryDirectory(prefix="video-composer-plan-") as temporary:
            root = Path(temporary)
            source_dir = root / "sources"
            work_dir = root / "work"
            source_dir.mkdir()
            selected_a = source_dir / "a.mp4"
            selected_b = source_dir / "b.mp4"
            unrelated = source_dir / "z-unselected.mp4"
            for path in (selected_a, selected_b, unrelated):
                path.write_bytes(path.name.encode("utf-8"))
            sources = {
                selected_a: self._source(selected_a, 1000, True),
                selected_b: self._source(selected_b, 1000, False),
                unrelated: self._source(unrelated, 9000, True),
            }
            hashes: list[Path] = []
            original_hash = pipeline._sha256

            def record_hash(path: Path) -> str:
                hashes.append(path)
                return original_hash(path)

            class RunnerSpy:
                def create_project(self, scenes: list[dict[str, object]], destination: Path) -> None:
                    self.scenes = scenes
                    self.hashes_at_create = list(hashes)
                    destination.write_bytes(b"osp")

                def reopen_and_export(self, project: Path, destination: Path, target_frames: int) -> dict[str, object]:
                    destination.write_bytes(b"mp4")
                    return {"overview": {}, "files": []}

            runner = RunnerSpy()
            request = pipeline.ComposeRequest(source_dir, work_dir, 60, openshot_path="unused", ffmpeg_path="unused", ffprobe_path="unused")
            with patch.object(pipeline, "_validate_request", return_value=(source_dir, work_dir)), patch.object(
                pipeline, "_probe_video", side_effect=lambda _tool, path: sources[path]
            ), patch.object(pipeline, "_sha256", side_effect=record_hash), patch.object(
                pipeline, "OpenShotCLI", return_value=runner
            ), patch.object(pipeline, "verify_project", return_value=[]), patch.object(
                pipeline, "verify_movie", return_value={
                    "actual_frames": 1800,
                    "audio_channels": 2,
                    "audio_layout": "stereo",
                    "silence_intervals": [],
                    "audio_rms_db": {},
                    "boundary_observations": [],
                }
            ):
                pipeline.compose(request)

            self.assertEqual([selected_a.resolve(), selected_b.resolve()], runner.hashes_at_create)
            self.assertNotIn(unrelated.resolve(), hashes)
            persisted = json.loads((work_dir / "cut-list.json").read_text(encoding="utf-8"))
            restored = CutList.from_dict(persisted)
            self.assertEqual(1800, restored.target_frames)
            self.assertEqual([selected_a.resolve(), selected_b.resolve()], [Path(source.path) for source in restored.sources])
            self.assertEqual(2, len(runner.scenes))
            self.assertEqual(0, runner.scenes[0]["timeline_start_frame"])
            self.assertEqual(1800, runner.scenes[-1]["timeline_end_frame"])

    def test_invalid_or_unstable_cut_list_stops_before_native_outputs(self) -> None:
        from video_composer.model import CutList, Scene, Source

        with tempfile.TemporaryDirectory(prefix="video-composer-plan-invalid-") as temporary:
            root = Path(temporary)
            source_dir = root / "sources"
            work_dir = root / "work"
            source_dir.mkdir()
            selected = source_dir / "a.mp4"
            selected.write_bytes(b"selected")
            stat = selected.stat()
            source = Source(selected, stat.st_size, stat.st_mtime_ns, 1800, True)
            invalid = CutList(1, 30, 1800, (Scene(str(selected.resolve()), 0, 1799, 0, 1799, True),), (source,))
            request = pipeline.ComposeRequest(source_dir, work_dir, 60, openshot_path="unused", ffmpeg_path="unused", ffprobe_path="unused")
            with patch.object(pipeline, "_validate_request", return_value=(source_dir, work_dir)), patch.object(
                pipeline, "build_cut_list", return_value=invalid
            ), patch.object(
                pipeline, "_probe_video", return_value=source
            ), patch.object(pipeline, "OpenShotCLI") as runner:
                with self.assertRaises(ValueError):
                    pipeline.compose(request)
            runner.assert_not_called()
            self.assertFalse((work_dir / "first-film.osp").exists())
            self.assertFalse((work_dir / "first-film.mp4").exists())
            self.assertFalse((work_dir / "report.json").exists())

    def test_changed_selected_source_stops_before_session_and_maps_to_material_exit(self) -> None:
        from video_composer.model import Source

        with tempfile.TemporaryDirectory(prefix="video-composer-plan-changed-") as temporary:
            root = Path(temporary)
            source_dir = root / "sources"
            work_dir = root / "work"
            source_dir.mkdir()
            selected = source_dir / "a.mp4"
            selected.write_bytes(b"selected")
            stat = selected.stat()
            source = Source(selected, stat.st_size, stat.st_mtime_ns, 1800, True)
            original_hash = pipeline._sha256

            def mutate_during_hash(path: Path) -> str:
                path.write_bytes(path.read_bytes() + b"!")
                return original_hash(path)

            request = pipeline.ComposeRequest(source_dir, work_dir, 60, openshot_path="unused", ffmpeg_path="unused", ffprobe_path="unused")
            with patch.object(pipeline, "_validate_request", return_value=(source_dir, work_dir)), patch.object(
                pipeline, "_probe_video", return_value=source
            ), patch.object(pipeline, "_sha256", side_effect=mutate_during_hash), patch.object(
                pipeline, "OpenShotCLI"
            ) as runner:
                with self.assertRaises(pipeline.SourceChanged) as raised:
                    pipeline.compose(request)
            runner.assert_not_called()
            self.assertEqual(cli.EXIT_MATERIAL, cli._classify_compose_error(raised.exception))
            self.assertFalse((work_dir / "first-film.osp").exists())
            self.assertFalse((work_dir / "first-film.mp4").exists())
            self.assertFalse((work_dir / "report.json").exists())


class PipelineCutListContractTest(unittest.TestCase):
    def test_pipeline_uses_validated_cut_list_contract(self) -> None:
        self.assertTrue(PIPELINE_CUTLIST_AVAILABLE, "pipeline must build and validate CutList before OpenShot")


if __name__ == "__main__":
    unittest.main()
