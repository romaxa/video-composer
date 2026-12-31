"""Synthetic tracer for the private review-to-CutList boundary."""

from __future__ import annotations

import json
import io
from unittest import mock

from video_composer import cli, pipeline, review
from pathlib import Path
import tempfile
import unittest

from video_composer.cli import build_parser
from video_composer.model import Source, validate_cut_list
from video_composer.review import ReviewAsset, ReviewFailure, build_review_stage, validate_evidence
from video_composer.select import select_cut_list


class PrivateReviewCliContractTest(unittest.TestCase):
    def test_cli_keeps_private_note_separate_from_analysis_brief(self) -> None:
        parser = build_parser()
        help_text = parser.format_help()
        self.assertIn("--analysis-brief", help_text)
        self.assertIn("--review-mode", help_text)
        self.assertIn("--description stores a local note that is never sent for review", help_text)
        parsed = parser.parse_args(
            [
                "compose",
                "--source",
                "/tmp/source",
                "--work",
                "/tmp/work",
                "--duration-seconds",
                "60",
                "--description",
                "private note",
                "--analysis-brief",
                "visible skiing",
                "--review-mode",
                "codex",
                "--review-codex-home",
                "/tmp/codex-home",
                "--review-approval",
                "/tmp/approval.json",
            ]
        )
        self.assertEqual("private note", parsed.description)
        self.assertEqual("visible skiing", parsed.analysis_brief)


class PrivateReviewTracerTest(unittest.TestCase):
    def _source(self, root: Path) -> Source:
        movie = root / "source.mp4"
        movie.write_bytes(b"synthetic-video")
        stat = movie.stat()
        return Source(movie, stat.st_size, stat.st_mtime_ns, 1_800, True)

    def test_stage_contains_only_opaque_asset_and_relative_time(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tracer-private-") as temporary:
            root = Path(temporary)
            source = self._source(root)
            writes: list[tuple[Path, Path, int]] = []

            def write_preview(local_source: Path, frame: int, destination: Path) -> None:
                writes.append((local_source, destination, frame))
                destination.write_bytes(b"\xff\xd8\xff\xd9")

            request = build_review_stage(
                [(source, 300)],
                root / "stage",
                analysis_brief="family skiing",
                excluded_local_frames=set(),
                preview_writer=write_preview,
            )
            self.assertEqual("family skiing", request.analysis_brief)
            self.assertEqual(1, len(request.assets))
            asset = request.assets[0]
            self.assertEqual("a0001", asset.asset_id)
            self.assertEqual(10_000, asset.relative_time_ms)
            self.assertTrue(asset.image_path.is_relative_to(request.stage_dir))
            self.assertNotIn(str(source.path), json.dumps(request.to_dict()))
            self.assertNotIn(source.path.name, json.dumps(request.to_dict()))
            self.assertEqual([(source.path, asset.image_path, 300)], writes)

    def test_excluded_sample_and_adjacent_duplicate_are_never_decoded(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tracer-private-") as temporary:
            root = Path(temporary)
            source = self._source(root)
            calls: list[int] = []

            def write_preview(_source: Path, frame: int, destination: Path) -> None:
                calls.append(frame)
                destination.write_bytes(b"\xff\xd8\xff\xd9")

            request = build_review_stage(
                [(source, 100), (source, 101)],
                root / "stage",
                analysis_brief="brief",
                excluded_local_frames={(source.path.resolve(), 100), (source.path.resolve(), 101)},
                preview_writer=write_preview,
            )
            self.assertEqual([], calls)
            self.assertEqual((), request.assets)

    def test_valid_evidence_maps_locally_to_validated_cut_list(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tracer-private-") as temporary:
            root = Path(temporary)
            source = self._source(root)
            asset = ReviewAsset("a0001", root / "stage" / "a0001.jpg", 0, source, 0)
            evidence = validate_evidence(
                {"items": [{"asset_id": "a0001", "in_ms": 0, "out_ms": 60_000}]}, (asset,)
            )
            cut_list, trace = select_cut_list((asset,), evidence, target_frames=1_800)
            validate_cut_list(cut_list)
            self.assertEqual(1, len(trace.intervals))
            self.assertEqual(str(source.path.resolve()), cut_list.scenes[0].source_path)

    def test_untrusted_evidence_fails_once_before_selection(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tracer-private-") as temporary:
            root = Path(temporary)
            source = self._source(root)
            asset = ReviewAsset("a0001", root / "stage" / "a0001.jpg", 0, source, 0)
            for response in (
                {"items": [{"asset_id": "outside", "in_ms": 0, "out_ms": 1}]},
                {"items": [{"asset_id": "a0001", "in_ms": 0, "out_ms": float("inf")}]},
                {"items": [{"asset_id": "a0001", "in_ms": 1, "out_ms": 0}]},
            ):
                with self.subTest(response=response), self.assertRaises(ReviewFailure) as raised:
                    validate_evidence(response, (asset,))
                self.assertEqual(1, len(raised.exception.reasons))


class ComposeReviewTest(unittest.TestCase):
    """Cross the real compose boundary using only synthetic sources and a process spy."""

    def test_approval_cli_rejected_receipt_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            receipt = Path(directory) / "receipt.json"
            with mock.patch("sys.stdout", new_callable=io.StringIO) as output:
                for action in ("write", "verify"):
                    flags = ["--status", "rejected"] if action == "write" else []
                    self.assertEqual(
                        cli.main(["review-approval", action, "--approval", str(receipt), *flags]), 0
                    )
                self.assertIn("rejected", output.getvalue())
            self.assertEqual(json.loads(receipt.read_text()), {"schema_version": 1, "status": "rejected"})

    def test_empty_and_filtered_briefs_use_a_neutral_prompt(self):
        for brief in ("", "PrivateLabel42"):
            prompt = pipeline._outbound_brief(brief, ())
            self.assertEqual(prompt, review.DEFAULT_REVIEW_BRIEF)
            self.assertNotIn("family", prompt)
            self.assertNotIn("skiing", prompt)
        self.assertEqual(pipeline._outbound_brief("family skiing", ()), "family skiing")

    def test_only_allowed_editing_terms_leave_the_mac(self):
        brief = "больше семьи, ТестовоеИмя, 0000-00-00, GPS 99.999,-199.999 /synthetic/private/clip.mp4"
        self.assertEqual(pipeline._outbound_brief(brief, ()), "больше семьи")
        with self.assertRaises(review.ReviewFailure):
            pipeline._outbound_brief("private.mov", ("private.mov",))

    def test_compose_reaches_adapter_only_on_valid_evidence(self):
        for answer in ("a0001", "foreign", "timeout", "rejected"):
            with self.subTest(answer=answer), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                source, work, home = root / "source", root / "work", root / "isolated"
                source.mkdir()
                home.mkdir()
                movie = source / "private-family-clip.mov"
                movie.write_bytes(b"synthetic")
                media = Source(movie, 9, movie.stat().st_mtime_ns, 1800, False)
                receipt = root / "approval.json"
                approval = (
                    review.ReviewApproval(1, "rejected")
                    if answer == "rejected"
                    else review.ReviewApproval(
                        1,
                        "approved",
                        "test",
                        "test",
                        "2000-01-03T00:00:00Z",
                        home,
                        "codex 9.9",
                        review.isolation_profile_digest(),
                        True,
                    )
                )
                review.write_review_approval(receipt, approval)
                prompts, warnings = [], []

                def runner(argv, **kwargs):
                    if argv[-1] == "--version":
                        return mock.Mock(returncode=0, stdout="codex 9.9")
                    if argv[-1] == "--help":
                        return mock.Mock(returncode=0, stdout=" ".join(review.REQUIRED_CODEX_OPTIONS))
                    self.assertEqual(argv[0], "/usr/bin/sandbox-exec")
                    prompts.append(json.loads(kwargs["input"]))
                    self.assertEqual(warnings, [review.DISCLOSURE] * len(prompts))
                    if answer == "timeout":
                        raise TimeoutError
                    Path(argv[-1]).write_text(
                        json.dumps(
                            {
                                "items": [{"asset_id": answer, "in_ms": 0, "out_ms": 60000}]
                                if len(prompts) == 1
                                else [],
                            }
                        )
                    )
                    return mock.Mock(returncode=0)

                request = pipeline.ComposeRequest(
                    source,
                    work,
                    60,
                    description="private note",
                    analysis_brief="skiing",
                    review_mode="codex",
                    review_approval=receipt,
                    review_codex_home=home,
                    review_runner=runner,
                    review_disclosure=warnings.append,
                    openshot_path="/bin/echo",
                    ffmpeg_path="/bin/echo",
                    ffprobe_path="/bin/echo",
                )

                def preview(tool, path, frame, destination):
                    destination.write_bytes(b"\xff\xd8\xff\xda\x00\x02\x00\xff\xd9")

                with (
                    mock.patch.object(review.shutil, "which", return_value="/bin/echo"),
                    mock.patch.object(pipeline, "_probe_video", return_value=media),
                    mock.patch.object(pipeline, "_write_preview", side_effect=preview),
                    mock.patch.object(pipeline, "OpenShotCLI") as adapter,
                    mock.patch.object(Path, "home", return_value=root),
                ):
                    if answer == "a0001":
                        adapter.side_effect = RuntimeError("adapter reached")
                        with self.assertRaisesRegex(RuntimeError, "adapter reached"):
                            pipeline.compose(request)
                        adapter.assert_called_once()
                        validate_cut_list(
                            pipeline.CutList.from_dict(json.loads((work / "cut-list.json").read_text()))
                        )
                    else:
                        with self.assertRaises(review.ReviewFailure):
                            pipeline.compose(request)
                        adapter.assert_not_called()
                        self.assertEqual(
                            json.loads((work / "job.json").read_text())["status"], "review_failed"
                        )
                expected = 0 if answer == "rejected" else 5 if answer == "a0001" else 1
                self.assertEqual(len(prompts), expected)
                self.assertEqual(len(warnings), expected)
                result = json.loads((work / "review.json").read_text())
                self.assertEqual(result["events"], ["disclosure", "invocation"] * expected)
                audits = sorted((work / "review-audit").glob("*.json"))
                self.assertEqual(len(audits), expected)
                for path, prompt in zip(audits, prompts):
                    audit = json.loads(path.read_text())
                    self.assertEqual(audit["manifest"], prompt)
                    self.assertEqual(audit["approval"], "approved")
                    self.assertIn("--ignore-user-config", audit["flags"])
                    self.assertNotIn(str(root), path.read_text())
                if prompts:
                    self.assertEqual("skiing", prompts[0]["analysis_brief"])
                    self.assertEqual(12, len(prompts[0]["assets"]))
                    self.assertEqual(
                        {"asset_id": "a0001", "image": "a0001.jpg", "relative_time_ms": 0},
                        prompts[0]["assets"][0],
                    )
                    if answer == "a0001":
                        self.assertEqual("a0060", prompts[-1]["assets"][-1]["asset_id"])


if __name__ == "__main__":
    unittest.main()
