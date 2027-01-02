"""No personal request is sent in these tests, including to a LAN machine."""
import contextlib
import io
import json
from pathlib import Path
import shlex
import tempfile
import unittest
from collections import Counter
from unittest.mock import patch

from video_composer import pipeline, trip, vision, vision_provider as vp
from video_composer.archive import read
from video_composer.model import Source
from video_composer.recovery import RecoveryWindow
from video_composer.vision_cache import Budget

if __package__:
    from .test_vision import VisionCase
else:
    from test_vision import VisionCase


class VisionJobRecovery(unittest.TestCase):
    """Use synthetic index entries and JPEGs without running any model or codec."""
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="vision-"))).resolve()
        self.job = self.root / "job"
        self.src = self.root / "clips"
        self.src.mkdir()
        (self.src / "one.mp4").write_bytes(b"fixture")
        self.profile = self.root / "profile.json"
        self.profile.write_text(json.dumps(dict(scope="lan", origin="http://192.168.2.10:9000",
            backend="llama-swap", model="fixture", revision="a"*64, local_only=True)))
        self.args = ["--source", str(self.src), "--work", str(self.job), "--summary",
                     "--selection", "vision", "--analysis-brief", "overview",
                     "--vision-profile", str(self.profile), "--vision-max-calls", "1"]
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        stack.enter_context(patch.object(vp.VisionClient, "request", side_effect=AssertionError("sent data")))
        request = pipeline.ComposeRequest
        stack.enter_context(patch.object(pipeline, "ComposeRequest", side_effect=lambda *a, **kw:
            request(*a, **kw, ffprobe_path="/usr/bin/true", ffmpeg_path="/usr/bin/true")))
        stack.enter_context(patch.object(pipeline, "_probe_video", side_effect=lambda _, path:
            Source(path, path.stat().st_size, path.stat().st_mtime_ns, 1800, True)))
        stack.enter_context(patch.object(vision, "plan_batches", side_effect=lambda catalog, *a, **kw:
            list(vision.split_batches(catalog[0], list(range(7))))))
        self.jpg = b"\xff\xd8\xff\xda\x00\x02\xff\xd9"

    def resume(self, status):
        report = read(self.job / "run-report.json")
        self.assertEqual(report["status"], status, report)
        command = shlex.split(report["resume"])
        self.assertEqual(command[:3], ["scripts/trip", "--resume", str(self.job)])
        self.assertIn("--summary", command)
        return command[1:]

    def test_interrupted_index_stays_index_only(self):
        with patch.object(trip.TripCache, "index", side_effect=KeyboardInterrupt):
            self.assertEqual(trip.main(self.args + ["--index-only"]), 130)
        command = self.resume("interrupted")
        self.assertIn("--index-only", command)
        self.assertEqual(trip.main(command), 0)
        self.assertNotIn("--index-only", self.resume("indexed"))
        self.assertFalse(list(self.job.glob("attempt-*")))

    def test_interrupted_preparation_and_new_grant(self):
        def decode(_, batch, stage):
            if batch.window and interrupt:
                raise OSError("lost access")
            return [self.jpg] * len(batch.samples)

        def prepare(args):
            with patch.object(vision, "previews", side_effect=decode):
                return trip.main(args)

        interrupt = True
        self.assertEqual(prepare(self.args + ["--prepare-vision"]), 1)
        command = self.resume("failed")
        self.assertIn("--prepare-vision", command)
        manifest = self.job / "vision-manifest.json"
        self.assertFalse(manifest.exists())
        interrupt = False
        self.assertEqual(prepare(command), 0)
        approved = self.resume("prepared")
        self.assertNotIn("--prepare-vision", approved)
        grant = Path(approved[approved.index("--vision-approval") + 1])
        self.assertEqual(read(grant)["decision"], "pending")
        grant.write_text(json.dumps(dict(read(grant), decision="approved")))
        picture = self.job / "vision-stage" / "a0000000.jpg"
        saved = [path.read_bytes() for path in (manifest, grant, picture)]
        profile, recipe = vp.check_profile(self.profile), read(self.job / "trip.json")
        interrupt = True
        self.assertEqual(prepare(command), 1)
        self.assertEqual(saved, [path.read_bytes() for path in (manifest, grant, picture)])
        vp.check_grant(self.job, grant, profile, read(manifest), recipe)
        interrupt = False

        write = vp._private_json
        def fail_publication(path, data):
            if path == manifest:
                raise OSError("disk full")
            write(path, data)

        with patch.object(vp, "_private_json", side_effect=fail_publication):
            self.assertEqual(prepare(self.resume("failed")), 1)
        self.assertEqual(saved, [path.read_bytes() for path in (manifest, grant, picture)])
        vp.check_grant(self.job, grant, profile, read(manifest), recipe)
        self.assertEqual(prepare(self.resume("failed")), 0)
        new = self.resume("prepared")
        pending = Path(new[new.index("--vision-approval") + 1])
        self.assertNotEqual(grant, pending)
        self.assertEqual(read(pending)["decision"], "pending")
        self.assertEqual(saved[1:], [path.read_bytes() for path in (grant, picture)])
        for path in (grant, pending):
            with self.assertRaisesRegex(vp.VisionError, "approval_required"):
                vp.check_grant(self.job, path, profile, read(manifest), recipe)
        pending.write_text(json.dumps(dict(read(pending), decision="approved")))
        vp.check_grant(self.job, pending, profile, read(manifest), recipe)

    def test_old_partial_stage_and_invalid_replacement(self):
        self.assertEqual(trip.main(self.args + ["--index-only"]), 0)
        command = self.resume("indexed")
        self.assertIn("--prepare-vision", command)
        partial = self.job / "vision-stage" / "a0000000.jpg"
        partial.parent.mkdir()
        partial.write_bytes(b"partial")
        manifest = self.job / "vision-manifest.json"
        with patch.object(vision, "previews", side_effect=lambda _, batch, stage:
                          [b"bad"] * len(batch.samples)):
            self.assertEqual(trip.main(command), 1)
        self.assertFalse(manifest.exists())
        with patch.object(vision, "previews", side_effect=lambda _, batch, stage:
                          [self.jpg] * len(batch.samples)):
            self.assertEqual(trip.main(self.resume("failed")), 0)
        command = self.resume("prepared")
        receipt = Path(command[command.index("--vision-approval") + 1])
        self.assertEqual(receipt.parent.name, read(manifest)["stage"])
        self.assertEqual(read(receipt)["decision"], "pending")
        self.assertEqual(partial.read_bytes(), b"partial")
        self.assertEqual(read(self.job / "vision-budget.json")["used"], 0)

    def test_lost_or_foreign_budget_after_restart(self):
        self.profile.write_text(json.dumps(dict(read(self.profile), scope="local",
            origin="http://127.0.0.1:9000")))
        self.assertEqual(trip.main(self.args + ["--index-only"]), 0)
        command = self.resume("indexed")
        counter = self.job / "vision-budget.json"
        self.assertEqual(read(counter).get("used"), 0)
        config = read(self.job / "trip.json")["vision"]
        Budget.for_job(self.job, config).reserve()
        self.assertEqual(read(counter)["used"], 1)
        other = self.root / "other"
        self.args[self.args.index("--work")+1] = str(other)
        self.assertEqual(trip.main(self.args + ["--index-only"]), 0)
        counter.unlink()
        with patch.object(trip, "run_preflight", return_value=type("P", (), {"ok": True})), \
                patch.object(pipeline, "OpenShotCLI", side_effect=AssertionError("started export")):
            for data in (None, (other / "vision-budget.json").read_bytes()):
                if data:
                    counter.write_bytes(data)
                self.assertEqual(trip.main(command), 1)
                self.assertEqual(read(self.job / "run-report.json")["reason"], "invalid_budget")
                self.assertEqual(counter.read_bytes() if counter.exists() else None, data)


class VisionAccess(VisionCase):
    def test_recovery_grant_and_budget(self):
        self.media()
        self.lan()
        job = self.root/"job"
        grant, manifest = job/"vision-grant.json", job/"vision-manifest.json"
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                patch.object(vp.VisionClient, "request", side_effect=AssertionError("prepare sent data")):
            self.assertEqual(trip.main(self.args()+["--prepare-vision"]), 0)
        grant.write_text(json.dumps(dict(read(grant), decision="approved")))
        resume = ["--resume", str(job), "--vision-approval", str(grant), "--summary"]
        picture = job/"vision-stage"/"a0000000.jpg"
        used = 0
        for path, replacement, fail_at in (
                (manifest, b'{"images":{}}', 3), (grant, b'{}', 3),
                (picture, picture.read_bytes()+b"x", 3), (self.profile, b'{}', 3),
                (grant, b'{}', 1)):
            saved = path.read_bytes()
            calls = []

            def transport(client, method, endpoint, body=None):
                self.assertEqual(method, "POST")
                calls.append(body)
                if len(calls) >= fail_at:
                    raise vp.VisionError("temporary_failure" if len(calls) == fail_at else "unexpected_retry")
                reply = json.dumps(dict(black_id=f"p{len(calls)}"))
                return dict(model="fixture", choices=[dict(finish_reason="stop", message=dict(content=reply))])

            def revoke(delay):
                path.write_bytes(replacement)

            try:
                with patch.object(vp, "RecoveryWindow", return_value=RecoveryWindow(sleep=revoke)), \
                        patch.object(vp.VisionClient, "request", transport), \
                        contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                        patch.object(trip, "run_preflight", return_value=type("P", (), {"ok": True})):
                    self.assertEqual(trip.main(resume), 1)
            finally:
                path.write_bytes(saved)
            self.assertEqual(len(calls), fail_at)
            report = read(job/"run-report.json")
            self.assertEqual(report["reason"], "approval_required")
            used += fail_at
            self.assertEqual(read(job/"vision-budget.json")["used"], used)
            stats = report["vision"]
            self.assertEqual(stats["bytes_sent"], sum(map(len, calls)))
            self.assertEqual(stats["probe_bytes"], sum(map(len, calls[:2])))
            self.assertEqual(stats["vision_bytes"], sum(map(len, calls[2:])))
            self.assertEqual(stats["accepted_frames"], 0)
            self.assertEqual(stats["sent_frames"], 6 if fail_at == 3 else 0)

    def test_invalid_or_spent_budget(self):
        path = self.root/"vision-budget.json"
        for used, limit in ((1, 2), (1, True), (True, 1), (-1, 1), (2, 1)):
            path.write_text(json.dumps(dict(used=used, limit=limit)))
            with self.assertRaisesRegex(vp.VisionError, "invalid_budget"):
                Budget(self.root, 1)
        path.write_text("{")
        with self.assertRaisesRegex(vp.VisionError, "invalid_budget"):
            Budget(self.root, 1)
        path.unlink()
        budget = Budget(self.root, 1)
        client = vp.VisionClient(vp.check_profile(self.profile), 1, Counter(), budget)
        client.recovery = RecoveryWindow(sleep=lambda _: self.fail("slept without budget"))
        with patch.object(client, "request", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                client.observe([b"img"], [0])
        self.assertEqual(Budget(self.root, 1).used, 1)
        client = vp.VisionClient(client.profile, 1, Counter(), Budget(self.root, 1))
        with patch.object(client, "request", side_effect=AssertionError("spent budget contacted server")), \
                self.assertRaisesRegex(vp.VisionError, "budget_exhausted"):
            client.probe(None)
        path.write_text(json.dumps(dict(used=0, limit=1)))
        with self.assertRaisesRegex(vp.VisionError, "invalid_budget"):
            budget.reserve()

    def lan(self):
        p = self.server.profile()
        # Mock private address only. Tests intercept requests or route them to loopback.
        p.update(scope="lan", origin="http://192.168.2.10:9000", backend="llama-swap")
        self.profile.write_text(json.dumps(p))

    def test_approval_protects_exact_images(self):
        self.media()
        self.lan()
        job = self.root / "job"
        with patch.object(vp.VisionClient, "request", side_effect=AssertionError("unexpected traffic")), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as log:
            self.assertEqual(trip.main(self.args()+["--prepare-vision"]), 0)
            self.assertNotIn("192.168.", log.getvalue())
            grant = job / "vision-grant.json"
            self.assertEqual(read(grant)["decision"], "pending")
            resume = ["--resume", str(job), "--vision-approval", str(grant), "--summary"]
            for decision in ("pending", "rejected"):
                grant.write_text(json.dumps({**read(grant), "decision": decision}))
                self.assertNotEqual(trip.main(resume), 0)
        grant.write_text(json.dumps({**read(grant), "decision": "approved"}))
        real = vp.VisionClient.request
        def local(client, *args):
            old = client.profile
            try:
                client.profile = vp.VisionProfile(**self.server.profile())
                return real(client, *args)
            finally:
                client.profile = old
        with patch.object(vp.VisionClient, "request", local):
            self.assertEqual(self.run_to_cut(resume)["target_frames"], 1800)
        with patch.object(vp.VisionClient, "request", side_effect=AssertionError("cache made a request")):
            self.run_to_cut(self.args("rerank", "overview")+["--vision-reuse", str(job)])
            stats = read(self.root/"rerank"/"run-report.json")["vision"]
            self.assertEqual(stats["analysis_status"], "cache")
            self.assertGreater(stats["cached_frames"], 0)
            for entry in (job/"cache").glob("vision-*.json"):
                entry.unlink()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                    patch.object(trip, "run_preflight", return_value=type("P", (), {"ok": True})):
                self.assertNotEqual(trip.main(self.args("cold")+["--vision-reuse", str(job)]), 0)
            self.assertEqual(read(self.root/"cold"/"run-report.json")["error"], "approval_required")
        payload = json.dumps(self.server.requests)
        for label in ("private-source", "one.mp4", "jumps", "192.168.", "sha256"):
            self.assertNotIn(label, payload)
        file = sorted((job/"vision-stage").glob("*.jpg"))[0]
        file.write_bytes(file.read_bytes()+b"x")
        self.assertRaises(vp.VisionError, vp.check_grant, job, grant, vp.check_profile(self.profile),
                          read(job/"vision-manifest.json"), read(job/"trip.json"))

    def test_lan_token_requires_https_before_connecting(self):
        self.lan()
        profile = read(self.profile)
        with patch.object(vp.http.client, "HTTPConnection") as http, \
                patch.object(vp.http.client, "HTTPSConnection") as https:
            self.assertEqual(vp.check_profile(self.profile).token_env, "")
            profile["token_env"] = "VC_VISION_TOKEN"
            self.profile.write_text(json.dumps(profile))
            with self.assertRaisesRegex(vp.VisionError, "lan_token_requires_https"):
                vp.check_profile(self.profile)
            client = vp.VisionClient(vp.VisionProfile(**profile), 2, {})
            with self.assertRaisesRegex(vp.VisionError, "lan_token_requires_https"):
                client.request("GET", "/api/tags")
            profile["origin"] = profile["origin"].replace("http://", "https://")
            self.profile.write_text(json.dumps(profile))
            self.assertEqual(vp.check_profile(self.profile).token_env, "VC_VISION_TOKEN")
            http.assert_not_called()
            https.assert_not_called()

    def test_proxy_reasoning_is_explicit_and_part_of_identity(self):
        from collections import Counter
        from video_composer.vision_cache import vision_digest
        raw = dict(self.server.profile(), backend="llama-swap")
        self.profile.write_text(json.dumps(raw))
        original = vp.check_profile(self.profile)
        self.assertEqual(original.to_dict(), dict(raw, format="json_object", token_env="", response_model=""))
        self.profile.write_text(json.dumps(dict(raw, reasoning_effort="none")))
        direct = vp.check_profile(self.profile)
        ollama = vp.VisionProfile(**self.server.profile())
        for profile in (original, direct, ollama):
            client = vp.VisionClient(profile, 2, Counter())
            client._call("black_id", [b"example"], [0], probe=True)
            client.observe([b"example"], [0])
        self.assertEqual(len(self.server.requests), 6)
        for request in self.server.requests[:2]:
            self.assertNotIn("reasoning_effort", request)
        for request in self.server.requests[2:]:
            self.assertEqual(request["reasoning_effort"], "none")
        keys = [vision_digest(profile, self.profile, {"sampling": "adaptive"})
                for profile in (original, direct)]
        self.assertNotEqual(*keys)
        receipts = [vp._grant(self.root, profile, {}, {}, "pending") for profile in (original, direct)]
        self.assertNotEqual(receipts[0]["profile_digest"], receipts[1]["profile_digest"])
        for setting in ("any", None, 0, False):
            self.profile.write_text(json.dumps(dict(raw, reasoning_effort=setting)))
            with self.assertRaisesRegex(vp.VisionError, "invalid_profile"):
                vp.check_profile(self.profile)

    def test_truncated_observation_is_not_accepted(self):
        from collections import Counter
        client = vp.VisionClient(vp.check_profile(self.profile), 1, Counter())
        reply = dict(model="fixture", choices=[dict(finish_reason="length", message={"content": "{"})])
        with patch.object(client, "request", return_value=reply):
            with self.assertRaisesRegex(vp.VisionError, "incomplete_reply"):
                client.observe([b"example"], [0])
        self.assertEqual(client.stats["vision_calls"], 1)
        self.assertEqual(client.stats["accepted_frames"], 0)

    def test_changed_proxy_setting_invalidates_job_and_grant(self):
        self.media()
        self.lan()
        job = self.root/"job"
        with patch.object(vp.VisionClient, "request", side_effect=AssertionError("unexpected traffic")), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(trip.main(self.args()+["--prepare-vision"]), 0)
            grant = job/"vision-grant.json"
            grant.write_text(json.dumps(dict(read(grant), decision="approved")))
            self.profile.write_text(json.dumps(dict(read(self.profile), reasoning_effort="none")))
            with self.assertRaisesRegex(ValueError, "Vision profile changed"):
                trip.execute(job, vision_approval=grant)
            with self.assertRaisesRegex(vp.VisionError, "approval_required"):
                vp.check_grant(job, grant, vp.check_profile(self.profile),
                               read(job/"vision-manifest.json"), read(job/"trip.json"))

    def test_profile_pinned_for_the_whole_invocation(self):
        self.media()
        raw = dict(self.server.profile(), backend="llama-swap", reasoning_effort="none")
        self.profile.write_text(json.dumps(raw))
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(trip.main(self.args()+["--index-only"]), 0)
        original = vp.check_profile
        def load_then_update(path):
            profile = original(path)
            self.profile.write_text(json.dumps(dict(raw, model="changed")))
            return profile
        with patch.object(vp, "check_profile", side_effect=load_then_update) as load:
            self.run_to_cut(["--resume", str(self.root/"job"), "--summary"])
            load.assert_called_once()
        self.assertTrue(self.server.requests)
        self.assertTrue(all(r["model"] == "fixture" for r in self.server.requests))
        with self.assertRaisesRegex(ValueError, "Vision profile changed"):
            trip.execute(self.root/"job")

    def test_origin_and_credentials(self):
        import os
        profile = self.server.profile()
        for url in ("http://localhost:9000", "http://127.0.0.1:99/path", "http://127.0.0.1:5#x",
                    "https://user@127.0.0.1:99", "https://8.8.8.8:99", "http://[::1]:99"):
            self.profile.write_text(json.dumps(dict(profile, origin=url)))
            with self.assertRaises(vp.VisionError):
                vp.check_profile(self.profile)
        self.profile.write_text(json.dumps(dict(profile, token_env="VC_VISION_TOKEN")))
        p = vp.check_profile(self.profile)
        self.server.status = 302
        with patch.dict(os.environ, VC_VISION_TOKEN="never-in-log"):
            client = vp.VisionClient(p, 4, dict(probe_calls=0, vision_calls=0, bytes_sent=0))
            with self.assertRaisesRegex(vp.VisionError, "http_error"):
                client._call("black_id", [b"test"], [0], probe=True)
        self.assertEqual(len(self.server.requests), 1)
        self.assertNotIn("never-in-log", json.dumps(self.server.requests))

    def test_schema_enumerates_this_window_and_removes_action_priming(self):
        profile = vp.VisionProfile(**self.server.profile(), format="json_schema")
        schema = vp.response_format(profile, 3, False)["json_schema"]["schema"]
        row = schema["properties"]["events"]["items"]["properties"]
        self.assertEqual(row["first"]["enum"], ["p1","p2","p3"])
        self.assertNotIn('"action":"jump"', vp.PROMPT)
        self.assertEqual(vp.response_format(profile, 2, True)["json_schema"]["schema"]["required"],
                         ["black_id"])


    def test_lan_cannot_send_without_current_authorization(self):
        self.lan()
        stats = dict(probe_calls=0, vision_calls=0, bytes_sent=0, sent_frames=0, retries=0)
        client = vp.VisionClient(vp.check_profile(self.profile), 2, stats)
        with patch.object(client, "request", side_effect=AssertionError("unapproved packet")):
            with self.assertRaisesRegex(vp.VisionError, "approval_required"):
                client.observe([b"private"], [0])
        client.authorize = lambda: [b"private"] if not stats["vision_calls"] else []
        with patch.object(client, "request", side_effect=vp.VisionError("temporary_failure")) as send:
            with self.assertRaisesRegex(vp.VisionError, "approval_required"):
                client.observe([b"private"], [0])
            self.assertEqual(send.call_count, 1)

    def test_unknown_topic_fails_before_analysis(self):
        self.media()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                patch.object(trip, "run_preflight", return_value=type("P", (), {"ok": True})):
            self.assertNotEqual(trip.main(self.args(theme="unrecognized")), 0)
        self.assertFalse(self.server.requests, "invalid topic should not trigger inference")

    def test_action_grant_covers_bursts_and_cannot_reuse_an_adaptive_grant(self):
        from video_composer.model import Source
        from video_composer.sampling import action_bursts, LocalEventCue
        from video_composer.vision import plan_batches
        from video_composer.preflight import DEFAULT_FFMPEG
        from video_composer.verify import hash_file
        self.media()
        self.lan()
        path = self.src / "one.mp4"
        src = Source(path, 1, 1, 181, True, hash_file(path))
        recipe = dict(vision=dict(sampling="action"))
        profile = vp.check_profile(self.profile)
        rules = dict(exclude=[dict(sha256=src.sha256, start_s=1.2, end_s=1.8)])
        batches = plan_batches([src],"action",allowed=True,rules=rules)
        with patch.object(vp.VisionClient, "request", side_effect=AssertionError("prepare sent data")):
            manifest = vp.stage_manifest(self.root,profile,recipe,batches,DEFAULT_FFMPEG)
        grant = self.root/"vision-grant.json"
        grant.write_text(json.dumps(dict(read(grant),decision="approved")))
        self.assertTrue(all(not 36 <= int(k.split(":")[1]) < 54 for k in manifest["images"]))
        for n in (25,55,95,180):
            frames, = action_bursts(src,[],[LocalEventCue(src.resolved_path,n)],[(36,54)])
            keys = [f"{src.sha256}:{f}" for f in frames]
            self.assertEqual(len(vp.check_grant(self.root,grant,profile,manifest,recipe,keys)),len(keys))
        with self.assertRaisesRegex(vp.VisionError,"approval_required"):
            vp.check_grant(self.root,grant,profile,manifest,dict(vision=dict(sampling="adaptive")))
