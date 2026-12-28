"""A real loopback server and generated clips, with the native export boundary intercepted."""
from __future__ import annotations

import base64
import contextlib
import io
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from video_composer import pipeline, trip
from video_composer.archive import read
from video_composer.preflight import DEFAULT_FFMPEG, DEFAULT_FFPROBE
from video_composer.verify import hash_file

if __package__:
    from .fixtures import create_media
else:
    from fixtures import create_media


def event(ids, action="jump"):
    return dict(first=ids[0], peak=ids[len(ids)//2], last=ids[-1], action=action, shot="wide",
                signs=["people", "airborne", "landing"] if action == "jump" else ["people", "scenery"],
                reaction=False, left_open=False, right_open=False, confidence=0.91)


class LoopbackVision:
    def __init__(self):
        self.requests, self.origins = [], []
        self.flip = False
        self.change = lambda data: data
        self.status = 200
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def send_data(self, data, status=200):
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Location", "/redirect")
                self.end_headers()
                self.wfile.write(json.dumps(data).encode())

            def do_GET(self):
                self.send_data({"models": [{"name": "fixture", "digest": "a"*64}]})

            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                owner.requests.append(req)
                blocks = req["messages"][-1]["content"]
                images = [base64.b64decode(b["image_url"]["url"].split(",")[1])
                          for b in blocks if b["type"] == "image_url"]
                ids = ["p%d" % i for i in range(1, len(images)+1)]
                if "black_id" in blocks[0]["text"]:
                    result = {"black_id": ids[images.index(min(images, key=len))]}
                else:
                    if images[0] not in owner.origins:
                        owner.origins.append(images[0])
                    first = owner.origins.index(images[0]) == 0
                    action = "jump" if first != owner.flip else "panorama"
                    result = owner.change(dict(seen=ids, events=[event(ids, action)]))
                self.send_data({"model": req["model"], "choices": [dict(finish_reason="stop",
                               message={"content": json.dumps(result)})]}, owner.status)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.03,), daemon=True)
        self.thread.start()

    def profile(self):
        return dict(scope="local", origin="http://127.0.0.1:%s" % self.server.server_port,
                    model="fixture", backend="ollama", revision="a"*64, local_only=True)

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


class AtExport(Exception):
    pass


class VisionCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="vision-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.src = self.root / "private-source"
        self.server = LoopbackVision()
        self.addCleanup(self.server.close)
        self.profile = self.root / "local.json"
        self.profile.write_text(json.dumps(self.server.profile()))

    def media(self):
        if not all(Path(p).exists() for p in (DEFAULT_FFMPEG, DEFAULT_FFPROBE)):
            self.skipTest("requires FFmpeg and FFprobe")
        for name, color in (("one", "red"), ("two", "cyan")):
            create_media(DEFAULT_FFMPEG, self.src / (name + ".mp4"), with_audio=True,
                         duration_seconds=60, color=color)

    def args(self, name="job", theme="jumps"):
        return ["--source", str(self.src), "--work", str(self.root/name), "--group", "all",
                "--selection", "vision", "--analysis-brief", theme, "--vision-profile",
                str(self.profile), "--vision-max-calls", "200", "--summary"]

    def run_to_cut(self, args):
        output = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(contextlib.redirect_stdout(output))
            stack.enter_context(contextlib.redirect_stderr(output))
            stack.enter_context(patch.object(trip, "run_preflight", return_value=type("P", (), {"ok": True})))
            adapter = stack.enter_context(patch.object(pipeline, "OpenShotCLI", side_effect=AtExport))
            try:
                result = trip.main(args)
            except AtExport:
                result = 0
            self.assertEqual(result, 0, output.getvalue())
            self.assertEqual(adapter.call_count, 1, output.getvalue())
        job = Path(args[args.index("--resume" if "--resume" in args else "--work")+1])
        return read(Path(read(job/"run-report.json")["attempt"])/"cut-list.json")


class VisionFlow(VisionCase):
    def test_changed_evidence_changes_cut(self):
        self.media()
        for number, name in enumerate(("one", "two")):
            self.server.flip = bool(number)
            cut = self.run_to_cut(self.args(name))
            self.assertEqual(cut["target_frames"], 1800)
            self.assertEqual([s["sha256"] for s in cut["sources"]], [hash_file(self.src/(name+".mp4"))])
            self.assertEqual([(s["source_in_frame"], s["source_out_frame"]) for s in cut["scenes"]],
                             [(0, 1800)])
        self.assertGreater(len(self.server.requests), 4)
        self.assertNotIn("private-source", json.dumps(self.server.requests))

    def test_reject_foreign_bounds_before_export(self):
        self.media()
        def foreign(data):
            data["events"][0]["last"] = "p98"
            return data
        self.server.change = foreign
        with patch.object(trip, "run_preflight", return_value=type("P", (), {"ok": True})), \
                patch.object(pipeline, "OpenShotCLI") as adapter, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(trip.main(self.args()), 1)
        adapter.assert_not_called()
        report = read(self.root/"job"/"run-report.json")
        self.assertEqual(report["status"], "vision_failed")
        self.assertEqual(report["vision"]["probe_calls"], 2)
        self.assertEqual(report["vision"]["accepted_frames"], 0)

    def test_index_only_and_old_modes_need_no_network(self):
        self.media()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(trip.main(self.args()+["--index-only"]), 0)
            self.assertEqual(trip.main(["--source", str(self.src), "--work", str(self.root/"old"),
                                       "--index-only"]), 0)
            self.assertEqual(trip.main(self.args("bad")+["--photos", "still"]), 1)
        self.assertEqual(self.server.requests, [])

    def test_schema_and_json_are_strict(self):
        from video_composer.vision_provider import VisionError, parse_json, validate_reply
        ids = ["p1", "p2"]
        for changes in (dict(first="p2", last="p1"), dict(confidence=float("nan")), dict(reaction=1),
                        dict(signs=["bad"]), dict(action="run-command"), dict(command="ignore")):
            with self.assertRaises(VisionError):
                validate_reply(dict(seen=ids, events=[{**event(ids), **changes}]), ids)
        for raw in ('{"seen":[],"seen":[]}', '{"seen":', '{"confidence":NaN}'):
            with self.assertRaises(VisionError):
                parse_json(raw)
