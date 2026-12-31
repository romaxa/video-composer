"""Synthetic contracts for the isolated provider boundary; no Codex is called."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from video_composer import review
from video_composer.model import Source


JPEG = b"\xff\xd8\xff\xda\x00\x02\x00\xff\xd9"


class Runner:
    def __init__(self, stage: Path, *, malformed: bool = False, timeout: bool = False) -> None:
        self.stage, self.malformed, self.timeout = stage, malformed, timeout
        self.calls: list[tuple[list[str], dict[str, str]]] = []

    def __call__(self, argv: list[str], **kwargs: object) -> object:
        self.calls.append((argv, kwargs["env"]))  # type: ignore[index]
        if argv[-1] == "--version":
            return mock.Mock(returncode=0, stdout="codex 9.9", stderr="")
        if argv[-2:] == ["exec", "--help"]:
            return mock.Mock(returncode=0, stdout=" ".join(review.REQUIRED_CODEX_OPTIONS), stderr="")
        if self.timeout:
            raise TimeoutError("synthetic timeout")
        Path(argv[-1]).write_text(
            "not json"
            if self.malformed
            else json.dumps({"items": [{"asset_id": "a0001", "in_ms": 0, "out_ms": 1000}]}),
            encoding="utf-8",
        )
        return mock.Mock(returncode=0, stdout="", stderr="")


class ReviewBoundaryTest(unittest.TestCase):
    def _fixture(self, root: Path) -> tuple[review.ReviewRequest, Path, Path, dict[str, Path]]:
        stage, home = root / "stage", root / "codex-home"
        stage.mkdir()
        home.mkdir()
        for name in ("home", "tmp"):
            (stage / name).mkdir()
        image = stage / "a0001.jpg"
        image.write_bytes(JPEG)
        source_path = root / "source" / "private-trip.mov"
        source_path.parent.mkdir()
        source_path.write_bytes(b"synthetic")
        source = Source(source_path.resolve(), 9, source_path.stat().st_mtime_ns, 300, False)
        request = review.ReviewRequest(
            "family and mountains", (review.ReviewAsset("a0001", image, 0, source, 0),), stage
        )
        sentinels: dict[str, Path] = {}
        for name, parent in (
            ("stage", stage),
            ("source", root / "source"),
            ("work", root / "work"),
            ("repository", root / "repo"),
            ("ordinary_home", root / "ordinary-home"),
        ):
            parent.mkdir(exist_ok=True)
            sentinels[name] = parent / f"{name}-sentinel"
            sentinels[name].write_text(name, encoding="utf-8")
        binary = root / "codex"
        binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        binary.chmod(0o755)
        return request, home, binary, sentinels

    def _approval(self, root: Path, home: Path) -> Path:
        path = root / "approval.json"
        approval = review.ReviewApproval(
            1,
            "approved",
            "account",
            "workspace",
            "2000-01-03T00:00:00Z",
            home,
            "codex 9.9",
            review.isolation_profile_digest(),
            True,
        )
        review.write_review_approval(path, approval)
        return path

    def test_approval_variants_and_stable_profile_digest(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "home"
            home.mkdir()
            self.assertEqual(
                review.ReviewApproval(1, "rejected").to_dict(), {"schema_version": 1, "status": "rejected"}
            )
            with self.assertRaises(review.ReviewFailure):
                review.ReviewApproval(1, "rejected", "invented").to_dict()
            approved = review.ReviewApproval(
                1,
                "approved",
                "a",
                "w",
                "2000-01-03T00:00:00Z",
                home,
                "v",
                review.isolation_profile_digest(),
                True,
            )
            self.assertEqual(review.ReviewApproval.from_dict(approved.to_dict()).status, "approved")
            self.assertEqual(review.isolation_profile_digest(), review.isolation_profile_digest())

    def test_direct_process_filters_private_text_without_pipeline(self):
        with tempfile.TemporaryDirectory() as tmp:
            request, home, binary, _ = self._fixture(Path(tmp))
            process = review.build_review_process(
                request.stage_dir,
                home,
                request.assets,
                "skiing TestPerson GPS 99.999,-199.999 /synthetic/private/clip.mov",
                codex_path=binary,
            )
            self.assertEqual(json.loads(process.prompt)["analysis_brief"], "skiing")

    def test_process_is_sanitized_and_prompt_is_only_opaque_json(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            request, home, binary, _ = self._fixture(Path(temporary))
            process = review.build_review_process(
                request.stage_dir, home, request.assets, request.analysis_brief, codex_path=binary
            )
            self.assertEqual(
                set(process.environment), {"PATH", "LANG", "LC_ALL", "HOME", "TMPDIR", "CODEX_HOME"}
            )
            self.assertEqual(process.environment["CODEX_HOME"], str(home.resolve()))
            self.assertEqual(
                json.loads(process.prompt),
                {
                    "analysis_brief": "family and mountains",
                    "assets": [{"asset_id": "a0001", "image": "a0001.jpg", "relative_time_ms": 0}],
                },
            )
            self.assertTrue(review.REQUIRED_CODEX_OPTIONS.issubset(set(process.argv)))
            self.assertFalse(
                any(
                    word in " ".join(process.argv)
                    for word in (
                        "--dangerous",
                        "--trust",
                        "--add-dir",
                        "--resume",
                        "--fork",
                        "--profile",
                        "--remote",
                    )
                )
            )

    def test_run_review_has_one_provider_invocation_after_disclosure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            request, home, binary, sentinels = self._fixture(root)
            runner, events, notices = Runner(request.stage_dir), [], []
            with mock.patch.object(review, "probe_os_isolation") as probe:
                result = review.run_review(
                    request,
                    self._approval(root, home),
                    home,
                    codex_path=binary,
                    runner=runner,
                    disclosure=notices.append,
                    event_callback=events.append,
                    sentinels=sentinels,
                )
            self.assertEqual(result[0].asset_id, "a0001")
            self.assertEqual(events, ["disclosure", "invocation"])
            self.assertEqual(len(notices), 1)
            self.assertIn("filtered brief", notices[0])
            self.assertIn("thumbnails to Codex", notices[0])
            self.assertIn("omit the original recording's metadata", notices[0])
            self.assertIn("People and places in the images may still be recognizable", notices[0])
            self.assertEqual(len(runner.calls), 3, "version, help, one provider only")
            probe.assert_called_once()

    def test_malformed_and_timeout_are_one_invocation_without_retry(self) -> None:
        for malformed, timeout in ((True, False), (False, True)):
            with (
                self.subTest(malformed=malformed, timeout=timeout),
                tempfile.TemporaryDirectory() as temporary,
            ):
                root = Path(temporary)
                request, home, binary, sentinels = self._fixture(root)
                runner = Runner(request.stage_dir, malformed=malformed, timeout=timeout)
                with mock.patch.object(review, "probe_os_isolation"):
                    with self.assertRaises(review.ReviewFailure):
                        review.run_review(
                            request,
                            self._approval(root, home),
                            home,
                            codex_path=binary,
                            runner=runner,
                            sentinels=sentinels,
                        )
                self.assertEqual(len(runner.calls), 3)
                self.assertEqual(
                    json.loads((request.stage_dir / "review-events.json").read_text())[-1]["event"],
                    "invocation",
                )

    def test_preflight_and_disclosure_errors_never_invoke_provider(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            request, home, binary, sentinels = self._fixture(root)
            runner = Runner(request.stage_dir)
            rejected = root / "rejected.json"
            review.write_review_approval(rejected, review.ReviewApproval(1, "rejected"))
            with self.assertRaises(review.ReviewFailure), mock.patch.object(review, "probe_os_isolation"):
                review.run_review(
                    request, rejected, home, codex_path=binary, runner=runner, sentinels=sentinels
                )
            self.assertEqual(runner.calls, [])
            runner = Runner(request.stage_dir)
            with mock.patch.object(review, "probe_os_isolation"), self.assertRaises(review.ReviewFailure):
                review.run_review(
                    request,
                    self._approval(root, home),
                    home,
                    codex_path=binary,
                    runner=runner,
                    sentinels=sentinels,
                    disclosure=lambda _: (_ for _ in ()).throw(RuntimeError("no disclosure")),
                )
            self.assertEqual(len(runner.calls), 2)

    def test_missing_capability_has_zero_disclosure_and_provider_calls(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            request, home, binary, sentinels = self._fixture(root)
            calls: list[list[str]] = []

            def missing_option(argv: list[str], **_: object) -> object:
                calls.append(argv)
                if argv[-1] == "--version":
                    return mock.Mock(returncode=0, stdout="codex 9.9", stderr="")
                if argv[-2:] == ["exec", "--help"]:
                    return mock.Mock(returncode=0, stdout="--image", stderr="")
                self.fail("provider must not run after an incomplete help surface")

            with self.assertRaises(review.ReviewFailure), mock.patch.object(review, "probe_os_isolation"):
                review.run_review(
                    request,
                    self._approval(root, home),
                    home,
                    codex_path=binary,
                    runner=missing_option,
                    sentinels=sentinels,
                )
            self.assertEqual(len(calls), 2)
            self.assertFalse((request.stage_dir / "review-events.json").exists())
