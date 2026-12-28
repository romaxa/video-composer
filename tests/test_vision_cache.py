"""A verified batch can be reused without granting a new network request."""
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


class VisionResume(VisionCase):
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
        self.run_to_cut(["--resume", str(job), "--summary"])
        stats = read(job/"run-report.json")["vision"]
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
        from video_composer.vision_cache import Budget
        Budget(self.root, 1).reserve()
        with self.assertRaisesRegex(vp.VisionError, "budget_exhausted"):
            Budget(self.root, 1).reserve()
