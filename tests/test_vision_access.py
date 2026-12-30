"""No personal request is sent in these tests, including to a LAN machine."""
import contextlib
import io
import json
from unittest.mock import patch

from video_composer import trip, vision_provider as vp
from video_composer.archive import read

if __package__:
    from .test_vision import VisionCase
else:
    from test_vision import VisionCase


class VisionAccess(VisionCase):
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
