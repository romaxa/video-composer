"""Synthetic contracts for the isolated provider boundary; no Codex is called."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from video_composer import archive, pipeline, recovery, review, trip
from video_composer.model import Source
from video_composer.sampling import Sample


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

    def _approval(self, root: Path, home: Path, version="codex 9.9") -> Path:
        path = root / "approval.json"
        approval = review.ReviewApproval(
            1,
            "approved",
            "account",
            "workspace",
            "2000-01-03T00:00:00Z",
            home,
            version,
            review.isolation_profile_digest(),
            True,
        )
        review.write_review_approval(path, approval)
        return path

    def test_empty_frame_interval_invalidates_only_its_batch(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = self._fixture(root)[0].assets[0].source
            cache = archive.TripCache(root)
            samples = (Sample("a0001", source, 285, 0, "dense"),)
            good, bad = (cache.cache / f"batch-{n}.json" for n in (1, 2))
            valid = (review.ReviewEvidence("a0001", 50, 500),)
            cache.save_batch(good, samples, valid)
            for start, end in ((0, 1), (50, 51), (499, 500)):
                with self.subTest(start=start, end=end):
                    bad.unlink(missing_ok=True)
                    with self.assertRaises(review.ReviewFailure):
                        cache.save_batch(bad, samples, (review.ReviewEvidence("a0001", start, end),))
                    self.assertFalse(bad.exists())
                    # A legacy writer could have sealed this reply with a correct checksum.
                    rows = [dict(index=0, evidence=dict(in_ms=start, out_ms=end))]
                    bad.write_text(json.dumps(dict(items=rows, digest=archive.digest([bad.name, rows]))))
                    self.assertIsNone(cache.load_batch(bad, samples))
            assets, loaded = cache.load_batch(good, samples)
            self.assertEqual(loaded, valid)
            self.assertEqual(loaded[0].frame_range(assets[0]), (287, 300))
            self.assertEqual((cache.counts["review_completed"], cache.counts["review_reused"]), (1, 1))

    def test_stalled_review_path_checks_release_job_locks(self):
        for operation in ("resolve", "is_file", "access"):
            with self.subTest(operation=operation), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary).resolve()
                request, home, binary, _ = self._fixture(root)
                receipt = self._approval(root, home)
                media = replace(request.assets[0].source, duration_frames=1800)
                source, job = media.path.parent, root / "job"
                owner = os.getpid()
                runner = Runner(request.stage_dir)
                original_bind = pipeline._bind_selection
                original_probe = review.probe_os_isolation
                target = os if operation == "access" else Path
                original = getattr(target, operation)
                active = False
                schedules = root / "schedules"
                generate = pipeline.generate_sample_schedule

                def bind(*args, **kwargs):
                    nonlocal active
                    active = True
                    return original_bind(*args, **kwargs)

                def stalled(path, *args, **kwargs):
                    if active and path == (source if operation == "resolve" else media.path):
                        if os.getpid() == owner:
                            self.fail("Archive path check escaped the bounded worker")
                        time.sleep(10)
                    return original(path, *args, **kwargs)

                def schedule(*args, **kwargs):
                    with schedules.open("a") as stream:
                        print(os.getpid(), file=stream)
                    return generate(*args, **kwargs)

                def probe(*args, **kwargs):
                    return original_probe(*args, runner=mock.Mock(side_effect=AssertionError), **kwargs)

                with (redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()),
                      mock.patch.object(Path, "home", return_value=root),
                      mock.patch.object(trip, "run_preflight"),
                      mock.patch.object(subprocess, "check_output", return_value=b"synthetic"),
                      mock.patch.object(archive, "decoder_identity", return_value=["synthetic"]),
                      mock.patch.object(pipeline, "_probe_video", return_value=media),
                      mock.patch.object(pipeline, "_write_preview", lambda *args: args[-1].write_bytes(JPEG)),
                      mock.patch.object(review.shutil, "which", return_value=str(binary)),
                      mock.patch.object(review, "probe_os_isolation", probe),
                      mock.patch.object(pipeline, "_bind_selection", bind),
                      mock.patch.object(pipeline, "generate_sample_schedule", schedule),
                      mock.patch.object(target, operation, stalled)):
                    self.assertEqual(trip.main(["--source", str(source), "--work", str(job), "--index-only",
                                                "--review-mode", "codex", "--review-codex-home", str(home),
                                                "--review-approval", str(receipt)]), 0)
                    window = recovery.RecoveryWindow(seconds=0.25)
                    start = time.monotonic()
                    with (mock.patch.object(recovery, "RecoveryWindow", return_value=window),
                          self.assertRaises(recovery.ArchiveUnavailable)):
                        trip.execute(job, review_home=home, approval=receipt, review_runner=runner)
                    elapsed = time.monotonic() - start
                    self.assertGreaterEqual(elapsed, window.seconds)
                    self.assertLess(elapsed, 3)
                report = archive.read(job / "run-report.json")
                self.assertEqual(report["reason"], "archive_unavailable")
                self.assertIn("--resume", report["resume"])
                self.assertFalse(any("--image" in argv for argv, _ in runner.calls))
                if operation != "resolve":
                    self.assertEqual([argv[-1] for argv, _ in runner.calls], ["--version", "--help"])
                    calls = schedules.read_text().splitlines()
                    self.assertEqual(len(calls), 1)
                    self.assertNotIn(str(owner), calls)
                for folder, name in ((job, "trip.lock"), (Path(report["attempt"]), "compose.lock")):
                    with trip._locked(folder), trip._locked(folder, name):
                        pass

    def test_quota_events(self):
        def failed(message):
            return json.dumps(dict(type="turn.failed", error=dict(message=message))).encode()

        version = "codex-cli 0.180.0"
        limit = "You’ve hit your usage limit."
        named = "You’ve hit your usage limit for GPT-5. Switch to another model now, or try again later."
        event = failed(limit)
        pairs = [
            (event, True),
            (b'{"type":"turn.started"}\n' + failed(named) + b"\n", True),
            (failed(limit + " Try again at 2:31 PM."), True),
            (failed("429"), False), (failed("provider-private " + limit), False),
            (failed("You’ve hit your usage limit for example."), False),
            (failed(limit + "provider-private"), False),
            (json.dumps(dict(type="item.completed", text=limit)).encode(), False),
            (event + b'\n{"type":"turn.completed"}', False),
            (event + b"\n" + event, False), (event + b"\xff", False),
            (b'{"type":"turn.started","x":1e999}\n' + event, False),
            (b" " * 262145 + event, False), (b"{" * 2000 + event, False),
            (event.replace(b'"message"', b'"message":"other","message"'), False),
            (b'{"type":"turn.failed","error":{"message":null}}', False),
            (b'{"type":"turn.completed"}\n' + event, False),
            (b"not-json\n" + event, False), (b"", False),
        ]
        for i, (stdout, expected) in enumerate(pairs + [(event, False)]):
            current = version if i < len(pairs) else "codex-cli 0.181.0"
            with self.subTest(i=i), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                request, home, binary, sentinels = self._fixture(root)
                calls = []

                def runner(argv, **kwargs):
                    if argv[-1] == "--version":
                        return subprocess.CompletedProcess(argv, 0, current)
                    if argv[-1] == "--help":
                        return subprocess.CompletedProcess(argv, 0, " ".join(review.REQUIRED_CODEX_OPTIONS))
                    calls.append(argv)
                    return subprocess.CompletedProcess(argv, 1, stdout, event + b"provider-private")

                with mock.patch.object(review, "probe_os_isolation"), self.assertRaises(review.ReviewFailure) as caught:
                    review.run_review(request, self._approval(root, home, current), home,
                                      codex_path=binary, runner=runner, sentinels=sentinels,
                                      disclosure=lambda _: None)
                self.assertEqual(len(calls), 1)
                self.assertEqual(str(caught.exception) == "codex_usage_limit", expected)
                self.assertIn("--json", calls[0][:-2])
                self.assertEqual(calls[0][-2], "--output-last-message")
                self.assertNotIn("provider-private", (request.stage_dir / "review-failed.json").read_text())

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

    def test_provider_drains_and_bounds_output_without_retaining_stderr(self):
        with tempfile.TemporaryDirectory() as temp:
            result = review._bounded_provider(
                [sys.executable, "-B", "-c",
                 "import sys; assert sys.stdin.read() == 'brief'; "
                 "sys.stderr.write('private' * 100000); sys.stdout.write('a' * 600000)"],
                input="brief", cwd=temp, env={}, timeout=5)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(len(result.stdout), 256 * 1024 + 1)
            self.assertIsNone(result.stderr)
            with self.assertRaises(TimeoutError):
                review._bounded_provider([sys.executable, "-B", "-c", "import time; time.sleep(20)"],
                                         input="brief", cwd=temp, env={}, timeout=0.1)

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
                    return mock.Mock(returncode=0, stdout=" ".join(review.REQUIRED_CODEX_OPTIONS - {"--json"}), stderr="")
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
