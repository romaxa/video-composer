"""A verified batch can be reused without granting a new network request."""
import contextlib
import io
import json
import socket
import threading
import time
from collections import Counter
from unittest.mock import patch

from video_composer import trip, vision_provider as vp
from video_composer.archive import read
from video_composer.recovery import RecoveryWindow
from video_composer.vision_cache import Budget

if __package__:
    from .test_vision import VisionCase
else:
    from test_vision import VisionCase


class VisionResume(VisionCase):
    def test_cached_inputs(self):
        from video_composer import quality, vision
        self.media()
        job = self.root/"job"
        self.run_to_cut(self.args())
        cache = job/"cache"
        log = self.root/"decoded"
        preview, motion = vision.previews, quality.motion_cues

        def record_preview(*args, **kwargs):
            with log.open("a") as stream:
                print("preview", file=stream)
            return preview(*args, **kwargs)

        def record_motion(*args, **kwargs):
            with log.open("a") as stream:
                print("motion", file=stream)
            return motion(*args, **kwargs)

        with patch.object(vision, "previews", record_preview), patch.object(quality, "motion_cues", record_motion), \
                patch.object(vp.VisionClient, "request", side_effect=AssertionError("cache contacted server")):
            self.run_to_cut(self.args("topic", "overview")+["--vision-reuse", str(job)])
            self.assertFalse(log.exists(), "decoded confirmed frames on a cache hit")
            stats = read(self.root/"topic"/"run-report.json")["vision"]
            self.assertEqual(stats["analysis_status"], "cache")
            self.assertGreater(stats["cached_frames"], 0)
            self.assertEqual(stats["probe_calls"]+stats["vision_calls"]+stats["bytes_sent"], 0)
            counts = read(self.root/"topic"/"run-report.json")["counts"]
            self.assertEqual(counts["screen_completed"], 0)
            self.assertGreater(counts["screen_reused"], 0)

            # A valid row from a different slot cannot authorize this one.
            (job / "pending-cut.json").unlink(missing_ok=True)
            for pattern in ("preview-key-*.json", "motion-*.json"):
                first, second, *_ = sorted(cache.glob(pattern))
                first.write_bytes(second.read_bytes())
            self.run_to_cut(["--resume", str(job), "--summary"])
            self.assertCountEqual(log.read_text().splitlines(), ["preview", "motion"])

        self.run_to_cut(self.args("dense")+["--vision-reuse", str(job), "--vision-sampling", "dense"])
        self.assertEqual(read(self.root/"dense"/"run-report.json")["vision"]["cached_frames"], 0)
        with (self.src/"one.mp4").open("ab") as source:
            source.write(b"modified")
        self.run_to_cut(["--resume", str(job), "--summary"])
        self.assertEqual(read(job/"run-report.json")["vision"]["analysis_status"], "mixed")

    def test_incomplete_motion_is_not_cached(self):
        from video_composer import quality
        from video_composer.model import Source
        source = Source(self.src/"one.mp4", 1, 1, 1800, True, "a"*64)
        with patch.object(quality.subprocess, "check_output", return_value=b""), \
                self.assertRaisesRegex(ValueError, "Incomplete motion preview"):
            list(quality.motion_cues("ffmpeg", source, dark_spans=[]))

    def test_disconnected_preview_retries_only_failed_batch(self):
        from video_composer import recovery, vision
        self.media()
        offline, calls = self.root/"offline", self.root/"decoded"
        original = vision.previews
        now = 0

        def disconnect(ffmpeg, batch, folder):
            with calls.open("a") as log:
                print(batch.source.sha256, batch.samples, file=log)
            if len(calls.read_text().splitlines()) == 2:
                self.src.rename(offline)
                raise OSError("disconnected")
            return original(ffmpeg, batch, folder)

        def reconnect(delay):
            nonlocal now
            now += delay
            if offline.exists():
                offline.rename(self.src)

        with patch.object(vision, "previews", disconnect), \
                patch.object(recovery, "RecoveryWindow", lambda: RecoveryWindow(lambda: now, reconnect)):
            self.run_to_cut(self.args())
        decoded = calls.read_text().splitlines()
        self.assertEqual(decoded[1], decoded[2])
        self.assertEqual(decoded.count(decoded[0]), 1)
        self.assertEqual(now, 1)

    def test_recovery_deadline(self):
        self.media()
        real = vp.VisionClient.request
        for phase, until in ((0, 299), (1, 299), (2, 299), (3, 299), (3, 300), (3, 301)):
            job = self.root/f"job-{phase}-{until}"
            now = completed = 0
            waits, calls = [], []

            def sleep(delay):
                nonlocal now
                waits.append(delay)
                now += delay

            def transport(client, method, path, body=None):
                nonlocal now, completed
                calls.append((now, method))
                self.assertLess(now, 300)
                # Revision checks on POST retries must not restart the clock.
                if completed == phase and (not phase or method == "POST"):
                    if now < 299 or until == 300:
                        raise vp.VisionError("temporary_failure")
                    now = until  # simulate a late successful reply
                if method == "POST" or not completed:
                    completed += 1
                return real(client, method, path, body)

            window = RecoveryWindow(lambda: now, sleep)
            with patch.object(vp, "RecoveryWindow", return_value=window, create=True), \
                    patch.object(vp.VisionClient, "request", transport):
                if until == 299:
                    self.assertEqual(self.run_to_cut(self.args(job.name))["target_frames"], 1800)
                    self.assertEqual(now, 299)
                else:
                    with contextlib.redirect_stdout(io.StringIO()) as log, \
                            contextlib.redirect_stderr(io.StringIO()), \
                            patch.object(trip, "run_preflight", return_value=type("P", (), {"ok": True})):
                        self.assertEqual(trip.main(self.args(job.name)), 1)
                    report = read(job/"run-report.json")
                    self.assertEqual(report["status"], "vision_failed")
                    self.assertEqual(json.loads(log.getvalue())["reason"], "vision_unavailable")
                    self.assertIn("--resume", report["resume"])
                    self.assertEqual(now, until)
                    self.assertFalse(list((job/"cache").glob("vision-*.json")))
                self.assertEqual(waits[:5], [1, 2, 4, 8, 15])
                self.assertEqual(calls[-1][0], 299)
                self.assertEqual(read(job/"vision-budget.json")["used"],
                                 sum(m == "POST" for _, m in calls))

    def test_revision_after_outage(self):
        client = vp.VisionClient(vp.check_profile(self.profile), 20, Counter(), Budget(self.root, 20))
        client.recovery = RecoveryWindow(sleep=lambda delay: None)
        answers = [vp.VisionError("connection_failed"), {"models": [dict(name="fixture", digest="b"*64)]}]
        with patch.object(client, "request", side_effect=answers) as calls, \
                self.assertRaisesRegex(vp.VisionError, "model_revision_mismatch"):
            client.observe([b"image"], [0])
        self.assertEqual(calls.call_args.args[:2], ("GET", "/api/tags"))
        self.assertEqual(client.budget.used, 1)

    def test_dripping_headers(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()

            def drip():
                with listener.accept()[0] as peer, contextlib.suppress(OSError):
                    peer.recv(4096)
                    peer.sendall(b"HTTP/1.1 200 OK\r\nX-Filler: ")
                    for _ in range(100):
                        peer.sendall(b"x")
                        time.sleep(.02)

            server = threading.Thread(target=drip, daemon=True)
            server.start()
            profile = dict(self.server.profile(), origin=f"http://127.0.0.1:{listener.getsockname()[1]}")
            client = vp.VisionClient(vp.VisionProfile(**profile), 20, Counter(), Budget(self.root, 20))
            client.recovery = RecoveryWindow(seconds=.25)
            start = time.monotonic()
            with self.assertRaisesRegex(vp.VisionError, "vision_unavailable"):
                client.probe(None)
            server.join(.5)
            self.assertFalse(server.is_alive())
            self.assertLess(time.monotonic()-start, 1.5)
            self.assertEqual(client.budget.used, 0)

    def test_interruption_and_resume(self):
        self.media()
        job = self.root/"job"
        calls = []
        def interrupt(data):
            calls.append(True)
            if len(calls) == 2:
                return {"invalid": True}
            return data
        self.server.change = interrupt
        with patch.object(trip, "run_preflight", return_value=type("P", (), {"ok": True})), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(trip.main(self.args()), 1)
        self.assertEqual(len(list((job/"cache").glob("vision-*.json"))), 1)
        self.assertEqual(read(job/"vision-budget.json")["used"], 4)
        from video_composer import vision
        preview = vision.previews
        first = read(job/"attempt-001"/"vision-sampling.json")["base"][0]

        def missing_only(ffmpeg, batch, folder):
            self.assertNotEqual((batch.source.sha256, list(batch.samples)), (first["sha256"], first["frames"]))
            return preview(ffmpeg, batch, folder)

        with patch.object(vision, "previews", missing_only):
            self.run_to_cut(["--resume", str(job), "--summary"])
        stats = read(job/"run-report.json")["vision"]
        self.assertEqual(stats["analysis_status"], "mixed")
        self.assertEqual(stats["cached_frames"], 6)
        self.assertGreater(stats["accepted_frames"], 0)
        self.assertGreater(stats["probe_bytes"], 0)
        self.assertGreater(stats["vision_bytes"], 0)
        self.assertEqual(stats["probe_bytes"]+stats["vision_bytes"], stats["bytes_sent"])
        self.assertEqual(read(job/"vision-budget.json")["used"], len(self.server.requests))
        with patch.object(vp.VisionClient, "request", side_effect=AssertionError("cache hit sent data")):
            self.run_to_cut(self.args("again")+["--vision-reuse", str(job)])
        again = read(self.root/"again"/"run-report.json")["vision"]
        self.assertEqual(again["analysis_status"], "cache")
        self.assertEqual(again["probe_calls"]+again["vision_calls"], 0)
        self.assertEqual(again["probe_bytes"]+again["vision_bytes"], 0)

    def test_transient_retry_and_model_invalidation(self):
        self.media()
        real = vp.VisionClient.request
        failed = []
        def flaky(client, method, path, body=None):
            if method == "POST" and not failed:
                failed.append(True)
                raise vp.VisionError("temporary_failure")
            return real(client, method, path, body)
        with patch.object(vp.VisionClient, "request", flaky):
            self.run_to_cut(self.args())
        stats = read(self.root/"job"/"run-report.json")["vision"]
        self.assertEqual(stats["retries"], 1)
        self.assertEqual(stats["probe_calls"], 3)
        self.profile.write_text(json.dumps(dict(self.server.profile(), revision="b"*64)))
        with patch.object(vp.VisionClient, "request", side_effect=AssertionError("wrong revision")), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(trip.main(["--resume", str(self.root/"job"), "--summary"]), 1)

    def test_budget_persists_and_remains_closed(self):
        Budget(self.root, 1).reserve()
        with self.assertRaisesRegex(vp.VisionError, "budget_exhausted"):
            Budget(self.root, 1).reserve()

    def test_legacy_budget_keeps_usage_and_rejects_loss_after_sampling(self):
        config = {"max_calls": 2}
        Budget.for_job(self.root, config).reserve()
        attempt = self.root / "attempt-001"
        attempt.mkdir()
        (attempt / "vision-sampling.json").write_text("{}")
        self.assertEqual(Budget.for_job(self.root, config).used, 1)
        (self.root / "vision-budget.json").unlink()
        with self.assertRaisesRegex(vp.VisionError, "invalid_budget"):
            Budget.for_job(self.root, config)

    def test_exhausted_calibration_does_not_wait(self):
        client = vp.VisionClient(vp.check_profile(self.profile), 1, Counter(), Budget(self.root, 1))
        client.recovery = RecoveryWindow(sleep=lambda _: self.fail("slept without budget"))
        self.server.status = 503
        with patch.object(vp, "calibration", return_value=[b"a", b"ab"]), \
                self.assertRaisesRegex(vp.VisionError, "budget_exhausted"):
            client.probe(None)
        self.assertEqual(len(self.server.requests), 1)
        self.assertEqual(client.budget.used, 1)
        self.assertEqual(client.stats["retries"], 0)

    def test_budget_denies_only_optional_batches(self):
        from video_composer.model import Source
        from video_composer.vision import plan_batches
        self.media()
        source = Source(self.src/"one.mp4", 1, 1, 1800, True, "a"*64)
        limit = 2 + 2*len(plan_batches([source]))
        args = self.args()
        args[args.index("--vision-max-calls")+1] = str(limit)
        self.assertEqual(self.run_to_cut(args)["target_frames"], 1800)
        stats = read(self.root/"job"/"run-report.json")["vision"]
        self.assertGreater(stats["denied_batches"], 0)
        self.assertEqual(stats["vision_calls"]+stats["probe_calls"], limit)
        self.assertEqual(len(self.server.requests), limit)
