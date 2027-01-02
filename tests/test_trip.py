"""Offline tests for archive identities, failure recovery and native mixed media."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from video_composer import pipeline, review, trip
from video_composer.archive import TripCache, read
from video_composer.model import CutList, Source
from video_composer.openshot_cli import OpenShotCLI
from video_composer.preflight import DEFAULT_FFMPEG, DEFAULT_FFPROBE, DEFAULT_OPENSHOT
from video_composer.verify import (
    VerificationError, hash_file, verify_freshness, verify_movie, verify_project, verify_source_integrity,
)

if __package__:
    from .fixtures import create_media
else:
    from fixtures import create_media


def fake_probe(_, path):
    if not path.stat().st_size:
        raise ValueError("damaged video")
    return Source(path, path.stat().st_size, path.stat().st_mtime_ns, 960, True)


class FakeClock:
    def __init__(self, tick=lambda now: None):
        self.now = 0
        self.tick = tick

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        self.tick(self.now)


class TripTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.src, self.work = root / "clips", root / "job"
        self.a, self.b = (self.src / camera / "clip.mp4" for camera in ("a", "b"))
        for i, p in enumerate((self.a, self.b)):
            p.parent.mkdir(parents=True)
            p.write_bytes(bytes([i]) * 100)

    def test_resume_missing_root(self):
        current = self.src.parent / "current-source"
        current.symlink_to(self.src)
        offline = self.src.parent / "offline"
        resume = ["--resume", str(self.work), "--summary", "--index-only",
                  "--review-codex-home", "review", "--review-approval", "receipt.json"]

        def reconnect(now):
            if now == 1:
                second = subprocess.run(
                    [sys.executable, "-B", "scripts/trip", *resume],
                    timeout=5, capture_output=True, text=True,
                )
                self.assertEqual(second.returncode, 1)
                self.assertEqual(read(self.work / "run-report.json")["status"], "indexing")
            if now == 299:
                offline.rename(self.src)

        with (patch.object(pipeline, "_probe_video", side_effect=fake_probe),
              contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(trip.main(["--source", str(current), "--work", str(self.work),
                                        "--index-only"]), 0)
            current.unlink()
            current.symlink_to(self.work)
            self.src.rename(offline)
            clock = FakeClock(reconnect)
            with patch.object(time, "monotonic", clock), patch.object(time, "sleep", clock.sleep):
                self.assertEqual(trip.main(resume), 0)
            self.assertEqual(clock.now, 299)
            self.assertEqual(read(self.work / "index.json")["source"], str(self.src))
            self.assertEqual(read(self.work / "run-report.json")["status"], "indexed")
            index = (self.work / "index.json").read_bytes()
            saved = self.work / "verified-export.json"
            pipeline.write_json_atomic(saved, dict(schema_version=1, attempt="prior",
                                                   input_digest="input", catalog_digest="catalog"))
            before = saved.read_bytes()
            for elapsed in (300, 301):
                self.src.rename(offline)
                clock = FakeClock()
                def late(now):
                    if now == 300:
                        clock.now = elapsed
                        offline.rename(self.src)
                clock.tick = late
                with patch.object(time, "monotonic", clock), patch.object(time, "sleep", clock.sleep):
                    self.assertEqual(trip.main(resume), 1)
                self.assertEqual(clock.now, elapsed)
                report = read(self.work / "run-report.json")
                self.assertEqual(report["reason"], "archive_unavailable")
                command = shlex.split(report["resume"])
                self.assertEqual(command[:3], ["scripts/trip", "--resume", str(self.work)])
                self.assertIn("--summary", command)
                self.assertIn(str(Path.cwd() / "receipt.json"), command)
                self.assertEqual((self.work / "index.json").read_bytes(), index)
                self.assertEqual(saved.read_bytes(), before)
            self.assertEqual(trip.main(resume), 0)
            self.assertEqual(trip.main(["--source", str(self.src), "--work", str(self.src / "job")]), 1)
            self.assertFalse((self.src / "job").exists())
            (self.work / "trip.lock").unlink()
            (self.work / "trip.lock").symlink_to(self.src / "unsafe")
            self.assertEqual(trip.main(resume), 1)
            self.assertFalse((self.src / "unsafe").exists())

    def test_probe_cache_failure_keeps_complete_index(self):
        self.work.mkdir()
        cache = TripCache(self.work)
        publish = pipeline.write_json_atomic

        def fail_one(path, payload):
            if path.name.startswith("probe-") and payload["source"]["path"] == str(self.b):
                raise OSError("disk full")
            publish(path, payload)

        with patch.object(pipeline, "_probe_video", side_effect=fake_probe):
            cache.index(self.src, "probe")
            index = self.work / "index.json"
            prior = index.read_bytes()
            self.b.write_bytes(b"new footage")
            with (patch.object(pipeline, "write_json_atomic", side_effect=fail_one),
                  self.assertRaisesRegex(OSError, "disk full")):
                cache.index(self.src, "probe")
            self.assertFalse(cache.inventory_complete)
            self.assertEqual(index.read_bytes(), prior)
            self.assertEqual(len(cache.index(self.src, "probe")), 2)

    def test_checkpoints_stop_if_locked_folder_moves(self):
        with (patch.object(pipeline, "_probe_video", side_effect=fake_probe),
              contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(trip.main(["--source", str(self.src), "--work", str(self.work),
                                        "--index-only"]), 0)
        moved = self.work.with_name("moved")
        report = self.work / "run-report.json"
        with trip._job(self.work):
            self.work.rename(moved)
            with self.assertRaises((ValueError, OSError)):
                pipeline.write_json_atomic(report, {})
            self.assertFalse(self.work.exists())
            self.work.mkdir()
            report.write_bytes(b"other job")
            with self.assertRaises((ValueError, OSError)):
                pipeline.write_json_atomic(report, {})
            self.assertEqual(report.read_bytes(), b"other job")
        self.assertEqual(read(moved / report.name)["status"], "indexed")
        self.work.rename(self.work.with_name("other"))
        moved.rename(self.work)

        def move_during_sync(_):
            self.work.rename(moved)
            self.work.mkdir()
            report.write_bytes(b"later job")

        with (trip._job(self.work), patch.object(os, "fsync", side_effect=move_during_sync),
              self.assertRaisesRegex(ValueError, "Trip folder changed")):
            pipeline.write_json_atomic(report, {})
        self.assertEqual(report.read_bytes(), b"later job")
        self.assertEqual(read(moved / report.name)["status"], "indexed")
        self.assertFalse(list(moved.glob(".vc-*")))

    def test_replaced_clip_does_not_poison_screen_cache(self):
        from video_composer import quality, recovery
        self.work.mkdir()
        cache = TripCache(self.work)
        with patch.object(pipeline, "_probe_video", side_effect=fake_probe):
            clip = cache.index(self.src, "probe")[0]
        original = clip.path.read_bytes()
        before = clip.path.stat()

        def swap(*_):
            clip.path.write_bytes(b"x" * len(original))
            os.utime(clip.path, ns=(before.st_atime_ns, before.st_mtime_ns))
            return dict(samples=6, flags=[], penalty=0.0)

        def measure():
            return quality._window("decoder", clip, 0, 30, cache.cache, cache.guard, cache, "v1")

        with patch.object(quality, "_inspect", side_effect=swap):
            with self.assertRaisesRegex(recovery.ArchiveUnavailable, "archive_changed"):
                measure()
        marker = self.work / "unexpected"
        with (patch.object(quality, "_inspect", side_effect=lambda *_: marker.touch()),
              self.assertRaisesRegex(recovery.ArchiveUnavailable, "archive_changed")):
            measure()
        self.assertFalse(marker.exists())
        self.assertFalse(list(cache.cache.glob("screen-*.json")))
        clip.path.write_bytes(original)
        with patch.object(pipeline, "_probe_video", side_effect=fake_probe):
            clip = cache.index(self.src, "probe")[0]
        result = dict(samples=6, flags=["dark"], penalty=1.0)
        with patch.object(quality, "_inspect", return_value=result):
            self.assertEqual(measure(), result)
        self.assertEqual(cache.counts["screen_completed"], 1)

    def test_inventory_after_disconnect(self):
        start = ["--source", str(self.src), "--work", str(self.work), "--index-only"]
        resume = ["--resume", str(self.work)]
        offline = self.src.parent / "offline"
        copy = self.src / "b" / "copy.mp4"
        copy.write_bytes(self.a.read_bytes())
        (self.src / "bad.mov").touch()
        probe = TripCache._probe

        def disconnect(cache, path, tool):
            media = probe(cache, path, tool)
            if path == self.b and not clock.now:
                self.src.rename(offline)
            return media

        with (patch.object(pipeline, "_probe_video", side_effect=fake_probe),
              contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()),
              patch.object(pipeline, "compose") as render, patch.object(trip, "run_preflight")):
            self.assertEqual(trip.main(start), 0)
            index = self.work / "index.json"
            baseline = index.read_bytes()
            clock = FakeClock()
            with (patch.object(time, "monotonic", clock), patch.object(time, "sleep", clock.sleep),
                  patch.object(TripCache, "_probe", disconnect)):
                self.assertEqual(trip.main(resume), 1)
            self.assertEqual(index.read_bytes(), baseline, "a partial walk must never replace the index")
            render.assert_not_called()
            self.assertFalse(read(self.work / "run-report.json")["inventory_complete"])
            self.assertEqual(clock.now, 300)
            self.src.mkdir()
            clock = FakeClock()
            with patch.object(time, "monotonic", clock), patch.object(time, "sleep", clock.sleep):
                self.assertEqual(trip.main(resume), 1)
            self.assertEqual(index.read_bytes(), baseline)
            shutil.copytree(offline, self.src, dirs_exist_ok=True)
            self.b.write_bytes(b"other disk")
            clock = FakeClock()
            with patch.object(time, "monotonic", clock), patch.object(time, "sleep", clock.sleep):
                self.assertEqual(trip.main(resume), 1)
            self.assertEqual(index.read_bytes(), baseline)
            self.assertEqual(read(self.work / "run-report.json")["reason"], "archive_changed")
            shutil.rmtree(self.src)
            offline.rename(self.src)
            clock = FakeClock(lambda now: offline.rename(self.src) if now == 2 else None)
            with (patch.object(time, "monotonic", clock), patch.object(time, "sleep", clock.sleep),
                  patch.object(TripCache, "_probe", disconnect)):
                self.assertEqual(trip.main(resume + ["--index-only"]), 0)
            rows = read(index)["files"]
            self.assertEqual([r["path"] for r in rows if r["status"] == "indexed"],
                             list(map(str, (self.a, self.b))))
            self.assertEqual([r["reason"] for r in rows if r["status"] == "skipped"],
                             ["damaged video", "duplicate_of " + str(self.a)])
            self.assertTrue(read(self.work / "run-report.json")["inventory_complete"])
            render.assert_not_called()

            program = """
import sys, time
from pathlib import Path
from unittest.mock import patch
from video_composer import trip, recovery, archive
window = recovery.RecoveryWindow(seconds=0.25)
original = Path.stat
def hang(path, *args, **kwargs):
    if sys.argv[2] == 'stat' and path.name == 'clip.mp4':
        time.sleep(30)
    return original(path, *args, **kwargs)
with (patch.object(recovery, 'RecoveryWindow', return_value=window), patch.object(Path, 'stat', hang),
      patch.object(archive, 'source_hash', lambda _: time.sleep(30)),
      patch.object(archive.pipeline, '_probe_video', lambda *_: None)):
    raise SystemExit(trip.main(['--resume', sys.argv[1], '--index-only']))
"""
            for operation in ("stat", "hash"):
                before = time.monotonic()
                stalled = subprocess.run([sys.executable, "-B", "-c", program, str(self.work), operation],
                                         timeout=5, capture_output=True, text=True)
                self.assertLess(time.monotonic() - before, 3)
                self.assertEqual(stalled.returncode, 1, stalled.stderr)
                self.assertEqual(read(self.work / "run-report.json")["reason"], "archive_unavailable")
                self.assertEqual(trip.main(resume + ["--index-only"]), 0)

    def test_resume_changes_only_modified_file_and_rejects_duplicates(self):
        calls = self.src.parent / "probes"
        def counted(tool, path):
            with calls.open("a") as log:
                print(path, file=log)
            return fake_probe(tool, path)
        (self.src / "a" / "copy.mp4").write_bytes(self.a.read_bytes())
        (self.src / "loop").symlink_to(self.src)
        (self.src / "bad.mov").touch()
        with (
            patch.object(pipeline, "_probe_video", side_effect=counted),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            self.assertEqual(
                trip.main(["--source", str(self.src), "--work", str(self.work), "--index-only"]), 0
            )
            self.assertEqual(4, len(calls.read_text().splitlines()))
            self.assertIn("To resume, run scripts/trip --resume", err.getvalue())
            first = read(self.work / "index.json")
            self.assertEqual(
                [r["path"] for r in first["files"] if r["status"] == "indexed"],
                list(map(str, (self.a, self.b))),
            )
            self.assertEqual(sum(r["status"] == "skipped" for r in first["files"]), 3)
            self.assertEqual(trip.main(["--resume", str(self.work), "--index-only"]), 0)
            self.assertEqual(read(self.work / "run-report.json")["counts"]["probes_reused"], 3)
            before = self.b.stat()
            self.b.write_bytes(b"x" * 100)
            os.utime(self.b, ns=(before.st_atime_ns, before.st_mtime_ns))
            self.assertEqual(trip.main(["--resume", str(self.work), "--index-only"]), 0)
            self.assertEqual(read(self.work / "run-report.json")["counts"]["probes_reused"], 2)
            self.assertNotEqual(first["catalog_digest"], read(self.work / "index.json")["catalog_digest"])

    def test_screen_disconnect(self):
        from video_composer import quality, recovery

        keep = self.src.parent / "keep.json"
        pipeline.write_json_atomic(keep, dict(moments=[dict(sha256=hash_file(self.a), start_s=0, end_s=2)]))
        offline = self.src.parent / "offline"
        calls = self.src.parent / "calls"
        real_window = recovery.RecoveryWindow

        def run(name, restore=None):
            work = self.src.parent / name
            calls.write_text("")

            def inspect(_, media, start, length, cache):
                with calls.open("a") as output:
                    print(media.path, start, length, file=output)
                if restore == "repeat" or (len(calls.read_text().splitlines()) == 1 and restore):
                    if restore != "defect":
                        self.src.rename(offline)
                    raise subprocess.CalledProcessError(1, "decode")
                return dict(samples=round(length / 5), flags=[], penalty=0.0)

            def reconnect(now):
                if now == restore or (restore == "changed" and now == 1) or (restore == "repeat" and now == 299):
                    offline.rename(self.src)
                    if restore == "changed":
                        (self.src / "new.mp4").write_bytes(b"new")

            clock = FakeClock(reconnect)
            with (patch.object(recovery, "RecoveryWindow", lambda: real_window(clock, clock.sleep)),
                  patch.object(quality, "_inspect", side_effect=inspect),
                  patch.object(pipeline, "_probe_video", side_effect=fake_probe),
                  patch.object(trip, "run_preflight"), patch.object(pipeline, "run_review") as review_call,
                  patch.object(pipeline.OpenShotCLI, "create_project", side_effect=ValueError("stop")) as create,
                  contextlib.redirect_stderr(io.StringIO())):
                self.assertEqual(trip.main(["--source", str(self.src), "--work", str(work),
                                            "--selection", "quality", "--keep", str(keep)]), 1)
            review_call.assert_not_called()
            report = read(work / "run-report.json")
            if restore in (300, "changed", "repeat"):
                create.assert_not_called()
                self.assertIn("--resume", report["resume"])
                self.assertEqual(report["reason"], "archive_changed" if restore == "changed" else "archive_unavailable")
                if restore == "repeat":
                    self.assertEqual(clock.now, 300)
                    self.assertEqual(len(calls.read_text().splitlines()), 2)
                    offline.rename(self.src)
                self.assertEqual(len(read(work / "index.json")["files"]), 2)
            else:
                create.assert_called_once()
            if type(restore) is int:
                self.assertEqual(clock.now, restore)
            attempt = Path(report["attempt"])
            cut = read(attempt / "cut-list.json")
            return cut.get("sources"), cut.get("scenes"), read(attempt / "screening.json")

        control = run("control")
        self.assertEqual(run("recovered", 299), control)
        lines = calls.read_text().splitlines()
        self.assertEqual(lines[0], lines[1])
        audit = run("defect", "defect")[2]
        self.assertEqual(sum("unreadable" in c["flags"] for row in audit["windows"]
                             for c in row.get("candidates", [])), 1)
        run("late", 300)
        run("repeat", "repeat")
        run("changed", "changed")

    def test_reader_closes_high_descriptors(self):
        program = """
import fcntl, os, resource, socket
from video_composer.recovery import read_source
r = resource.RLIMIT_NOFILE
_, hard = resource.getrlimit(r)
high = min(2048, hard) if hard != resource.RLIM_INFINITY else 2048
resource.setrlimit(r, (high, hard))
with socket.socket() as sock, open(os.devnull) as lock:
    high_fd = fcntl.fcntl(sock, fcntl.F_DUPFD, high - 2)
    resource.setrlimit(r, (64, hard))
    def leaked():
        for fd in (lock.fileno(), sock.fileno(), high_fd):
            try:
                os.fstat(fd)
            except OSError:
                continue
            return True
        return False
    print(read_source(leaked))
    os.fstat(high_fd)
"""
        result = subprocess.check_output([sys.executable, "-B", "-c", program], timeout=5)
        self.assertEqual(result.strip(), b"False")

    def test_local_unattended_edit_covers_start_middle_end(self):
        self.work.mkdir()
        cache = TripCache(self.work)
        cache.catalog = (Source(self.a, 100, 1, 18000, True), Source(self.b, 100, 1, 18000, True))
        cut = cache.local_cut(1800)
        self.assertEqual(cut.scenes[-1].timeline_out_frame, 1800)
        self.assertEqual(len(cut.scenes), 6)
        self.assertEqual(cut.scenes[0].source_path, str(self.a))
        self.assertEqual(cut.scenes[-1].source_path, str(self.b))
        self.assertGreater(cut.scenes[-1].source_in_frame, 12000)

    def test_sampling_across_sources_keeps_windows_and_audio_on_both_sides(self):
        from video_composer.moments import Moment

        self.work.mkdir()
        cache = TripCache(self.work)
        cache.catalog = (
            Source(self.a, 100, 1, 900, True, "a" * 64),
            Source(self.b, 100, 1, 1800, False, "b" * 64),
        )
        cache.moments = (
            Moment("a" * 64, 0, 260), Moment("a" * 64, 790, 900),
            Moment("b" * 64, 0, 430), Moment("b" * 64, 800, 1800),
        )
        cut = cache.local_cut(1800)
        self.assertEqual(
            [(s.source_path, s.source_in_frame, s.source_out_frame, s.timeline_in_frame, s.has_audio)
             for s in cut.scenes],
            [(str(self.a), 0, 260, 0, True), (str(self.a), 790, 900, 260, True),
             (str(self.b), 0, 430, 370, False), (str(self.b), 800, 1800, 800, False)],
        )

    def verified_job(self):
        """Create a synthetic completed trip using real indexing and file hashes."""
        def compose(request, *, archive):
            folder = request.work_dir
            folder.mkdir()
            request.progress("exporting")
            self.assertNotIn("files", read(self.work / "run-report.json"))
            osp, mp4 = folder / "first-film.osp", folder / "first-film.mp4"
            osp.write_bytes(b"project")
            mp4.write_bytes(b"movie")
            report = dict(
                status="verified", actual_frames=request.duration_seconds * trip.FPS,
                run_id=folder.name, input_digest=archive.input_digest, catalog_digest=archive.catalog_digest,
                osp_path=str(osp), mp4_path=str(mp4),
                osp_sha256=hash_file(osp), mp4_sha256=hash_file(mp4), verified_at_ns=time.time_ns(),
            )
            pipeline.write_json_atomic(folder / "report.json", report)
            request.progress("verified")
            return report

        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(pipeline, "_probe_video", side_effect=fake_probe))
        stack.enter_context(patch.object(trip, "run_preflight"))
        render = stack.enter_context(patch.object(pipeline, "compose", side_effect=compose))
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.assertEqual(trip.main(["--source", str(self.src), "--work", str(self.work)]), 0)
        return render

    def test_archive_publication(self):
        from video_composer import recovery

        offline = self.src.parent / "offline"
        real_window = recovery.RecoveryWindow
        original_latest = trip.latest_version
        original_write = pipeline.write_json_atomic

        def run(case):
            clock = FakeClock()
            if case in ("short", "cancelled", "verify"):
                clock.tick = lambda now: offline.rename(self.src) if now == 299 else None
            work = self.work if case in ("short", "reuse", "publish") else self.src.parent / case
            movie = work / "attempt-001" / "first-film.mp4"
            commands = []

            def editor(*args, **kwargs):
                if args[:2] == ("session", "start"):
                    return dict(session_id="session")
                if args[:2] == ("project", "get"):
                    return dict(layers=[dict(number=1)])
                if args[:2] == ("project", "save"):
                    Path(args[2]).write_bytes(b"project")
                if args[0] == "export":
                    commands.append(args)
                    if args[1] == "start":
                        movie = Path(args[2])
                        movie.write_bytes(b"movie")
                        return dict(job_id="ours")
                    self.assertEqual(args[2], "ours")
                    if case == "unknown":
                        return dict(job_id="other", state="completed")
                    if len(commands) == 2 and case in ("short", "cancelled", "timeout"):
                        self.src.rename(offline)
                        return dict(job_id="ours", state="running")
                    if case == "timeout":
                        self.assertLessEqual(kwargs["timeout"], 300 - clock.now)
                        return dict(job_id="ours", state="running")
                    return dict(job_id="ours", state="cancelled" if case == "cancelled" and
                                len(commands) == 3 else "completed")
                if args[:2] == ("file", "list"):
                    return []
                return {}

            def check_movie(*args):
                marker = work / "checked"
                if case == "verify" and not marker.exists():
                    marker.touch()
                    self.src.rename(offline)
                    raise VerificationError("source read failed")
                return dict(actual_frames=1800)

            def publish(path, payload):
                original_write(path, payload)
                if case == "before" and path.name == "run-report.json" and payload["status"] == "creating_project":
                    self.src.rename(offline)
                if case == "publish" and path.name == "run-report.json" and payload["stage"] == "publishing":
                    if self.src.is_dir():
                        self.src.rename(offline)

            def latest(*args):
                answer = original_latest(*args)
                if case == "reuse":
                    self.src.rename(offline)
                return answer

            args = (["--resume", str(work)] if work.is_dir() else
                    ["--source", str(self.src), "--work", str(work), "--selection", "time"])
            with (patch.object(recovery, "RecoveryWindow", lambda: real_window(clock, clock.sleep)),
                  patch.object(pipeline, "_probe_video", side_effect=fake_probe),
                  patch.object(trip, "run_preflight"), patch.object(trip, "latest_version", side_effect=latest),
                  patch.object(pipeline.OpenShotCLI, "call", side_effect=editor),
                  patch.object(pipeline, "verify_project", return_value=[]),
                  patch.object(pipeline, "verify_movie", side_effect=check_movie),
                  patch.object(pipeline, "write_json_atomic", side_effect=publish),
                  patch.object(pipeline, "run_review") as review_call,
                  contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO())):
                result = trip.main(args)
            review_call.assert_not_called()
            report = read(work / "run-report.json")
            starts = [c for c in commands if c[1] == "start"]
            self.assertEqual(len(starts), 2 if case == "cancelled" else int(case not in ("before", "reuse")), report)
            if case in ("short", "verify", "cancelled"):
                self.assertEqual(clock.now, 299)
                self.assertEqual(result, 0, report)
                self.assertEqual(report["status"], "verified")
                self.assertEqual(movie.read_bytes(), b"movie")
                self.assertLessEqual(int(commands[1][-1]), 10)
                if case == "cancelled":
                    self.assertTrue(report["reused_cut"])
                    self.assertEqual(Path(report["attempt"]).name, "attempt-002")
                    self.assertEqual(report["previous_interruption"], dict(
                        stage="exporting", attempt=str(work / "attempt-001"), unverified_export=True))
                    self.assertEqual(starts[1][-4:], ("--start-frame", "1", "--end-frame", "1800"))
            else:
                self.assertEqual(result, 1, report)
                self.assertNotEqual(report["status"], "verified")
                if case in ("unknown", "timeout"):
                    self.assertEqual(report["reason"], "export_unconfirmed")
                    self.assertTrue(report["cleanup_required"])
                    self.assertTrue(read(Path(report["attempt"]) / "job.json")["cleanup_required"])
                    if case == "timeout":
                        self.assertEqual(clock.now, 300)
                        offline.rename(self.src)
                else:
                    self.assertEqual(clock.now, 300)
                    self.assertEqual(report["reason"], "archive_unavailable")
                    offline.rename(self.src)

        run("short")
        pointer = self.work / "verified-export.json"
        previous = pointer.read_bytes()
        run("reuse")
        self.assertEqual(pointer.read_bytes(), previous)
        self.a.write_bytes(b"different")
        run("publish")
        self.assertEqual(pointer.read_bytes(), previous)
        run("verify")
        run("unknown")
        run("cancelled")
        run("before")
        run("timeout")

    def test_reindex_and_interruption_preserve_verified_export(self):
        render = self.verified_job()
        self.assertEqual(trip.execute(self.work, index_only=True)["status"], "indexed")
        with patch.object(TripCache, "index", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            trip.execute(self.work)
        self.assertEqual(read(self.work / "run-report.json")["status"], "interrupted")
        result = trip.execute(self.work)
        self.assertTrue(result["reused_export"])
        self.assertEqual(Path(result["attempt"]).name, "attempt-001")
        render.assert_called_once()

    def test_legacy_verified_report_survives_reindex_and_rejects_manual_edits(self):
        render = self.verified_job()
        (self.work / "verified-export.json").unlink(missing_ok=True)
        trip.execute(self.work, index_only=True)
        self.assertTrue(trip.execute(self.work)["reused_export"])
        prior = self.work / "attempt-001"
        (prior / "first-film.osp").write_bytes(b"manual edit")
        for _ in range(2):
            with self.assertRaises(VerificationError):
                trip.execute(self.work)
        self.assertEqual((prior / "first-film.osp").read_bytes(), b"manual edit")
        render.assert_called_once()

    def test_resume_rejects_modified_movie_after_reindex(self):
        render = self.verified_job()
        trip.execute(self.work, index_only=True)
        (self.work / "attempt-001" / "first-film.mp4").write_bytes(b"other")
        with self.assertRaises(VerificationError):
            trip.execute(self.work)
        render.assert_called_once()

    def test_resume_distinguishes_an_independent_chain_from_trip_edits(self):
        render = self.verified_job()
        root = self.work / "attempt-001"
        base = root / "first-film.osp"
        copy = root / "renamed.osp"
        copy.write_bytes(base.read_bytes())

        def publish(number, parent):
            folder = root / f"edit-{number:03d}"
            folder.mkdir()
            project, movie = folder / "film.osp", folder / "film.mp4"
            project.write_bytes(b"edit")
            movie.write_bytes(b"short movie")
            pipeline.write_json_atomic(folder / "changes.json", dict(source=str(parent), output=str(project)))
            pipeline.write_json_atomic(folder / "report.json", dict(
                status="verified", osp_path=str(project), mp4_path=str(movie), actual_frames=1500,
                verified_at_ns=time.time_ns(), osp_sha256=hash_file(project), mp4_sha256=hash_file(movie),
            ))
            return project

        other = publish(1, copy)
        publish(2, other)
        self.assertEqual(trip.execute(self.work)["osp_path"], str(base))
        child = publish(3, base)
        latest = publish(4, child)
        publish(5, other)
        self.assertEqual(trip.execute(self.work)["osp_path"], str(latest))
        # A loop or a missing parent cannot establish which original was edited.
        changes_path = child.parent / "changes.json"
        changes = read(changes_path)
        pipeline.write_json_atomic(changes_path, dict(changes, source=str(latest)))
        with self.assertRaisesRegex(ValueError, "edit history"):
            trip.execute(self.work)
        pipeline.write_json_atomic(changes_path, changes)
        (child.parent / "report.json").unlink()
        with self.assertRaisesRegex(ValueError, "edit history"):
            trip.execute(self.work)
        render.assert_called_once()

    def test_latest_shortened_edit_survives_reindex_and_skips_interrupted_edit(self):
        render = self.verified_job()
        root = self.work / "attempt-001"
        for n in (1, 2, 3):
            folder = root / f"edit-{n:03d}"
            folder.mkdir()
            osp, mp4 = folder / "film.osp", folder / "film.mp4"
            osp.write_bytes(b"saved project")
            if n == 3:
                break
            mp4.write_bytes(b"short movie")
            source = root / ("first-film.osp" if n == 1 else "edit-001/film.osp")
            pipeline.write_json_atomic(folder / "changes.json", dict(output=str(osp), source=str(source)))
            pipeline.write_json_atomic(folder / "report.json", dict(
                status="verified", osp_path=str(osp), mp4_path=str(mp4), actual_frames=1800 - n * 30,
                verified_at_ns=time.time_ns(), osp_sha256=hash_file(osp), mp4_sha256=hash_file(mp4),
            ))
        trip.execute(self.work, index_only=True)
        result = trip.execute(self.work)
        self.assertEqual(result["actual_frames"], 1740)
        self.assertEqual(result["original"]["actual_frames"], 1800)
        self.assertEqual(result["mp4_path"], str(root / "edit-002/film.mp4"))
        self.assertEqual(trip.brief_report(self.work, result)["edit"], "edit-002")
        (root / "edit-002/film.osp").write_bytes(b"manually modified")
        with self.assertRaises(VerificationError):
            trip.execute(self.work)
        render.assert_called_once()

    def test_changed_source_or_recipe_requires_new_export(self):
        render = self.verified_job()
        self.a.write_bytes(b"new clip")
        trip.execute(self.work, index_only=True)
        self.assertFalse(trip.execute(self.work)["reused_export"])
        recipe = read(self.work / "trip.json")
        recipe["seconds"] = 61
        pipeline.write_json_atomic(self.work / "trip.json", recipe)
        self.assertFalse(trip.execute(self.work)["reused_export"])
        self.assertTrue(trip.execute(self.work)["reused_export"])
        self.assertEqual(render.call_count, 3)

    def test_broken_checkpoint_or_attempt_does_not_trigger_a_new_render(self):
        render = self.verified_job()
        checkpoint = self.work / "verified-export.json"
        saved = read(checkpoint)
        checkpoint.write_text("{")
        with self.assertRaisesRegex(ValueError, "verified-export"):
            trip.execute(self.work)
        pipeline.write_json_atomic(checkpoint, dict(saved, attempt=str(self.work.parent / "attempt-001")))
        with self.assertRaisesRegex(ValueError, "folder"):
            trip.execute(self.work)
        pipeline.write_json_atomic(checkpoint, saved)
        (self.work / "attempt-001" / "report.json").unlink()
        with self.assertRaises(VerificationError):
            trip.execute(self.work)
        render.assert_called_once()

    def test_summary_keeps_the_source_inventory_in_the_job(self):
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(pipeline, "_probe_video", side_effect=fake_probe),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = trip.main(["--source", str(self.src), "--work", str(self.work), "--summary", "--index-only"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue()), {
            "job":"job", "status":"indexed", "indexed":2, "skipped":0, "available_frames":1920, "fps":30,
        })
        report = read(self.work / "run-report.json")
        self.assertIn("--summary", report["resume"])
        for row in report["files"]:
            self.assertNotIn(row["sha256"], out.getvalue() + err.getvalue())
        self.assertNotIn("clip.mp4", out.getvalue() + err.getvalue())
        self.assertNotIn(str(self.work.parent), out.getvalue() + err.getvalue())
        report.update(status="verified", actual_frames=1800, reused_export=True)
        brief = trip.brief_report(self.work, report)
        self.assertEqual(brief["attempt"], "attempt-001")
        self.assertTrue(brief["reused_export"])
        self.assertNotIn("files", brief)

    def test_summary_failure_does_not_echo_the_source_path(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            result = trip.main(["--source", str(self.src / "personal-folder"), "--summary"])
        self.assertEqual(result, 1)
        self.assertNotIn("personal-folder", stderr.getvalue())

    def test_summary_postprocessing_does_not_leak_probe_diagnostics(self):
        # Capture the inherited process descriptors as well as Python's sys.stderr.
        program = """
from video_composer import trip
from unittest.mock import patch
import sys
with patch.object(trip, 'execute', return_value={'status': 'verified', 'mp4_path': sys.argv[1]}):
    raise SystemExit(trip.main(['--resume', '.', '--summary', *sys.argv[2:]]))
"""
        probe = self.work.parent / "probe"
        probe.write_text("#!/bin/sh\necho private-media-path >&2\nexit 1\n")
        probe.chmod(0o700)
        source = self.src / "private-media-path.mp4"
        source.write_bytes(b"synthetic")
        env = dict(os.environ, VC_FFPROBE=str(probe), PYTHONPATH=str(Path(trip.__file__).parents[1]))
        for options in (["--music", "score.wav"], ["--annotations", "titles", "--annotation-profile", "local.json"]):
            with self.subTest(options=options):
                result = subprocess.run(
                    [sys.executable, "-B", "-c", program, str(source), *options],
                    env=env, capture_output=True, text=True, check=False,
                )
                self.assertEqual(result.returncode, 1)
                self.assertIn("Trip failed", result.stderr)
                self.assertNotIn("private-media-path", result.stdout + result.stderr)
                self.assertNotIn(str(self.src), result.stdout + result.stderr)

    def test_trip_soundtrack_uses_the_annotated_copy(self):
        parent = self.work / "attempt-001"
        report = {
            "status": "verified", "mp4_path": str(parent / "first-film.mp4"), "files": [],
            "attempt": str(parent), "actual_frames": 1800, "reused_export": True,
        }
        copy = parent / "annotations-001" / "annotated.mp4"
        cues = {"status": "verified", "mp4_path": str(copy), "cues": 3}
        with (
            patch.object(trip, "execute", return_value=report),
            patch.object(trip.annotations, "deliver", return_value=cues),
            patch.object(trip.soundtrack, "deliver", return_value={"status": "previewed", "previews": 2}) as mix,
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            result = trip.main(["--resume", str(self.work), "--summary", "--annotations", "both",
                                "--annotation-profile", "local.json", "--music", "auto",
                                "--music-library", str(self.src)])
        self.assertEqual(result, 0)
        self.assertEqual(mix.call_args.args[1:], (copy, copy.parent / "soundtrack-001"))
        self.assertEqual(mix.call_args.kwargs["cues"], cues)
        summary = json.loads(out.getvalue())
        self.assertEqual(summary["annotations"], {"folder": "annotations-001", "cues": 3})
        self.assertEqual(summary["soundtrack"], {"folder": "soundtrack-001", "status": "previewed", "previews": 2})
        self.assertNotIn(str(self.work), out.getvalue())

    @contextlib.contextmanager
    def offline_editor(self):
        from video_composer import quality

        def create(adapter, scenes, project):
            project.write_text(json.dumps(scenes))
            adapter._saved_sha256 = hash_file(project)

        starts = []

        def editor(*args, **kwargs):
            if args[:2] == ("session", "start"):
                return dict(session_id="test-session")
            if args[:2] == ("export", "start"):
                starts.append(args)
                Path(args[2]).write_bytes(b"film")
                return dict(job_id="our-job")
            if args[:2] == ("export", "status"):
                return dict(job_id="our-job", state="completed")
            return [] if args[:2] == ("file", "list") else {}

        def inspect(_, media, start, length, cache):
            return dict(samples=round(length / 5), flags=[], penalty=0.0)

        with (patch.object(pipeline, "_probe_video", side_effect=fake_probe),
              patch.object(trip, "run_preflight"), patch.object(quality, "_inspect", side_effect=inspect),
              patch.object(pipeline.OpenShotCLI, "create_project", create),
              patch.object(pipeline.OpenShotCLI, "call", side_effect=editor),
              patch.object(pipeline, "verify_project", return_value=[]),
              patch.object(pipeline, "verify_movie",
                           side_effect=lambda *args: dict(actual_frames=args[-1].target_frames)),
              contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO())):
            yield starts

    def test_pending_cut_resume(self):
        from video_composer import quality

        def stop(project, movie, frames):
            if partial:
                movie.write_bytes(b"partial")
            raise KeyboardInterrupt

        def snapshot():
            return {p: p.read_bytes() for p in first.rglob("*") if p.is_file()}

        for partial in (False, True):
            root = self.work.parent / ("partial" if partial else "empty")
            first, second = root / "attempt-001", root / "attempt-002"
            with self.offline_editor() as starts:
                with patch.object(pipeline.OpenShotCLI, "reopen_and_export", side_effect=stop):
                    trip.main(["--source", str(self.src), "--work", str(root), "--selection", "quality"])
                self.assertTrue(read(root / "run-report.json")["unverified_export"])
                self.assertTrue((root / "pending-cut.json").is_file())
                original = snapshot()
                self.assertEqual((first / "first-film.mp4").exists(), partial)
                with (patch.object(TripCache, "local_cut", side_effect=AssertionError),
                      patch.object(TripCache, "prepare_cut", side_effect=AssertionError),
                      patch.object(quality, "screen", side_effect=AssertionError)):
                    report = trip.execute(root)
                self.assertTrue(report["reused_cut"])
                self.assertEqual(report["resumed_from"], str(first))
                self.assertEqual(report["actual_frames"], 1800)
                self.assertEqual(starts, [("export", "start", str(second / "first-film.mp4"),
                                           "--start-frame", "1", "--end-frame", "1800")])
                for name in ("cut-list.json", "selection-trace.json"):
                    old, new = read(first / name), read(second / name)
                    self.assertNotEqual(old.pop("run_id"), new.pop("run_id"))
                    old.pop("created_at_ns", None)
                    new.pop("created_at_ns", None)
                    self.assertEqual(old, new)
                with patch.object(pipeline, "OpenShotCLI", side_effect=AssertionError):
                    self.assertTrue(trip.execute(root)["reused_export"])
                self.assertEqual(snapshot(), original)

    def test_pending_evidence(self):
        from video_composer import outfits, trip_media, vision
        from video_composer.archive import digest
        if __package__:
            from .test_vision import LoopbackVision
        else:
            from test_vision import LoopbackVision

        def interrupt(root, *options, source=None):
            with patch.object(pipeline.OpenShotCLI, "reopen_and_export", side_effect=KeyboardInterrupt):
                trip.main(["--source", str(source or self.src), "--work", str(root), *options])
            report = read(root / "run-report.json")
            self.assertTrue(report["unverified_export"], report)
            self.assertTrue((root / "pending-cut.json").exists())
            return Path(report["attempt"])

        def resume(root, **kwargs):
            with (patch.object(TripCache, "prepare_cut", side_effect=AssertionError),
                  patch.object(TripCache, "outfits", side_effect=AssertionError),
                  patch.object(pipeline, "_review_cut_list", side_effect=AssertionError),
                  patch.object(vision, "vision_cut", side_effect=AssertionError),
                  patch.object(trip_media, "render_photo", side_effect=AssertionError)):
                report = trip.execute(root, **kwargs)
            self.assertTrue(report["reused_cut"])
            self.assertFalse(any(report["counts"][key] for key in
                                 ("screen_completed", "review_completed", "outfits_completed")))
            return Path(report["attempt"])

        options, calls, _ = self.quota_job(None)
        with self.offline_editor() as starts:
            root = self.work.parent / "time"
            first = interrupt(root, "--selection", "time")
            trace = first / "selection-trace.json"
            pointer = root / "pending-cut.json"
            initial, original = pointer.read_bytes(), trace.read_bytes()
            for change in ("source_in_frame", "reason", "evidence_ids", "run_id", "link", "checksum"):
                saved = read(pointer)
                if change == "link":
                    trace.unlink()
                    trace.symlink_to(self.a)
                elif change == "checksum":
                    saved["checksum"] = "0" * 64
                else:
                    data = read(trace)
                    if change == "run_id":
                        data[change] = "foreign"
                    else:
                        data["scenes"][0][change] = ["foreign"] if change == "evidence_ids" else "foreign"
                    pipeline.write_json_atomic(trace, data)
                    saved["artifacts"][trace.name] = hash_file(trace)
                    del saved["checksum"]
                    saved["checksum"] = digest(saved)
                pipeline.write_json_atomic(pointer, saved)
                with self.assertRaisesRegex(ValueError, "invalid_pending_cut"):
                    trip.execute(root)
                self.assertEqual(starts, [])
                trace.unlink()
                trace.write_bytes(original)
                pointer.write_bytes(initial)
            resume(root)

            root = self.work.parent / "photo"
            keep = root.with_suffix(".json")
            pipeline.write_json_atomic(keep, dict(moments=[dict(sha256=hash_file(self.a), start_s=0, end_s=2)]))
            subprocess.run([DEFAULT_FFMPEG, "-v", "error", "-f", "lavfi", "-i", "color=blue",
                            "-frames:v", "1", str(self.src / "still.jpg")], check=True)
            first = interrupt(root, "--photos", "still", "--keep", str(keep))
            photo = first / "photos" / "photo-001.mp4"
            content = photo.read_bytes()
            photo.write_bytes(b"broken")
            with self.assertRaisesRegex(ValueError, "invalid_pending_cut"):
                trip.execute(root)
            photo.write_bytes(content)
            stat = read(first / "photos.json")["photos"][0]["clip"]
            os.utime(photo, ns=(stat["mtime_ns"], stat["mtime_ns"]))
            second = resume(root)
            copy = second / "photos" / photo.name
            self.assertEqual(copy.read_bytes(), content)
            for name in ("cut-list.json", "selection-trace.json", "photos.json"):
                self.assertIn(str(copy), (second / name).read_text())
                self.assertNotIn(str(photo), (second / name).read_text())

            root = self.work.parent / "outfits"
            rows = tuple(outfits.LocalObservation(i, (.1, .1, .3, .4), "person", ("torso:blue",), None)
                         for i in range(960))
            with (patch.object(pipeline, "_outfit_frame_batches", return_value=[[(self.a, 0)]]),
                  patch.object(pipeline.VisionOutfitRunner, "run", return_value=rows)):
                first = interrupt(root, "--outfit", "A=blue jacket")
            second = resume(root)
            self.assertEqual(read(first / "appearance-list.json"), read(second / "appearance-list.json"))

            root = self.work.parent / "vision"
            server = LoopbackVision()
            self.addCleanup(server.close)
            profile = root.with_suffix(".json")
            pipeline.write_json_atomic(profile, server.profile())
            videos = root.parent / "fixtures"
            for color in ("cyan", "red"):
                create_media(DEFAULT_FFMPEG, videos / (color + ".mp4"), with_audio=True,
                             duration_seconds=32, color=color)
            first = interrupt(root, "--selection", "vision", "--analysis-brief", "jumps",
                              "--vision-profile", str(profile), "--vision-max-calls", "200", source=videos)
            count = len(server.requests)
            second = resume(root)
            self.assertEqual(len(server.requests), count)
            self.assertEqual(read(root / "run-report.json")["vision"]["vision_calls"], 0)
            for name in ("vision-sampling.json", "vision-observations.json", "vision-decisions.json"):
                self.assertEqual(read(first / name), read(second / name))

            with (patch.object(pipeline.OpenShotCLI, "reopen_and_export", side_effect=KeyboardInterrupt),
                  self.assertRaises(KeyboardInterrupt)):
                trip.execute(self.work, **options)
            count = len(calls)
            second = resume(self.work, **options)
            self.assertEqual(len(calls), count)
            self.assertEqual(read(second / "review.json")["invocations"], 0)

    def test_stale_terminal_state_cannot_hide_a_running_attempt(self):
        with self.offline_editor() as starts:
            self.assertEqual(trip.main(["--source", str(self.src), "--work", str(self.work)]), 0)
            state = self.work / "export-state.json"
            old = read(state)
            self.a.write_bytes(b"new source")
            editor = OpenShotCLI.call.side_effect

            def unknown(*args, **kwargs):
                if args[:2] == ("session", "start"):
                    return dict(session_id="second-session")
                if args[:2] == ("export", "status"):
                    return dict(job_id="second-job", state="unknown")
                result = editor(*args, **kwargs)
                return dict(job_id="second-job") if args[:2] == ("export", "start") else result

            with patch.object(OpenShotCLI, "call", side_effect=unknown), self.assertRaises(pipeline.UnconfirmedExport):
                trip.execute(self.work)
            local = self.work / "attempt-002" / state.name
            current = read(local)
            self.assertNotEqual(old["run_id"], current["run_id"])
            self.assertEqual(current["state"], "running")
            pipeline.write_json_atomic(state, old)
            with (patch.object(OpenShotCLI, "confirm_stopped", side_effect=pipeline.UnconfirmedExport) as check,
                  contextlib.redirect_stderr(io.StringIO()) as err):
                self.assertEqual(trip.main(["--resume", str(self.work)]), 1)
                check.assert_called_once_with(current["session_id"], current["job_id"])
            self.assertIn("OpenShot", err.getvalue())
            self.assertIn("both copies of export-state.json", err.getvalue())
            failure = read(self.work / "run-report.json")
            self.assertEqual(failure["reason"], "export_unconfirmed")
            summary = trip._failure_summary(self.work, failure)
            self.assertIs(summary["cleanup_required"], True)
            self.assertNotIn(str(self.work), json.dumps(summary))
            self.assertEqual(len(starts), 2)
            with (patch.object(OpenShotCLI, "confirm_stopped", return_value="cancelled"),
                  patch.object(pipeline, "compose", side_effect=KeyboardInterrupt),
                  self.assertRaises(KeyboardInterrupt)):
                trip.execute(self.work)
            self.assertEqual(read(state), read(local))
            self.assertEqual(read(state)["run_id"], current["run_id"])
            self.assertEqual(read(state)["state"], "cancelled")
            self.assertTrue(trip.execute(self.work)["reused_cut"])
            self.assertEqual(len(starts), 3)

    def test_conflicting_export_identity_fails_closed(self):
        from video_composer.archive import digest

        with self.offline_editor() as starts:
            self.assertEqual(trip.main(["--source", str(self.src), "--work", str(self.work)]), 0)
            state = self.work / "export-state.json"
            original = read(state)
            original.pop("checksum")
            attempt = Path(original["attempt"])
            self.a.write_bytes(b"new source")
            with patch.object(OpenShotCLI, "confirm_stopped") as check:
                for key in ("run_id", "job_id", "session_id"):
                    changed = dict(original, **{key: "foreign"})
                    pipeline.write_json_atomic(state, dict(changed, checksum=digest(changed)))
                    with self.subTest(key=key), self.assertRaises(pipeline.UnconfirmedExport):
                        trip.execute(self.work)
                pipeline.write_json_atomic(state, dict(original, checksum=digest(original)))
                job = read(attempt / "job.json")
                pipeline.write_json_atomic(attempt / "job.json", dict(
                    job, stage="export_unconfirmed", job_id="other", session_id=original["session_id"]))
                with self.assertRaises(pipeline.UnconfirmedExport):
                    trip.execute(self.work)
                check.assert_not_called()
            self.assertEqual(len(starts), 1)

    def test_failed_starting_checkpoint_never_dispatched_a_writer(self):
        write = pipeline.write_json_atomic
        for name in ("root", "local"):
            root = self.work.parent / name
            failed = root if name == "root" else root / "attempt-001"

            def fail(path, payload):
                if path == failed / "export-state.json" and payload["state"] == "starting":
                    raise OSError("checkpoint unavailable")
                write(path, payload)

            with self.subTest(name=name), self.offline_editor() as starts:
                with patch.object(pipeline, "write_json_atomic", side_effect=fail):
                    self.assertEqual(trip.main(["--source", str(self.src), "--work", str(root)]), 1)
                self.assertEqual(starts, [])
                with patch.object(OpenShotCLI, "confirm_stopped", side_effect=AssertionError):
                    self.assertTrue(trip.execute(root)["reused_cut"])
                self.assertEqual(len(starts), 1)

    def test_each_running_checkpoint_write_can_fail(self):
        write = pipeline.write_json_atomic
        for name in ("root", "local", "both"):
            root = self.work.parent / name
            local = root / "attempt-001"
            failed, other = (root, local) if name == "root" else (local, root)

            def fail(path, payload):
                if (path.name == "export-state.json" and payload["state"] == "running"
                        and (name == "both" or path.parent == failed)):
                    raise OSError("checkpoint unavailable")
                write(path, payload)

            with self.subTest(name=name), self.offline_editor() as starts:
                with (patch.object(pipeline, "write_json_atomic", side_effect=fail),
                      patch.object(OpenShotCLI, "confirm_stopped", side_effect=pipeline.UnconfirmedExport) as check,
                      patch.object(OpenShotCLI, "stop_session") as stop):
                    self.assertEqual(trip.main(["--source", str(self.src), "--work", str(root)]), 1)
                    check.assert_called_once_with("test-session", "our-job")
                    stop.assert_not_called()
                    self.assertTrue(read(root / "run-report.json")["cleanup_required"])
                    evidence = local / "job.json" if name == "both" else other / "export-state.json"
                    self.assertEqual(read(evidence)["job_id"], "our-job")
                    with self.assertRaises(pipeline.UnconfirmedExport):
                        trip.execute(root)
                self.assertEqual(len(starts), 1)
                self.assertTrue(trip.execute(root)["reused_cut"])
                self.assertEqual(len(starts), 2)

    def test_verified_pointer_binds_exact_report_and_attempt(self):
        with self.offline_editor() as starts:
            self.assertEqual(trip.main(["--source", str(self.src), "--work", str(self.work)]), 0)
            self.a.write_bytes(b"changed archive")
            second = trip.execute(self.work)
            first = self.work / "attempt-001"
            self.assertEqual(read(first / "report.json")["actual_frames"], second["actual_frames"])
            pointer = self.work / "verified-export.json"
            saved = read(pointer)
            report = Path(second["attempt"]) / "report.json"
            legacy = {key: saved[key] for key in ("attempt", "input_digest", "catalog_digest")}
            for changed in (dict(legacy, schema_version=1, attempt=str(first)), dict(saved, attempt=str(first)),
                            dict(saved, run_id=read(first / "report.json")["run_id"])):
                pipeline.write_json_atomic(pointer, changed)
                with self.assertRaises(VerificationError):
                    trip.execute(self.work)
            pipeline.write_json_atomic(pointer, saved)
            self.assertEqual(saved["run_id"], read(report)["run_id"])
            self.assertEqual(saved["report_sha256"], hash_file(report))
            pipeline.write_json_atomic(report, dict(read(report), dark_intervals=[1]))
            with self.assertRaises(VerificationError):
                trip.execute(self.work)
            self.assertEqual(len(starts), 2)

    def test_legacy_report_requires_verified_sources_and_matching_run(self):
        with self.offline_editor() as starts:
            self.assertEqual(trip.main(["--source", str(self.src), "--work", str(self.work)]), 0)
            pointer = self.work / "verified-export.json"
            saved = read(pointer)
            old = {key: saved[key] for key in ("attempt", "input_digest", "catalog_digest")}
            report = Path(saved["attempt"]) / "report.json"
            original = read(report)
            for key in ("input_digest", "catalog_digest", "reused_cut", "resumed_from"):
                original.pop(key, None)
            (self.work / "pending-cut.json").unlink()
            for changed in (dict(original, source_integrity=[]), dict(original, run_id="foreign")):
                pipeline.write_json_atomic(pointer, dict(old, schema_version=1))
                pipeline.write_json_atomic(report, changed)
                with self.assertRaises(VerificationError):
                    trip.execute(self.work)
            pipeline.write_json_atomic(report, original)
            self.assertTrue(trip.execute(self.work)["reused_export"])
            self.assertEqual(read(pointer)["report_sha256"], hash_file(report))
            self.assertTrue(trip.execute(self.work)["reused_export"])
            self.assertEqual(len(starts), 1)

    def test_export_commit_boundaries(self):
        write = pipeline.write_json_atomic
        for boundary in ("report.json", "verified-export.json"):
            root = self.work.parent / boundary.split(".")[0]

            def stop(path, payload):
                write(path, payload)
                if path.name == boundary:
                    raise KeyboardInterrupt

            with self.offline_editor() as starts:
                with patch.object(pipeline, "write_json_atomic", side_effect=stop):
                    self.assertEqual(trip.main(["--source", str(self.src), "--work", str(root)]), 130)
                prior = root / "attempt-001"
                (root / "attempt-007").mkdir()
                restored = trip.execute(root)
                self.assertEqual(len(starts), 1, "a verified attempt was exported twice")
                self.assertTrue(restored["reused_export"])
                self.assertEqual(restored["attempt"], str(prior))
                self.assertEqual(read(root / "verified-export.json")["attempt"], str(prior))
                with patch.object(trip, "fresh", side_effect=ValueError("No unused attempt name")):
                    self.assertTrue(trip.execute(root)["reused_export"])
                (prior / "first-film.osp").write_bytes(b"manual")
                with self.assertRaises(VerificationError):
                    trip.execute(root)
                self.assertEqual(len(starts), 1)

        root = self.work.parent / "uncertain"
        with self.offline_editor() as starts:
            editor = pipeline.OpenShotCLI.call.side_effect
            status = "unknown"

            def interrupted(*args, **kwargs):
                if args[:2] == ("export", "status"):
                    self.assertEqual((kwargs["session_id"], args[2]), ("test-session", "our-job"))
                    return dict(job_id="our-job", state=status)
                return editor(*args, **kwargs)

            with patch.object(pipeline.OpenShotCLI, "call", side_effect=interrupted):
                self.assertEqual(trip.main(["--source", str(self.src), "--work", str(root)]), 1)
                for status in ("running", "unknown"):
                    self.assertEqual(trip.main(["--resume", str(root)]), 1)
                    self.assertEqual(read(root / "run-report.json")["reason"], "export_unconfirmed")
                    self.assertEqual(len(starts), 1)
                status = "completed"
                self.assertTrue(trip.execute(root)["reused_cut"])
                self.assertEqual(len(starts), 2)

            pointer = root / "verified-export.json"
            old = pointer.read_bytes()
            self.a.write_bytes(b"new source")
            with (patch.object(pipeline.OpenShotCLI, "reopen_and_export", side_effect=KeyboardInterrupt),
                  self.assertRaises(KeyboardInterrupt)):
                trip.execute(root)
            self.assertEqual(pointer.read_bytes(), old)
            with patch.object(TripCache, "prepare_cut", side_effect=AssertionError):
                self.assertTrue(trip.execute(root)["reused_cut"])
            self.assertNotEqual(pointer.read_bytes(), old)

    def test_resume_keeps_partial_export_and_uses_new_attempt(self):
        from video_composer.preflight import PreflightResult, ToolPaths

        preflight = PreflightResult(self.src, self.work, 60, None, ToolPaths(*["/bin/echo"] * 3), ())

        def fail(req, *, archive):
            req.work_dir.mkdir()
            (req.work_dir / "first-film.mp4").write_bytes(b"partial")
            pipeline.write_json_atomic(
                req.work_dir / "job.json", dict(status="failed", stage="export_unconfirmed")
            )
            raise RuntimeError("export unconfirmed")

        with (
            patch.object(pipeline, "_probe_video", side_effect=fake_probe),
            patch.object(trip, "run_preflight", return_value=preflight),
            patch.object(pipeline, "compose", side_effect=fail) as compose,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(trip.main(["--source", str(self.src), "--work", str(self.work)]), 1)
            self.assertEqual(trip.main(["--resume", str(self.work)]), 1)
        report = read(self.work / "run-report.json")
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["stage"], "export_unconfirmed")
        self.assertTrue(report["unverified_export"])
        self.assertEqual(report["counts"]["probes_reused"], 2)
        self.assertEqual(report["attempt"], str(self.work / "attempt-002"))
        self.assertEqual((self.work / "attempt-001" / "first-film.mp4").read_bytes(), b"partial")
        compose.assert_called_once()

    def test_terminal_report(self):
        from video_composer.select import SelectionResult, SelectionShortfall, SelectionTrace
        from video_composer.vision_provider import VisionError

        resume = ["--resume", str(self.work), "--summary"]
        path = self.work / "run-report.json"
        private = "private-note secret-token recipient-host model-name private-receipt"
        out, err = io.StringIO(), io.StringIO()
        with (patch.object(pipeline, "_probe_video", side_effect=fake_probe),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
              patch.object(trip, "run_preflight"), patch.object(pipeline, "compose") as render):
            self.assertEqual(trip.main(["--source", str(self.src), "--work", str(self.work),
                                        "--setup-seconds", "3", "--index-only", "--summary"]), 0)
            initial = read(path)
            for status, available, shortfall in (
                ("no_matches", 0, None),
                ("insufficient_allowed_material", 1530, SelectionShortfall(1530, 270, 1800)),
            ):
                result = SelectionResult(status, private, None, SelectionTrace(()), shortfall)
                render.side_effect = pipeline.SelectionUnavailable(result)
                self.assertEqual(trip.main(resume), 1)
                report = read(path)
                self.assertEqual(report["available_frames"], available)
                self.assertEqual(report["missing_frames"], 1800 - available)
                self.assertEqual(report["status"], status)
                self.assertIn("run-report.json", out.getvalue() + err.getvalue())
            self.assertEqual(initial["processing"]["processed"], [])
            self.assertEqual(len(initial["processing"]["indexed"]), 2)
            render.side_effect = VisionError(private)
            self.assertEqual(trip.main(resume), 1)
            self.assertIsNone(read(path)["available_frames"])
            self.assertIsNone(read(path)["missing_frames"])

            def interrupted(request, *, archive):
                request.work_dir.mkdir()
                request.progress("exporting")
                state = read(path)
                self.assertEqual(state["stage"], "exporting")
                self.assertTrue(state["unverified_export"])
                self.assertEqual(state["setup_seconds"], 3)
                self.assertEqual(state["counts"]["probes_reused"], 2)
                self.assertFalse((request.work_dir / "first-film.mp4").exists())
                raise KeyboardInterrupt

            render.side_effect = interrupted
            self.assertEqual(trip.main(resume), 130)
            state = read(path)
            self.assertEqual(state["status"], "interrupted")
            self.assertTrue(state["unverified_export"])
            state.update(status="exporting", in_progress=True)
            pipeline.write_json_atomic(path, state)
            self.assertEqual(trip.main(resume + ["--index-only"]), 0)
            report = read(path)
            self.assertEqual(report["previous_interruption"]["stage"], "exporting")
            self.assertTrue(report["unverified_export"])
            (self.work / "verified-export.json").write_text("{")
            self.assertEqual(trip.main(resume), 1)
            self.assertEqual(read(path)["status"], "failed")
            self.assertIn("--resume", read(path)["resume"])
            for marker in (*private.split(), str(self.work.parent), str(self.src)):
                self.assertNotIn(marker, out.getvalue() + err.getvalue())

        program = """
import sys, subprocess
from unittest.mock import patch
from video_composer import trip
def fail(*args, **kwargs):
    subprocess.run([sys.executable, '-c', 'import sys; print(sys.argv[1], file=sys.stderr)', sys.argv[2]])
    raise ValueError(sys.argv[2])
with patch.object(trip, 'execute', side_effect=fail):
    raise SystemExit(trip.main(['--resume', sys.argv[1], '--summary']))
"""
        child = subprocess.run([sys.executable, "-B", "-c", program, str(self.work), private],
                               capture_output=True, text=True)
        self.assertEqual(child.returncode, 1)
        self.assertNotIn(private, child.stdout + child.stderr)

    def test_shorter_duration_advice_is_for_a_new_trip(self):
        with self.offline_editor() as starts, contextlib.redirect_stderr(io.StringIO()) as err:
            args = ["--source", str(self.src), "--selection", "quality"]
            self.assertEqual(trip.main([*args, "--work", str(self.work), "--seconds", "90"]), 1)
            report = read(self.work / "run-report.json")
            self.assertEqual(report["missing_frames"], 780)
            self.assertEqual(report["suggested_duration_seconds"], 64)
            self.assertIn("new job", report["advice"])
            self.assertIn("--seconds 64", report["advice"])
            self.assertIn(report["advice"], err.getvalue())
            self.assertNotIn("--duration-seconds", err.getvalue())
            self.assertNotIn("--seconds", report["resume"])
            self.assertEqual(starts, [])
            other = self.work.with_name("shorter")
            self.assertEqual(trip.main([*args, "--work", str(other), "--seconds", "64"]), 0)
            self.assertEqual(read(self.work / "trip.json")["seconds"], 90)

    def test_shortage_is_exact_and_no_export(self):
        self.b.unlink()
        with (
            patch.object(pipeline, "_probe_video", side_effect=fake_probe),
            patch.object(pipeline, "OpenShotCLI") as adapter,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(trip.main(["--source", str(self.src), "--work", str(self.work)]), 1)
        report = read(self.work / "run-report.json")
        self.assertEqual(report["missing_frames"], 840)
        self.assertIn("--resume", report["resume"])
        adapter.assert_not_called()

    def test_local_cache_identity(self):
        from dataclasses import replace
        from video_composer import quality
        from video_composer.outfits import OutfitSpec

        self.work.mkdir()
        cache = TripCache(self.work)
        cache.quality = True
        cache.catalog = tuple(replace(fake_probe(None, p), sha256=hash_file(p),
                                      duration_frames=7200) for p in (self.a, self.b))
        request = pipeline.ComposeRequest(self.src, self.work, 60)
        calls = []
        interrupt = True

        def inspect(tool, source, start, length, cache):
            nonlocal interrupt
            calls.append((source.path, start))
            if interrupt and len(calls) == 3:
                interrupt = False
                raise KeyboardInterrupt
            return dict(samples=length // 5, flags=[], penalty=0.0)

        with patch.object(quality, "_inspect", side_effect=inspect):
            with self.assertRaises(KeyboardInterrupt):
                cache.local_cut(1800, request=request)
            cache.local_cut(1800, request=request)
            self.assertNotIn(calls[0], calls[3:])
            self.assertNotIn(calls[1], calls[3:])
            self.assertEqual(cache.counts["screen_reused"], 2)
            self.assertEqual(cache.counts["screen_completed"], 6)
            slots = sorted(cache.cache.glob("screen-*.json"))
            slots[0].write_bytes(slots[1].read_bytes())
            calls.clear()
            cache.local_cut(1800, request=request)
            self.assertEqual(len(calls), 1)
            calls.clear()
            self.a.write_bytes(b"z" * 100)
            cache.catalog = (replace(cache.catalog[0], sha256=hash_file(self.a)), cache.catalog[1])
            cache.local_cut(1800, request=request)
            self.assertEqual([p for p, _ in calls], [self.a] * 3)
            calls.clear()
            cache.local_cut(1800, request=replace(request, ffmpeg_path="/bin/echo"))
            self.assertEqual(len(calls), 6)

        sample = self.work / "sample"
        sample.write_bytes(b"one")
        specs = (OutfitSpec("A", sample_path=sample, sample_box=(0, 0, 1, 1)),)
        request = replace(request, outfit_specs=specs)
        decoded = []

        def frames(tool, media, folder, *, reuse):
            for chunk in range(2):
                if reuse(chunk):
                    yield None
                else:
                    decoded.append((media.path, chunk))
                    yield ((media.path, chunk * 3600),)

        def run(inputs=request, excluded=()):
            decoded.clear()
            self.assertEqual(cache.outfits(inputs, set(excluded)), ())
            return list(decoded)

        with (patch.object(pipeline, "_outfit_frame_batches", side_effect=frames),
              patch.object(pipeline.VisionOutfitRunner, "run", return_value=())):
            self.assertEqual(len(run()), 4)
            self.assertEqual(run(), [])
            slots = sorted(cache.cache.glob("outfit-*.json"))
            slots[0].write_bytes(slots[1].read_bytes())
            self.assertEqual(len(run()), 1)
            cache.catalog = (replace(cache.catalog[0], sha256="d"*64), cache.catalog[1])
            self.assertEqual(run(), [(self.a, 0), (self.a, 1)])
            sample.write_bytes(b"two")
            self.assertEqual(len(run()), 4)
            self.assertEqual(run(excluded=[(self.b, 0)]), [(self.b, 0)])
            self.assertEqual(run(excluded=[(self.b, 0)]), [])
            self.assertEqual(len(run(replace(request, ffmpeg_path="/bin/echo"))), 4)

        from video_composer.archive import digest
        from video_composer.outfits import Appearance
        source = cache.catalog[1]
        cache.outfit_source(source, specs)
        appearance = Appearance("source-0002", str(self.b), 0, 3, "A", ("blue",), track_id="0-t")
        cache.save_outfit_chunk(source, 0, [appearance])
        cache.catalog = cache.catalog[::-1]
        self.assertEqual(cache.outfit_chunk(source, 0, "source-0001"),
                         [replace(appearance, source_key="source-0001")])
        identity = cache._outfit_identity(source, 0)
        path = cache._path("outfit", identity)
        data = read(path)
        data["rows"][0]["participant"] = "unexpected"
        data["digest"] = digest([identity, data["rows"]])
        pipeline.write_json_atomic(path, data)
        self.assertIsNone(cache.outfit_chunk(source, 0, "source-0001"))

    def test_interrupt_inside_one_long_source_skips_completed_vision_chunk(self):
        from video_composer.outfits import OutfitSpec

        self.work.mkdir()
        cache = TripCache(self.work)
        cache.catalog = (Source(self.a, 100, 1, 4500, True),)
        request = pipeline.ComposeRequest(
            self.src, self.work, 60, outfit_specs=(OutfitSpec("A", "blue jacket"),)
        )
        decoded = []

        def frames(tool, media, folder, *, reuse):
            for chunk in range(2):
                if reuse(chunk):
                    yield None
                else:
                    decoded.append(chunk)
                    yield ((media.path, chunk * 3600),)

        with (
            patch.object(pipeline, "_outfit_frame_batches", side_effect=frames),
            patch.object(pipeline.VisionOutfitRunner, "run", side_effect=[(), KeyboardInterrupt(), ()]),
        ):
            with self.assertRaises(KeyboardInterrupt):
                cache.outfits(request, set())
            self.assertEqual(cache.outfits(request, set()), ())
        self.assertEqual(decoded, [0, 1, 1])
        self.assertEqual(cache.counts["outfits_reused"], 1)

    def quota_job(self, fail_at):
        root = self.work.parent
        home, receipt = root / "home", root / "approval.json"
        home.mkdir()
        version = "codex-cli 0.180.0"
        review.write_review_approval(receipt, review.ReviewApproval(
            1, "approved", "private-account", "private-workspace", "2000-01-03T00:00:00Z",
            home, version, review.isolation_profile_digest(), True))
        calls, previews = [], root / "previews"

        def runner(argv, **kwargs):
            if argv[-1] == "--version":
                return subprocess.CompletedProcess(argv, 0, version)
            if argv[-1] == "--help":
                return subprocess.CompletedProcess(argv, 0, " ".join(review.REQUIRED_CODEX_OPTIONS))
            first = json.loads(kwargs["input"])["assets"][0]
            calls.append(first["asset_id"])
            if len(calls) == fail_at:
                event = dict(type="turn.failed", error=dict(message="You’ve hit your usage limit."))
                return subprocess.CompletedProcess(argv, 1, json.dumps(event), "provider-private")
            end = 8000 if first["relative_time_ms"] == 24000 else 12000
            row = dict(asset_id=first["asset_id"], in_ms=0, out_ms=end)
            Path(argv[-1]).write_text(json.dumps(dict(items=[row])))
            return subprocess.CompletedProcess(argv, 0, "", "")

        def preview(_, path, frame, out):
            with previews.open("a") as log:
                print(frame, file=log)
            out.write_bytes(b"\xff\xd8\xff\xda\x00\x02\x00\xff\xd9")

        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(patch.object(pipeline, "_probe_video", side_effect=fake_probe))
        stack.enter_context(patch.object(trip, "run_preflight"))
        stack.enter_context(patch.object(pipeline, "_write_preview", side_effect=preview))
        stack.enter_context(patch.object(review.shutil, "which", return_value="/bin/echo"))
        stack.enter_context(patch.object(review, "probe_os_isolation"))
        self.assertEqual(trip.main(["--source", str(self.src), "--work", str(self.work),
                                    "--review-mode", "codex", "--review-codex-home", str(home),
                                    "--review-approval", str(receipt), "--seconds", "60", "--index-only"]), 0)
        return dict(review_home=home, approval=receipt, review_runner=runner), calls, previews

    def test_changed_preview_source_cannot_reach_provider(self):
        from video_composer import recovery
        options, calls, _ = self.quota_job(None)

        def preview(_, path, frame, out):
            path.write_bytes(b"other file")
            out.write_bytes(b"\xff\xd8\xff\xda\x00\x02\x00\xff\xd9")

        with (patch.object(pipeline, "_write_preview", side_effect=preview),
              self.assertRaisesRegex(recovery.ArchiveUnavailable, "archive_changed")):
            trip.execute(self.work, **options)
        self.assertFalse(calls)
        self.assertFalse(list((self.work / "cache").glob("batch-*.json")))
        self.assertEqual(read(self.work / "run-report.json")["reason"], "archive_changed")

    def test_quota_report(self):
        options, calls, _ = self.quota_job(2)
        with (patch.object(time, "sleep") as sleep, patch.object(pipeline, "OpenShotCLI") as editor,
              self.assertRaises(review.ReviewFailure) as error):
            trip.execute(self.work, **options)
        self.assertEqual(calls, ["a0001", "a0013"])
        sleep.assert_not_called()
        editor.assert_not_called()
        report = read(self.work / "run-report.json")
        self.assertEqual(report["counts"]["review_completed"], 1)
        self.assertEqual(len(list((self.work / "cache").glob("batch-*.json"))), 1)
        self.assertEqual(shlex.split(report["resume"])[:3], ["scripts/trip", "--resume", str(self.work)])
        self.assertEqual(str(error.exception), "codex_usage_limit")
        attempt = Path(report["attempt"])
        for row in [report, read(attempt / "review.json"), read(attempt / "job.json"),
                    trip._failure_summary(self.work, report)]:
            self.assertEqual((row["status"], row["reason"]), ("review_failed", "codex_usage_limit"))
            self.assertNotIn("provider-private", json.dumps(row))

    def test_resume_quota(self):
        options, calls, previews = self.quota_job(3)
        receipt = options["approval"]
        original = receipt.read_bytes()
        with self.assertRaisesRegex(review.ReviewFailure, "codex_usage_limit"):
            trip.execute(self.work, **options)
        self.assertEqual(calls, ["a0001", "a0013", "a0025"])
        slots = sorted((self.work / "cache").glob("batch-*.json"))
        self.assertEqual(len(slots), 2)
        pinned = [slot.read_bytes() for slot in slots]
        previews.write_text("")
        for changed in (review.ReviewApproval(1, "rejected").to_dict(),
                        dict(read(receipt), account_label="other-account")):
            receipt.write_text(json.dumps(changed))
            with self.assertRaises(review.ReviewFailure) as error:
                trip.execute(self.work, **options)
            self.assertEqual(error.exception.trip_report["reason"], "approval_required")
            self.assertEqual(len(calls), 3)
            self.assertEqual(previews.read_text(), "")
            self.assertEqual(pinned, [slot.read_bytes() for slot in slots])
        receipt.write_bytes(original)
        with patch.object(pipeline, "run_review") as invoke, self.assertRaises(review.ReviewFailure):
            trip.execute(self.work, review_home=options["review_home"], approval=receipt)
        invoke.assert_not_called()

        def select():
            with (patch.object(pipeline, "OpenShotCLI", side_effect=KeyboardInterrupt),
                  self.assertRaises(KeyboardInterrupt)):
                trip.execute(self.work, **options)
            result = read(self.work / "run-report.json")
            self.assertEqual(read(Path(result["attempt"]) / "review.json")["status"], "validated")
            return result["counts"]

        counts = select()
        self.assertEqual(calls[3:], ["a0025", "a0037", "a0049", "a0061"])
        self.assertEqual(len(previews.read_text().splitlines()), 48)
        self.assertEqual((counts["review_reused"], counts["review_completed"]), (2, 4))
        slots[0].write_bytes(pinned[1])
        # Exercise the lower-level batch cache without a completed selection.
        (self.work / "pending-cut.json").unlink(missing_ok=True)
        self.assertEqual(select()["review_reused"], 5)
        self.assertEqual(len(calls), 8)
        self.assertEqual(slots[0].read_bytes(), pinned[0])
        (self.work / "cache" / "review-context.json").unlink()
        with self.assertRaises(review.ReviewFailure):
            trip.execute(self.work, **options)
        self.assertEqual(len(calls), 8)

    def test_receipt_change_during_previews_or_isolation_prevents_send(self):
        options, calls, _ = self.quota_job(1)
        receipt = options["approval"]
        original = receipt.read_bytes()

        def change(*_):
            receipt.write_bytes(original + b" ")

        def preview(_, path, frame, out):
            change()
            out.write_bytes(b"\xff\xd8\xff\xda\x00\x02\x00\xff\xd9")

        for obj, name, callback in [(pipeline, "_write_preview", preview),
                                    (review, "probe_os_isolation", change)]:
            receipt.write_bytes(original)
            with patch.object(obj, name, side_effect=callback), self.assertRaises(review.ReviewFailure) as error:
                trip.execute(self.work, **options)
            self.assertEqual(error.exception.trip_report["reason"], "approval_required")
            self.assertEqual(calls, [])
            self.assertEqual(error.exception.trip_report["counts"]["review_completed"], 0)

    def test_review_cache_revalidates_positions_and_bounds(self):
        from dataclasses import replace
        from video_composer.archive import digest
        from video_composer.sampling import SamplingPolicy, generate_sample_schedule

        options, _, _ = self.quota_job(2)
        with self.assertRaises(review.ReviewFailure):
            trip.execute(self.work, **options)
        cache = TripCache(self.work)
        catalog = cache.index(self.src, "unused")
        samples = next(generate_sample_schedule(catalog, SamplingPolicy.dense()).batches())
        samples = tuple(replace(s, asset_id=f"a{n:04d}") for n, s in enumerate(samples, 73))
        request = pipeline.ComposeRequest(self.src, self.work, 60, review_mode="codex",
                                          review_approval=options["approval"], review_codex_home=options["review_home"],
                                          review_runner=options["review_runner"])
        cache.bind_review_context(request)
        slot = cache.batch_slot(request, review.DEFAULT_REVIEW_BRIEF, samples)
        self.assertEqual(cache.load_batch(slot, samples)[1][0].asset_id, "a0073")
        self.assertNotEqual(slot, cache.batch_slot(request, "skiing", samples))
        with patch("video_composer.archive.decoder_identity", return_value=["other"]):
            cache.bind_review_context(request)
            self.assertNotEqual(slot, cache.batch_slot(request, review.DEFAULT_REVIEW_BRIEF, samples))
        for index, end in [(True, 100), (-1, 100), (12, 100), (0, 33000), (0, 0)]:
            rows = [dict(index=index, evidence=dict(in_ms=0, out_ms=end))]
            slot.write_text(json.dumps(dict(items=rows, digest=digest([slot.name, rows]))))
            self.assertIsNone(cache.load_batch(slot, samples))
        self.assertEqual(cache.counts["review_reused"], 1)

    def test_interrupted_review_reuses_only_validated_batches(self):
        self.work.mkdir()
        cache = TripCache(self.work)
        with patch.object(pipeline, "_probe_video", side_effect=fake_probe):
            catalog = cache.index(self.src, "unused")
        root = self.work.parent
        home, receipt = root / "home", root / "approval.json"
        home.mkdir()
        review.write_review_approval(
            receipt,
            review.ReviewApproval(
                1,
                "approved",
                "synthetic",
                "synthetic",
                "2000-01-03T00:00:00Z",
                home,
                "codex 9.9",
                review.isolation_profile_digest(),
                True,
            ),
        )
        calls = []

        def reply(batch, *_, **kw):
            first = batch.assets[0]
            calls.append(first.asset_id)
            if len(calls) == 3:
                raise review.ReviewFailure("simulated outage")
            return review.validate_evidence(
                {
                    "items": [
                        dict(
                            asset_id=first.asset_id,
                            in_ms=0,
                            out_ms=8000 if first.source_frame == 720 else 12000,
                        )
                    ]
                },
                batch.assets,
            )

        def run(n):
            attempt = self.work / f"attempt-{n}"
            attempt.mkdir()
            req = pipeline.ComposeRequest(
                self.src,
                attempt,
                60,
                review_mode="codex",
                review_codex_home=home,
                review_approval=receipt,
                review_runner=lambda *a, **k: self.fail("unexpected process"),
            )
            return pipeline._review_cut_list(req, self.src, attempt, 1800, catalog=catalog, archive=cache)

        previews = root / "previews"

        def preview(_, path, frame, out):
            with previews.open("a") as log:
                print(path, frame, file=log)
            out.write_bytes(b"synthetic")

        with (
            patch.object(pipeline, "run_review", side_effect=reply),
            patch.object(pipeline, "_write_preview", side_effect=preview),
        ):
            with self.assertRaises(review.ReviewFailure):
                run(1)
            self.assertEqual(cache.counts["review_completed"], 2)
            previews.write_text("")
            result = run(2)
            self.assertEqual(result.status, "selected")
            self.assertEqual(cache.counts["review_reused"], 2)
            self.assertEqual(len(previews.read_text().splitlines()), 48)
            self.assertEqual(calls, ["a0001", "a0013", "a0025", "a0025", "a0037", "a0049", "a0061"])
            list(cache.cache.glob("batch-*.json"))[0].write_text("{")
            self.assertEqual(run(3).status, "selected")
            self.assertEqual(len(calls), 8)

    def _large_source(self, path, seconds, audio):
        path.parent.mkdir(parents=True, exist_ok=True)
        picture = f"testsrc2=s=1280x720:r=30:d={seconds}"
        args = [DEFAULT_FFMPEG, "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                picture if audio else picture + ",hflip"]
        if audio:
            args += ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:d={seconds}",
                     "-ac", "2", "-c:a", "pcm_s16le"]
        subprocess.run([*args, "-c:v", "rawvideo", "-pix_fmt", "uyvy422", str(path)],
                       check=True, timeout=120)
        subprocess.run([
            DEFAULT_FFMPEG, "-v", "error", "-nostdin", "-xerror", "-i", str(path),
            "-map", "0", "-f", "null", "-",
        ], check=True, timeout=120)
        decoded = subprocess.check_output([
            DEFAULT_FFPROBE, "-v", "error", "-count_frames", "-select_streams", "V:0",
            "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", str(path),
        ], timeout=120)
        self.assertEqual(int(decoded), seconds * 30)
        return hash_file(path)

    @unittest.skipUnless(os.environ.get("VC_NATIVE") == os.environ.get("VC_LARGE") == "1",
                         "requires VC_NATIVE=1 and VC_LARGE=1")
    def test_large_unattended_export(self):
        repo = Path(__file__).resolve().parents[1]
        root = self.work.parent
        self.assertNotIn(repo, root.parents)
        self.assertGreaterEqual(shutil.disk_usage(root).free, 8_000_000_000,
                                "Need 8 GB free for three raw movies, trial import and export")
        env = dict(PATH=os.defpath, HOME=str(root), TMPDIR=str(root), VC_OPENSHOT=DEFAULT_OPENSHOT,
                   VC_FFMPEG=DEFAULT_FFMPEG, VC_FFPROBE=DEFAULT_FFPROBE)
        for key in ("VC_OPENSHOT", "VC_FFMPEG", "VC_FFPROBE"):
            tool = Path(env[key])
            self.assertTrue(tool.is_absolute() and tool.is_file() and os.access(tool, os.X_OK),
                            f"Set {key} to an absolute executable path")

        def run(*args):
            result = subprocess.run(args, cwd=repo, env=env, stdin=subprocess.DEVNULL,
                                    timeout=1200, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = read(self.work / "run-report.json")
            self.assertEqual(json.loads(result.stdout), report)
            self.assertEqual(report["status"], "verified")
            self.assertFalse(report["unverified_export"])
            self.assertEqual(report["actual_frames"], 1800)
            commands = [shlex.split(line) for line in result.stderr.splitlines() if line.startswith("open ")]
            self.assertEqual(commands, [["open", report["mp4_path"]],
                                        ["open", "-na", "OpenShot Video Editor", "--args", report["osp_path"]]])
            return report

        sample = root / "sample.mov"
        self._large_source(sample, 1, True)
        OpenShotCLI(DEFAULT_OPENSHOT).create_project([
            dict(source_path=str(sample), source_start_frame=0, source_end_frame=30, timeline_start_frame=0),
        ], root / "sample.osp")

        archive = root / "archive"
        first, second = archive / "day-1/a/clip.mov", archive / "day-2/b/clip.mov"
        originals = {first: self._large_source(first, 40, True), second: self._large_source(second, 40, False)}
        self.assertEqual(len(set(originals.values())), 2)
        unique_bytes = sum(path.stat().st_size for path in originals)
        self.assertGreaterEqual(unique_bytes, 3_000_000_000)
        for path in originals:
            self.assertGreaterEqual(path.stat().st_blocks * 512, path.stat().st_size)
        copy, broken = archive / "extra/duplicate.mov", archive / "bad.mov"
        copy.parent.mkdir()
        shutil.copyfile(first, copy)
        broken.write_bytes(b"broken")
        baseline = {**originals, copy: originals[first], broken: hash_file(broken)}

        report = run("scripts/trip", "--source", str(archive), "--work", str(self.work),
                     "--seconds", "60", "--group", "all")
        self.assertFalse(report["reused_export"])
        index = read(self.work / "index.json")
        self.assertTrue(index["inventory_complete"])
        self.assertEqual(index["files"], report["files"])
        rows = {Path(row["path"]): row for row in index["files"]}
        self.assertEqual(set(rows), set(baseline))
        self.assertEqual({p: r["sha256"] for p, r in rows.items() if r["status"] == "indexed"}, originals)
        self.assertEqual(rows[copy]["reason"], "duplicate_of " + str(first))
        self.assertIn("Cannot read source video", rows[broken]["reason"])
        self.assertEqual(report["counts"]["duplicates"], 1)
        self.assertEqual(report["counts"]["skipped"], 1)

        attempt = Path(report["attempt"])
        self.assertEqual(list(self.work.glob("attempt-*")), [attempt])
        pointer = read(self.work / "verified-export.json")
        for key in ("attempt", "input_digest", "catalog_digest"):
            self.assertEqual(pointer[key], report[key])
        project, movie = Path(report["osp_path"]), Path(report["mp4_path"])
        self.assertEqual((project, movie), (attempt / "first-film.osp", attempt / "first-film.mp4"))
        pair = {path: hash_file(path) for path in (project, movie)}
        cut = CutList.from_dict(read(attempt / "cut-list.json"))
        reopened = verify_project(OpenShotCLI(DEFAULT_OPENSHOT), project, cut)
        self.assertEqual({Path(scene["source_path"]) for scene in reopened}, set(originals))
        measured = verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, movie, cut)
        self.assertEqual((measured["actual_frames"], measured["audio_channels"]), (1800, 2))
        self.assertTrue(measured["silence_intervals"])
        self.assertTrue(measured["audio_checks"])
        for check in measured["audio_checks"]:
            self.assertEqual(len(check["output_db"]), 2)
            self.assertGreater(min(check["output_db"].values()), -45)
        self.assertEqual({Path(row["path"]): row["sha256"] for row in verify_source_integrity(cut)}, originals)
        verify_freshness(project, movie, read(attempt / "report.json"))

        resume = shlex.split(report["resume"])
        self.assertEqual(resume, ["scripts/trip", "--resume", str(self.work)])
        reused = run(*resume)
        self.assertTrue(reused["reused_export"])
        self.assertEqual(reused["counts"]["probes_reused"], 3)
        self.assertEqual(reused["counts"]["screen_completed"], 0)
        self.assertEqual(read(self.work / "verified-export.json"), pointer)
        self.assertEqual(list(self.work.glob("attempt-*")), [attempt])
        for key in ("attempt", "osp_path", "mp4_path"):
            self.assertEqual(reused[key], report[key])
        self.assertEqual({p: hash_file(p) for p in archive.rglob("*") if p.is_file()}, baseline)
        self.assertEqual({p: hash_file(p) for p in pair}, pair)
        print(f"Unique bytes {unique_bytes}, reopened clips {len(reopened)}, "
              f"frames {measured['actual_frames']}, stereo dB {measured['audio_rms_db']}, "
              f"silence {measured['silence_intervals']}, processing seconds {report['processing_seconds']}, "
              f"resume seconds {reused['processing_seconds']}, counts {report['counts']} -> {reused['counts']}")

    @unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires VC_NATIVE=1")
    def test_native_same_name_landscape_and_portrait(self):
        for path, rate, color in ((self.a, 24, "red"), (self.b, 60, "blue")):
            path.unlink()
            if path == self.a:
                create_media(
                    DEFAULT_FFMPEG, path, with_audio=True, duration_seconds=32, rate=rate, color=color
                )
            else:
                subprocess.run(
                    [
                        DEFAULT_FFMPEG,
                        "-v",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        "color=c=blue:s=180x320:r=60:d=34",
                        "-c:v",
                        "libx264",
                        "-preset",
                        "ultrafast",
                        str(path),
                    ],
                    check=True,
                )
        with contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                trip.main(["--source", str(self.src), "--work", str(self.work), "--setup-seconds", "3"]),
                0,
                err.getvalue(),
            )
            self.assertEqual(trip.main(["--resume", str(self.work), "--index-only"]), 0, err.getvalue())
            self.assertEqual(trip.main(["--resume", str(self.work)]), 0, err.getvalue())
        report = read(self.work / "run-report.json")
        self.assertTrue(report["reused_export"])
        self.assertEqual(report["setup_seconds"], 3)
        self.assertEqual(report["counts"]["probes_reused"], 2)
        for seconds in (10, 45):
            frame = subprocess.check_output(
                [
                    DEFAULT_FFMPEG,
                    "-v",
                    "error",
                    "-ss",
                    str(seconds),
                    "-i",
                    report["mp4_path"],
                    "-frames:v",
                    "1",
                    "-f",
                    "rawvideo",
                    "-pix_fmt",
                    "rgb24",
                    "-",
                ]
            )
            self.assertEqual(len(frame), 1280 * 720 * 3)
            line = frame[360 * 1280 * 3 : 361 * 1280 * 3]
            if seconds == 10:
                self.assertGreater(min(line[::3]), 200)
            else:
                self.assertAlmostEqual(sum(b > 200 for b in line[2::3]), 720 * 180 / 320, delta=4)
                self.assertLess(max(line[: 400 * 3]), 20)
                self.assertLess(max(line[880 * 3 :]), 20)
