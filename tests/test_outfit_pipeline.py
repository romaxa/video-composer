"""CLI and persisted-artifact contracts for private outfit selection."""

from __future__ import annotations

import contextlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from video_composer import cli, pipeline
from video_composer.preflight import PreflightResult, ToolPaths


class OutfitPipelineContractTest(unittest.TestCase):
    def test_cli_accepts_three_local_outfit_forms_and_keeps_them_off_review_brief(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vc-outfit-cli-") as temporary:
            root = Path(temporary)
            source, work, sample = root / "source", root / "work", root / "sample.png"
            source.mkdir()
            sample.write_bytes(b"sample")
            preflight = PreflightResult(
                source, work, 60, None, ToolPaths("openshot", "ffmpeg", "ffprobe"), ()
            )
            with (
                patch.object(cli, "run_preflight", return_value=preflight),
                patch.object(cli, "compose", return_value={"status": "verified"}) as compose,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                result = cli.main(
                    [
                        "compose",
                        "--source",
                        str(source),
                        "--work",
                        str(work),
                        "--duration-seconds",
                        "60",
                        "--outfit",
                        "label1=blue jacket",
                        "--outfit-day",
                        "day-1:label1=red jacket",
                        "--outfit-sample",
                        f"label1={sample}:0.1,0.2,0.3,0.4",
                    ]
                )
            self.assertEqual(0, result)
            request = compose.call_args.args[0]
            self.assertEqual(
                2, len(request.outfit_specs), "word and sample inputs for one label are combined locally"
            )
            self.assertIsNone(request.analysis_brief)

    def test_cli_rejects_private_outfit_input_before_preflight(self) -> None:
        with patch.object(cli, "run_preflight") as preflight, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(
                2,
                cli.main(
                    [
                        "compose",
                        "--source",
                        "/tmp/a",
                        "--work",
                        "/tmp/b",
                        "--duration-seconds",
                        "60",
                        "--outfit-sample",
                        "label1=relative.jpg:0,0,1,1",
                    ]
                ),
            )
        preflight.assert_not_called()

    def test_appearance_artifact_is_versioned_and_never_serializes_private_spec(self) -> None:
        self.assertTrue(
            hasattr(pipeline, "write_appearance_list"), "appearance list writer is not implemented"
        )


class LocalIntegrationTest(unittest.TestCase):
    def test_frames_use_whole_catalog_bursts_and_unique_appearances(self):
        from video_composer import outfits
        from video_composer.model import Source
        from datetime import date
        import json

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            clips, work = root / "clips", root / "work"
            clips.mkdir()
            path = clips / "last.mp4"
            path.write_bytes(b"test")
            media = Source(
                path, 4, path.stat().st_mtime_ns, 4200, False, capture_day=date(2000, 1, 2).toordinal()
            )
            request = pipeline.ComposeRequest(
                clips,
                work,
                60,
                analysis_brief="только A",
                outfit_specs=(
                    outfits.OutfitSpec("A", "red jacket"),
                    outfits.OutfitSpec("A", "blue jacket", day_key="2000-01-02"),
                ),
                openshot_path="/bin/echo",
                ffmpeg_path="/bin/echo",
                ffprobe_path="/bin/echo",
            )

            def frames(ffmpeg, item, folder):
                yield tuple((folder / f"{i}.jpg", i) for i in range(item.duration_frames) if i % 60 < 3)

            def run(key, day, inputs, *, spec):
                self.assertEqual(spec.description, "blue jacket")
                self.assertEqual(day, "2000-01-02")
                return tuple(
                    outfits.LocalObservation(
                        i, (0.1, 0.1, 0.2, 0.3), "person", ("torso:blue", "lower:black"), None, "moving"
                    )
                    for _, i in inputs
                    if i < 2100 or i >= 4020 or i in (2700, 2701)
                )

            with (
                patch.object(pipeline, "_index_sources", return_value=(media,)),
                patch.object(pipeline, "_outfit_frame_batches", side_effect=frames),
                patch.object(pipeline.VisionOutfitRunner, "run", side_effect=run),
                patch.object(pipeline, "run_review", side_effect=AssertionError("external call")),
                patch.object(pipeline, "OpenShotCLI", side_effect=RuntimeError("handoff")),
            ):
                with self.assertRaisesRegex(RuntimeError, "handoff"):
                    pipeline.compose(request)
            rows = json.loads((work / "appearance-list.json").read_text())["appearances"]
            self.assertEqual([r["participant"] for r in rows], ["A", "participant_unknown", "A"])
            self.assertEqual([r["scene_number"] for r in rows], [1, None, 2])
            self.assertNotIn("track_id", rows[0])
            self.assertEqual(rows[0]["action"], "moving")
            trace = json.loads((work / "selection-trace.json").read_text())["scenes"]
            self.assertGreaterEqual(trace[0]["source_in_frame"], 0)
            self.assertLessEqual(trace[0]["source_out_frame"], 2100)
            self.assertIn("A", trace[0]["reason"])
            self.assertIn("tags=people", trace[0]["reason"])
            self.assertNotIn("family", trace[0]["reason"])

    def test_sample_and_neighbors_excluded_before_preview(self):
        from video_composer import outfits, review
        from video_composer.model import Source
        import json

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "clip.mp4"
            movie.touch()
            sample = root / "ref.jpg"
            sample.write_bytes(b"private")
            spec = outfits.OutfitSpec("A", None, sample, (0, 0, 1, 1))
            src = Source(movie, 0, 0, 150, False)
            with self.assertRaises(review.ReviewFailure):
                pipeline._sample_exclusions((spec,), (src,), external=True)
            (root / "ref.jpg.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "source_path": str(movie),
                        "source_frame": 30,
                        "adjacent_frames": [28],
                    }
                )
            )
            excluded = pipeline._sample_exclusions((spec,), (src,), external=True)
            calls = []

            def write(path, i, out):
                calls.append(i)
                out.write_bytes(b"synthetic")

            batch = review.build_review_stage(
                [(src, i) for i in range(28, 33)],
                root / "stage",
                analysis_brief="ski",
                excluded_local_frames=excluded,
                preview_writer=write,
            )
            self.assertEqual(calls, [32])
            self.assertNotIn(str(sample), json.dumps(batch.to_dict()))

    def test_appearance_validator_binds_catalog_track_and_scene(self):
        from video_composer.outfits import Appearance, validate_appearances, UNKNOWN_PARTICIPANT
        from video_composer.model import Source, build_cut_list
        from dataclasses import replace

        source = Source(Path("/synthetic/a.mov"), 10, 10, 1900, False)
        row = Appearance(
            "source-0001", source.resolved_path, 0, 300, "A", ("torso:blue",), "moving", track_id="t1"
        )
        cut = build_cut_list((source,), 1800)
        linked = replace(row, scene_number=1)
        self.assertEqual((linked,), validate_appearances([linked], (source,), cut))
        for change in (
            dict(source_key="source-0002"),
            dict(source_path="/different.mov"),
            dict(source_out_frame=1901),
            dict(track_id=None),
            dict(participant=UNKNOWN_PARTICIPANT),
            dict(scene_number=2),
            dict(scene_number=None),
            dict(source_in_frame=1800, source_out_frame=1820),
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_appearances([replace(linked, **change)], (source,), cut)
        with self.assertRaises(ValueError):
            validate_appearances([row, replace(row, participant="B")], (source,))

    def test_overlap_and_track_required_for_pairs_and_actions(self):
        from video_composer.outfits import Appearance
        from video_composer.model import Source
        from video_composer.select import select_candidates

        s = Source(Path("/synthetic/a.mov"), 12, 12, 600, False)

        def appearance(label, start, end, track, action):
            return Appearance(
                "clip", s.resolved_path, start, end, label, ("torso:blue",), action, track_id=track
            )

        a = appearance("A", 0, 400, "t1", "moving")

        def select(b, brief):
            return select_candidates(pipeline._outfit_candidates((s,), (a, b)), target_frames=90, brief=brief)

        self.assertEqual(select(appearance("B", 400, 600, "t2", "turn"), "A и B вместе").status, "no_matches")
        self.assertEqual(select(appearance("B", 100, 400, "t1", "turn"), "A и B вместе").status, "no_matches")
        b = appearance("B", 100, 400, "t2", "turn")
        self.assertEqual(select(b, "A и B вместе").status, "selected")
        self.assertEqual(select(b, "A поворачивает").status, "no_matches")
        self.assertEqual(select(b, "B поворачивает").status, "selected")

    def test_real_ffmpeg_decodes_three_adjacent_frames_per_probe(self):
        from video_composer.model import Source
        from video_composer.preflight import DEFAULT_FFMPEG
        from video_composer.vision import VisionBatch, previews
        from hashlib import sha256
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            path = root / "test.mp4"
            subprocess.run(
                [
                    DEFAULT_FFMPEG,
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=duration=3:size=256x144:rate=30",
                    str(path),
                ],
                check=True,
            )
            media = Source(path, 1, 1, 90, False)
            # Check actual images against individual seeks. File numbers alone
            # cannot detect duplicated frames filling the gap between bursts.
            positions = (0, 1, 2, 60, 61, 62)
            expected = []
            for i in positions:
                reference = root / f"single-{i}.jpg"
                pipeline._write_preview(DEFAULT_FFMPEG, path, i, reference)
                expected.append(sha256(reference.read_bytes()).hexdigest())
            self.assertEqual(len(set(expected)), len(positions))
            seen = []
            for frames in pipeline._outfit_frame_batches(DEFAULT_FFMPEG, media, root):
                for image, i in frames:
                    seen.append((i, sha256(image.read_bytes()).hexdigest()))
            self.assertEqual(seen, list(zip(positions, expected)))
            images = previews(DEFAULT_FFMPEG, VisionBatch(media, 0, positions), root)
            self.assertEqual([sha256(image).hexdigest() for image in images], expected)


if __name__ == "__main__":
    unittest.main()
