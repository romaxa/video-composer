"""Frame-accurate cut-list contract tests using only synthetic metadata."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from video_composer import cli, pipeline
from video_composer.verify import VerificationError, hash_file, verify_freshness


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
        sources = (self.Source(Path(source), 1, 1, 21, True),)
        invalid = (
            ("Duplicate source frame range", (0, 10, 0, 10), (0, 10, 10, 20)),
            ("Overlapping source frame ranges", (0, 11, 0, 11), (10, 19, 11, 20)),
            ("Output timeline must be contiguous", (0, 10, 1, 11), (10, 19, 11, 20)),
            ("Invalid source frame range", (0, 0, 0, 0), (1, 21, 0, 20)),
        )
        for reason, first, second in invalid:
            scenes = (Scene(source, *first, True), Scene(source, *second, True))
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                validate_cut_list(CutList(1, 30, 20, scenes, sources))

    def test_content_ranges(self) -> None:
        from video_composer.model import CutList, Scene, validate_cut_list

        a, b = (self.Source(Path("/synthetic") / name, 1, 1, 2000, True, "a" * 64)
                for name in ("a.mp4", "b.mp4"))

        def check(start):
            scenes = (Scene(a.resolved_path, 0, 900, 0, 900, True),
                      Scene(b.resolved_path, start, start + 900, 900, 1800, True))
            validate_cut_list(CutList(1, 30, 1800, scenes, (a, b)))

        with self.assertRaisesRegex(ValueError, "Duplicate source frame range"):
            check(0)
        with self.assertRaisesRegex(ValueError, "Overlapping source frame ranges"):
            check(899)
        check(900)
        check(1000)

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

    def _revision_case(self, change=None, *, extra_measurements=None):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            source, work = root / "source", root / "work"
            source.mkdir()
            paths = [source / name for name in ("a.mp4", "b.mp4")]
            for path in paths:
                path.write_bytes(path.name.encode())
            project, movie = work / "first-film.osp", work / "first-film.mp4"
            events, sessions = [], []
            hashed, swaps = [], []

            def swap(path, content):
                before = path.stat()
                replacement = work / "replacement"
                replacement.write_bytes(content)
                replacement.replace(path)
                os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
                after = path.stat()
                self.assertEqual(before.st_size, after.st_size)
                self.assertEqual(before.st_mtime_ns, after.st_mtime_ns)
                self.assertNotEqual(before.st_ino, after.st_ino)
                swaps.append(change)

            def pair_hash(path):
                if path not in (project, movie):
                    return hash_file(path)
                self.assertEqual(events[-1], "verifying")
                if change == "swap-project" and path == movie:
                    self.assertEqual(hashed, [project])
                    self.assertEqual(project.read_bytes(), b"project")
                    swap(project, b"PROJECT")
                if change == "swap-identical-movie" and path == project:
                    swap(movie, movie.read_bytes())
                digest = hash_file(path)
                hashed.append(path)
                if change == "swap-movie" and path == movie:
                    swap(movie, b"MOVIE")
                if change in ("remove-osp", "remove-mp4") and path == movie:
                    (project if change == "remove-osp" else movie).unlink()
                return digest

            def replace_at(point, path):
                if change == point:
                    before = path.stat()
                    data = path.read_bytes()
                    path.write_bytes(bytes([data[0] ^ 1]) + data[1:])
                    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
                    self.assertEqual(path.stat().st_size, before.st_size)
                    self.assertEqual(path.stat().st_mtime_ns, before.st_mtime_ns)

            def progress(stage):
                events.append(stage)
                if stage == "verified":
                    self.assertTrue(report.is_file())
                if stage in ("project_saved", "exporting"):
                    replace_at(stage, project)
                if stage == "verifying":
                    replace_at(stage, movie)

            def editor(*args, session_id=None, **kwargs):
                command = args[:2]
                if command == ("session", "start"):
                    sessions.append(args[2:])
                    return {"session_id": "fresh" if args[2:] else "create"}
                if command == ("session", "stop") and session_id == "create":
                    replace_at("stop-project", project)
                if command == ("session", "stop") and session_id == "fresh":
                    replace_at("stop-movie", movie)
                if command == ("project", "get"):
                    return {"layers": [{"number": 1}]}
                if command == ("project", "save"):
                    Path(args[2]).write_bytes(b"project")
                if command == ("export", "start"):
                    self.assertEqual(session_id, "fresh")
                    return {"job_id": "job"}
                if command == ("export", "status"):
                    movie.write_bytes(b"movie")
                    return {"job_id": "job", "state": "completed"}
                if command == ("timeline", "overview"):
                    self.assertEqual(session_id, "fresh")
                    replace_at("overview", movie)
                    replace_at("overview-project", project)
                    return {"items": [
                        {"kind": "clip", "id": f"clip-{i}", "file_id": str(i),
                         "timeline": {"start": i * 30, "end": (i + 1) * 30},
                         "source": {"trim": {"start": 0, "end": 30}}}
                        for i in range(2)
                    ]}
                if command == ("file", "list"):
                    return [{"id": "0"}, {"id": "1"}]
                if command == ("file", "get"):
                    return {"id": args[2], "path": str(paths[int(args[2])])}

            def measurements(*args):
                replace_at("verify-project", project)
                replace_at("verify-movie", movie)
                return {"actual_frames": 1800, **(extra_measurements or {})}

            resolve = Path.resolve

            def resolve_path(path, *args, **kwargs):
                value = resolve(path, *args, **kwargs)
                if path == work / "selection-trace.json" and "verifying" in events:
                    replace_at("report", movie)
                return value

            request = pipeline.ComposeRequest(source, work, 60, openshot_path="/bin/echo",
                                              ffmpeg_path="/bin/echo", ffprobe_path="/bin/echo",
                                              progress=progress)
            job, report = work / "job.json", work / "report.json"
            with patch.object(pipeline, "_probe_video", side_effect=lambda _, p: self._source(p, 900, True)), \
                    patch.object(pipeline.OpenShotCLI, "call", side_effect=editor), \
                    patch.object(Path, "resolve", resolve_path), \
                    patch("video_composer.verify.hash_file", side_effect=pair_hash), \
                    patch.object(pipeline, "verify_movie", side_effect=measurements):
                if change:
                    with self.assertRaises(VerificationError) as raised:
                        pipeline.compose(request)
                    if change.startswith("swap-"):
                        self.assertEqual(swaps, [change])
                        self.assertEqual(hashed, [project, movie])
                    if change.startswith("remove-"):
                        self.assertEqual(hashed, [project, movie])
                        self.assertIsInstance(raised.exception.__cause__, FileNotFoundError)
                        self.assertIn("first-film." + change.split("-")[1], str(raised.exception))
                    self.assertEqual(cli.EXIT_VERIFY, cli._classify_compose_error(raised.exception))
                    state = json.loads(job.read_text())
                    self.assertEqual(state["status"], "failed")
                    self.assertNotIn("verified", events)
                    self.assertFalse(report.exists())
                    if change in ("stop-project", "project_saved", "exporting"):
                        self.assertEqual(sessions, [()])
                        self.assertFalse(movie.exists())
                        if change == "stop-project":
                            self.assertNotIn("project_saved", events)
                    else:
                        self.assertEqual(state["stage"], "verifying")
                        if change in ("stop-movie", "overview", "overview-project"):
                            self.assertNotIn("verifying", events)
                    return
                pipeline.compose(request)
            self.assertEqual(sessions, [(), ("--project", str(project))])
            saved = json.loads(report.read_text())
            self.assertEqual(saved["status"], "verified")
            self.assertEqual(saved["run_id"], json.loads(job.read_text())["run_id"])
            self.assertEqual(json.loads(job.read_text())["status"], "verified")
            self.assertEqual(events[-1], "verified")
            for key, output in (("osp", project), ("mp4", movie)):
                self.assertEqual(saved[f"{key}_path"], str(output))
                self.assertEqual(saved[f"{key}_sha256"], hashlib.sha256(output.read_bytes()).hexdigest())
            self.assertEqual(saved["reopened_scenes"], [
                {"clip_id": f"clip-{i}", "source_path": str(path),
                 "timeline_start_frame": i * 900, "timeline_end_frame": (i + 1) * 900,
                 "source_start_frame": 0, "source_end_frame": 900}
                for i, path in enumerate(paths)
            ])

    def test_project_revision_during_verification(self):
        self._revision_case("verify-project")

    def test_project_revision_before_reopen(self):
        for point in ("stop-project", "project_saved", "exporting"):
            with self.subTest(point=point):
                self._revision_case(point)

    def test_unchanged_pair_and_fresh_clip_links(self):
        self._revision_case()

    def test_swap_during_pair_hash(self):
        for change in ("swap-project", "swap-movie", "swap-identical-movie"):
            with self.subTest(change=change):
                self._revision_case(change)

    def _verified_pair(self, root):
        project, movie = root / "film.osp", root / "film.mp4"
        project.write_bytes(b"project")
        movie.write_bytes(b"movie")
        report = dict(status="verified", osp_path=str(project), mp4_path=str(movie),
                      osp_sha256=hash_file(project), mp4_sha256=hash_file(movie),
                      verified_at_ns=max(project.stat().st_mtime_ns, movie.stat().st_mtime_ns))
        self.assertIsNone(verify_freshness(project, movie, report))
        return project, movie, report

    def test_cyclic_output_link_is_a_verification_failure(self):
        for kind in ("osp", "mp4"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory(prefix="vc-") as temp:
                root = Path(temp).resolve()
                project, movie, report = self._verified_pair(root)
                target = project if kind == "osp" else movie
                target.unlink()
                target.symlink_to(target.name)
                with self.assertRaises(VerificationError) as raised:
                    verify_freshness(project, movie, report)
                self.assertIsInstance(raised.exception.__cause__, (OSError, RuntimeError))
                self.assertIn("resolve", str(raised.exception))
                self.assertIn(str(target), str(raised.exception))
                with patch.object(cli, "run_preflight"), patch.object(cli, "compose", side_effect=raised.exception), \
                        contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
                    code = cli.main(["compose", "--source", str(root), "--work", str(root / "work"),
                                     "--duration-seconds", "60"])
                self.assertEqual(6, code)
                self.assertEqual("", out.getvalue())

    def test_freshness_preserves_unrelated_runtime_errors(self):
        with tempfile.TemporaryDirectory(prefix="vc-") as temp:
            project, movie, report = self._verified_pair(Path(temp).resolve())
            failure = RuntimeError("hash failed")
            with patch("video_composer.verify.hash_file", side_effect=failure), self.assertRaises(RuntimeError) as raised:
                verify_freshness(project, movie, report)
            self.assertIs(raised.exception, failure)

    def test_unreadable_output_pair(self):
        for kind in ("osp", "mp4"):
            for stage in ("resolve", "stat", "read", "remove"):
                with self.subTest(kind=kind, stage=stage), tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary).resolve()
                    project, movie, report = self._verified_pair(root)
                    target = project if kind == "osp" else movie
                    resolve, stat = Path.resolve, Path.stat
                    hashed = []

                    def resolve_path(path):
                        if stage == "resolve" and path == target:
                            raise PermissionError
                        return path if stage == "stat" else resolve(path)

                    def stat_path(path):
                        if stage == "stat" and path == target:
                            raise PermissionError
                        return stat(path)

                    def read_path(path):
                        if stage == "read" and path == target:
                            raise PermissionError
                        digest = hash_file(path)
                        hashed.append(path)
                        if stage == "remove" and path == movie:
                            target.unlink()
                        return digest

                    with patch.object(Path, "resolve", resolve_path), patch.object(Path, "stat", stat_path), \
                            patch("video_composer.verify.hash_file", side_effect=read_path), \
                            self.assertRaises((OSError, VerificationError)) as raised:
                        verify_freshness(project, movie, report)
                    error = raised.exception
                    self.assertIsInstance(error, VerificationError)
                    self.assertIsInstance(error.__cause__, FileNotFoundError if stage == "remove" else PermissionError)
                    self.assertIn(target.name, str(error))
                    self.assertIn("stat" if stage == "remove" else stage, str(error))
                    self.assertEqual(6, cli._classify_compose_error(error))
                    if stage in ("resolve", "stat"):
                        self.assertFalse(hashed)
                    if stage == "remove":
                        self.assertEqual(hashed, [project, movie])
                        with patch.object(cli, "run_preflight"), patch.object(cli, "compose", side_effect=error), \
                                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
                            code = cli.main(["compose", "--source", str(root), "--work", str(root / "work"),
                                             "--duration-seconds", "60"])
                        self.assertEqual(cli.EXIT_VERIFY, code)
                        self.assertEqual("", out.getvalue())
            with self.subTest(removed=kind):
                self._revision_case("remove-" + kind)

    def test_stale_report_fields(self):
        with tempfile.TemporaryDirectory() as temporary:
            project, movie, report = self._verified_pair(Path(temporary).resolve())
            for key, stale in (("status", "failed"), ("verified_at_ns", report["verified_at_ns"] - 1),
                               ("osp_path", str(movie)), ("mp4_path", str(project)),
                               ("osp_sha256", report["mp4_sha256"]), ("mp4_sha256", report["osp_sha256"])):
                with self.subTest(key=key), self.assertRaises(VerificationError):
                    verify_freshness(project, movie, {**report, key: stale})
            self.assertIsNone(verify_freshness(project, movie, report))

    def test_movie_revision_during_verification(self):
        self._revision_case("verify-movie")

    def test_output_revision_after_export(self):
        for point in ("overview", "overview-project", "stop-movie", "verifying", "report"):
            with self.subTest(point=point):
                self._revision_case(point)

    def test_measurements_cannot_override_output_identity(self):
        self._revision_case(extra_measurements={
            "osp_path": "other.osp", "osp_sha256": "a" * 64,
            "mp4_path": "other.mp4", "mp4_sha256": "b" * 64,
        })

    def test_copy_shortfall_and_unique_tail(self) -> None:
        from video_composer.model import CutList, InsufficientMaterial

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            source = root / "source"
            source.mkdir()
            a, b, c, tail = (source / name for name in ("a.mp4", "b.mp4", "c.mp4", "d.mp4"))
            a.write_bytes(b"one")
            b.write_bytes(b"one")
            self.assertFalse(a.samefile(b))
            short = pipeline.ComposeRequest(source, root / "short", 60, openshot_path="/bin/echo",
                                            ffmpeg_path="/bin/echo", ffprobe_path="/bin/echo")
            with patch.object(pipeline, "_probe_video", side_effect=lambda _, p: self._source(p, 900, True)), \
                    patch.object(pipeline, "OpenShotCLI") as adapter:
                adapter.side_effect = AssertionError("Copies reached OpenShot")
                with self.assertRaises(InsufficientMaterial) as raised:
                    pipeline.compose(short)
                adapter.assert_not_called()
            error = raised.exception
            self.assertEqual((900, 1800, 900), (error.available_frames, error.target_frames, error.missing_frames))
            self.assertIsNone(error.suggested_duration_seconds)
            self.assertEqual(4, cli._classify_compose_error(error))
            for name in ("first-film.osp", "first-film.mp4", "report.json"):
                self.assertFalse((short.work_dir / name).exists())

            c.write_bytes(b"two")
            tail.write_bytes(b"end")
            work = root / "work"
            request = pipeline.ComposeRequest(source, work, 60, openshot_path="/bin/echo",
                                              ffmpeg_path="/bin/echo", ffprobe_path="/bin/echo")

            def save(scenes, dest):
                dest.write_bytes(b"osp")
                runner._saved_sha256 = hash_file(dest)

            def export(osp, dest, count):
                dest.write_bytes(b"mp4")
                runner._exported_sha256 = hash_file(dest)
                return {}

            with patch.object(pipeline, "_probe_video", side_effect=lambda _, p: self._source(p, 900, True)) as probe, \
                    patch.object(pipeline, "_sha256", wraps=pipeline._sha256) as digest, \
                    patch.object(pipeline, "OpenShotCLI") as adapter, \
                    patch.object(pipeline, "verify_project", return_value=[]), \
                    patch.object(pipeline, "verify_movie", return_value={"actual_frames": 1800}):
                runner = adapter.return_value
                runner.create_project.side_effect = save
                runner.reopen_and_export.side_effect = export
                report = pipeline.compose(request)
            self.assertEqual([a, b, c], [call.args[1] for call in probe.call_args_list])
            self.assertEqual([a, b, c], [call.args[0] for call in digest.call_args_list])
            payload = json.loads((work / "cut-list.json").read_text())
            cut = CutList.from_dict(payload)
            self.assertEqual(report["run_id"], payload["run_id"])
            self.assertEqual(1800, cut.target_frames)
            self.assertEqual([a, c], [row.path for row in cut.sources])
            self.assertEqual([(str(a), 0, 900), (str(c), 0, 900)],
                             [(s.source_path, s.source_in_frame, s.source_out_frame) for s in cut.scenes])
            runner.create_project.assert_called_once_with(pipeline._adapter_scenes(cut.scenes), work / "first-film.osp")

    def test_changed_earlier_source_stops_before_project(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            source = root / "source"
            source.mkdir()
            a, b = source / "a.mp4", source / "b.mp4"
            a.write_bytes(b"one")
            b.write_bytes(b"two")

            def probe(_, path):
                if path == b:
                    a.write_bytes(b"changed")
                return self._source(path, 900, True)

            request = pipeline.ComposeRequest(source, root / "work", 60, openshot_path="/bin/echo",
                                              ffmpeg_path="/bin/echo", ffprobe_path="/bin/echo")
            with patch.object(pipeline, "_probe_video", side_effect=probe), patch.object(pipeline, "OpenShotCLI") as runner:
                with self.assertRaises(pipeline.SourceChanged):
                    pipeline.compose(request)
                runner.assert_not_called()
            self.assertFalse((request.work_dir / "cut-list.json").exists())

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
                    self._saved_sha256 = hash_file(destination)

                def reopen_and_export(self, project: Path, destination: Path, target_frames: int) -> dict[str, object]:
                    destination.write_bytes(b"mp4")
                    self._exported_sha256 = hash_file(destination)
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
