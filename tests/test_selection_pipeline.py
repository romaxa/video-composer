"""Selection-to-compose integration checks using synthetic local files only."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch

from video_composer import cli, pipeline
from video_composer.model import Source
from video_composer.preflight import PreflightResult, ToolPaths
from video_composer.verify import hash_file


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "compose"
from video_composer.select import CandidateInterval, SelectionResult, SelectionTrace, select_candidates


class SelectionPipelineTest(unittest.TestCase):
    def test_index_sources_reaches_late_file_without_changing_legacy_selector(self) -> None:
        self.assertTrue(
            hasattr(pipeline, "_index_sources"), "phase-2 composition must index all eligible sources"
        )
        with tempfile.TemporaryDirectory(prefix="video-composer-selection-") as temporary:
            root = Path(temporary)
            paths = [root / name for name in ("a.mp4", "b.mp4", "z-late.mp4")]
            for path in paths:
                path.write_bytes(path.name.encode())
            with patch.object(
                pipeline, "_probe_video", side_effect=lambda _tool, path: Source(path, 1, 1, 900, True)
            ) as probe:
                catalog = pipeline._index_sources("ffprobe", root)
            self.assertEqual(paths, [source.path for source in catalog])
            self.assertEqual(3, probe.call_count)

    def test_trace_is_atomic_and_exactly_matches_selected_cut_list(self) -> None:
        with tempfile.TemporaryDirectory(prefix="video-composer-trace-") as temporary:
            root = Path(temporary)
            source_path = root / "late.mp4"
            source_path.write_bytes(b"late")
            stat = source_path.stat()
            source = Source(source_path, stat.st_size, stat.st_mtime_ns, 1_800, True)
            result = select_candidates(
                (
                    CandidateInterval(
                        source, 300, 900, "a0001", event_id="late", action="turn", complete=True
                    ),
                ),
                target_frames=600,
            )
            trace_path = pipeline._write_selection_trace(root, "run", result.cut_list, result.trace)
            payload = json.loads(trace_path.read_text(encoding="utf-8"))
            self.assertEqual(1, payload["schema_version"])
            self.assertEqual(
                [(300, 900)], [(row["source_in_frame"], row["source_out_frame"]) for row in payload["scenes"]]
            )
            self.assertEqual("00:00.000", payload["scenes"][0]["timeline_in_time"])
            self.assertTrue(payload["scenes"][0]["reason"])

    def test_late_selected_source_reaches_native_adapter_and_published_trace(self) -> None:
        with tempfile.TemporaryDirectory(prefix="video-composer-selected-") as temporary:
            root = Path(temporary)
            source_dir, work = root / "sources", root / "work"
            source_dir.mkdir()
            late = source_dir / "z-late.mp4"
            late.write_bytes(b"late")
            stat = late.stat()
            source = Source(late, stat.st_size, stat.st_mtime_ns, 1_800, True)
            selection = select_candidates(
                (
                    CandidateInterval(
                        source, 0, 1_800, "a0099", event_id="late", action="finish", complete=True
                    ),
                ),
                target_frames=1_800,
            )

            class Adapter:
                scenes: list[dict[str, object]]

                def create_project(self, scenes: list[dict[str, object]], destination: Path) -> None:
                    self.scenes = scenes
                    destination.write_bytes(b"osp")
                    self._saved_sha256 = hash_file(destination)

                def reopen_and_export(
                    self, _project: Path, destination: Path, _frames: int
                ) -> dict[str, object]:
                    destination.write_bytes(b"mp4")
                    self._exported_sha256 = hash_file(destination)
                    return {"overview": {}, "files": []}

            adapter = Adapter()
            request = pipeline.ComposeRequest(
                source_dir,
                work,
                60,
                review_mode="codex",
                openshot_path="unused",
                ffmpeg_path="unused",
                ffprobe_path="unused",
            )
            movie = {
                "actual_frames": 1_800,
                "audio_channels": 2,
                "audio_layout": "stereo",
                "silence_intervals": [],
                "audio_rms_db": {},
                "boundary_observations": [],
            }
            with (
                patch.object(pipeline, "_validate_request", return_value=(source_dir, work)),
                patch.object(pipeline, "_index_sources", return_value=(source,)),
                patch.object(pipeline, "_review_cut_list", return_value=selection),
                patch.object(pipeline, "OpenShotCLI", return_value=adapter),
                patch.object(pipeline, "verify_project", return_value=[]),
                patch.object(pipeline, "verify_movie", return_value=movie),
                patch.object(pipeline, "verify_source_integrity", return_value=[]),
            ):
                report = pipeline.compose(request)
            self.assertEqual(str(late.resolve()), adapter.scenes[0]["source_path"])
            self.assertEqual(str((work / "selection-trace.json").resolve()), report["selection_trace_path"])
            self.assertEqual(
                "a0099",
                json.loads((work / "selection-trace.json").read_text())["scenes"][0]["evidence_ids"][0],
            )

    def test_script_forwards_review_inputs_without_replacing_private_description(self) -> None:
        command = runpy.run_path(str(SCRIPT))
        with tempfile.TemporaryDirectory(prefix="video-composer-script-") as temporary:
            root = Path(temporary)
            receipt, review_home = root / "receipt.json", root / "review-home"
            review_home.mkdir()
            stderr = io.StringIO()
            args = [
                str(SCRIPT),
                str(root / "source"),
                "60",
                "trip",
                "--description",
                "private",
                "--analysis-brief",
                "family",
                "--review-mode",
                "codex",
                "--review-codex-home",
                str(review_home),
                "--review-approval",
                str(receipt),
            ]
            with (
                patch.object(Path, "home", return_value=root),
                patch.object(sys, "argv", args),
                patch.object(cli, "main", return_value=0) as compose,
                contextlib.redirect_stderr(stderr),
            ):
                self.assertEqual(0, command["main"]())
            forwarded = compose.call_args.args[0]
            self.assertEqual("private", forwarded[forwarded.index("--description") + 1])
            self.assertEqual("family", forwarded[forwarded.index("--analysis-brief") + 1])
            self.assertEqual("codex", forwarded[forwarded.index("--review-mode") + 1])

    def test_cli_explains_distinct_selection_outcomes_without_native_work(self) -> None:
        source = Path("/synthetic/source")
        work = Path("/synthetic/work")
        for status, expected in (
            ("no_matches", "No allowed scenes"),
            ("insufficient_allowed_material", "allowed frames"),
            ("review_failed", "Review failed"),
        ):
            result = SelectionResult(status, expected, None, SelectionTrace(()))
            preflight = PreflightResult(
                source, work, 60, None, ToolPaths("openshot", "ffmpeg", "ffprobe"), ()
            )
            with (
                self.subTest(status=status),
                patch.object(cli, "run_preflight", return_value=preflight),
                patch.object(cli, "compose", side_effect=pipeline.SelectionUnavailable(result)),
                contextlib.redirect_stderr(io.StringIO()) as stderr,
            ):
                self.assertNotEqual(
                    0,
                    cli.main(
                        ["compose", "--source", str(source), "--work", str(work), "--duration-seconds", "60"]
                    ),
                )
                self.assertIn(expected, stderr.getvalue())

    def test_real_cli_rejects_road_and_maps_late_nonzero_source_range(self):
        from video_composer import review

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source, work, home = root / "source", root / "work", root / "dedicated"
            source.mkdir()
            home.mkdir()
            early, late = source / "a.mp4", source / "z.mp4"
            early.write_bytes(b"early")
            (source / "copy.mov").write_bytes(early.read_bytes())
            late.write_bytes(b"late")
            receipt = root / "test.json"
            review.write_review_approval(
                receipt,
                review.ReviewApproval(
                    1,
                    "approved",
                    "test",
                    "test",
                    "2000-01-03T00:00:00Z",
                    home,
                    "test",
                    review.isolation_profile_digest(),
                    True,
                ),
            )

            def probe(tool, path):
                return Source(path, path.stat().st_size, path.stat().st_mtime_ns, 2400, False)

            captures = []

            def reply(batch, *args, **kwargs):
                self.assertEqual(12, len(batch.assets))
                captures.extend(batch.assets)
                asset = batch.assets[0]
                self.assertEqual({asset.source.path}, {row.source.path for row in batch.assets})
                if asset.source_frame:
                    return ()
                tag = "road" if asset.source.path == early else "skiing"
                return review.validate_evidence(
                    {
                        "items": [
                            {
                                "asset_id": asset.asset_id,
                                "in_ms": 10000,
                                "out_ms": 70000,
                                "tags": [tag],
                                "action": "jump",
                                "event_id": tag,
                                "complete": True,
                                "stability": 0.9,
                                "reaction": False,
                                "visible_continuation_of": None,
                            }
                        ]
                    },
                    batch.assets,
                )

            args = [
                "compose",
                "--source",
                str(source),
                "--work",
                str(work),
                "--duration-seconds",
                "60",
                "--analysis-brief",
                "убрать дорогу",
                "--review-mode",
                "codex",
                "--review-approval",
                str(receipt),
                "--review-codex-home",
                str(home),
            ]
            check = PreflightResult(source, work, 60, None, ToolPaths(*["/bin/echo"] * 3), ())
            with (
                patch.object(cli, "run_preflight", return_value=check),
                patch.object(Path, "home", return_value=root),
                patch.object(pipeline, "_probe_video", side_effect=probe),
                patch.object(pipeline, "_write_preview"),
                patch.object(pipeline, "run_review", side_effect=reply) as runner,
                patch.object(pipeline, "OpenShotCLI") as adapter,
                contextlib.redirect_stderr(io.StringIO()) as err,
            ):
                adapter.return_value.create_project.side_effect = RuntimeError("end of synthetic handoff")
                self.assertEqual(cli.main(args), cli.EXIT_OPENSHOT, err.getvalue())
            self.assertEqual(14, runner.call_count)
            self.assertEqual({early, late}, {row.source.path for row in captures})
            self.assertEqual(168, len({row.asset_id for row in captures}))
            adapter.return_value.create_project.assert_called_once()
            scene = adapter.return_value.create_project.call_args.args[0][0]
            self.assertEqual(
                (scene["source_path"], scene["source_start_frame"], scene["source_end_frame"]),
                (str(late), 300, 2100),
            )
            trace = json.loads((work / "selection-trace.json").read_text())["scenes"][0]
            self.assertEqual(
                (trace["source_path"], trace["source_in_frame"], trace["source_out_frame"]),
                (str(late), 300, 2100),
            )
            self.assertIn("skiing", trace["reason"])


if __name__ == "__main__":
    unittest.main()
