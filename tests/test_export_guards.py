"""Regression tests for the phase-one review findings."""

import contextlib
from fractions import Fraction
import io
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fixtures import create_media
from video_composer import cli, pipeline, verify
from video_composer.model import CutList, Scene, Source, validate_cut_list
from video_composer.openshot_cli import OpenShotCLI
from video_composer.preflight import DEFAULT_FFMPEG, DEFAULT_FFPROBE


def _audio_case(path: Path, audio_filter: str = "anull", *, quiet=None, leak=None, rate=48000) -> Path:
    """Keep all 1800 video frames regardless of the audio timestamps."""
    if quiet is not None:
        left, right = quiet
        mute = f"if(between(n,{left * 1600},{right * 1600 - 1}),0,val(0))"
        channels = "|".join("val(0)" if leak == i else mute for i in (1, 2))
        audio_filter = f"atrim=end_sample=2880000,aeval='{channels}':c=stereo"
    subprocess.run([
        DEFAULT_FFMPEG, "-v", "error", "-nostdin", "-f", "lavfi", "-i", "color=green:s=128x72:r=30:d=60",
        "-f", "lavfi", "-i", "sine=f=440:r=48000:d=60", "-af", audio_filter,
        "-ac", "2", "-ar", str(rate), "-c:a", "aac", "-c:v", "libx264", "-preset", "ultrafast", str(path),
    ], check=True, timeout=30)
    return path


def _picture_case(path: Path, rate=30, *, picture=None, seconds=60) -> Path:
    """Encode a synthetic source or a movie with an independent stereo clock."""
    command = [DEFAULT_FFMPEG, "-v", "error", "-nostdin", "-copyts", "-f", "lavfi", "-i",
               picture or f"color=red:s=160x90:r={rate}:d={1800 // rate}"]
    if seconds:
        command += ["-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo:d={seconds}", "-c:a", "aac"]
    subprocess.run(command + ["-c:v", "libx264", "-preset", "ultrafast", "-fps_mode", "passthrough",
                              str(path)], check=True, timeout=30)
    return path


def _snapshot(path: Path, has_audio: bool) -> Source:
    stat = path.stat()
    return Source(path, stat.st_size, stat.st_mtime_ns, 1800, has_audio, verify.hash_file(path))


class ExportGuardsTest(unittest.TestCase):
    def test_running_checkpoint_failure_checks_exact_writer_before_shutdown(self):
        from video_composer.openshot_cli import UnconfirmedExport
        from video_composer.recovery import SourceGuard

        for state in ("running", "cancelled"):
            with self.subTest(state=state), TemporaryDirectory() as temp:
                root = Path(temp)
                adapter = OpenShotCLI("/bin/echo")
                adapter.guard = SourceGuard(root, root.parent / "work")
                checkpoints = []

                def checkpoint(session, job, status):
                    checkpoints.append((session, job, status))
                    if status == "running":
                        raise OSError("checkpoint unavailable")

                adapter.export_checkpoint = checkpoint
                responses = [{"session_id": "session"}, {"job_id": "job"},
                             {"job_id": "job", "state": state}, {}]
                error = UnconfirmedExport if state == "running" else OSError
                with (patch.object(adapter.guard, "check_root"),
                      patch.object(adapter, "call", side_effect=responses) as command,
                      self.assertRaises(error)):
                    adapter.reopen_and_export(root / "project.osp", root / "movie.mp4", 1800)
                calls = command.call_args_list
                self.assertEqual([call.args[:2] for call in calls],
                                 [("session", "start"), ("export", "start"), ("export", "status")]
                                 + ([("session", "stop")] if state == "cancelled" else []))
                self.assertEqual((calls[2].kwargs["session_id"], calls[2].args[2]), ("session", "job"))
                if state == "cancelled":
                    self.assertEqual(checkpoints[-1], ("session", "job", "cancelled"))

    def test_unknown_start_is_not_resubmitted(self):
        from video_composer.openshot_cli import UnconfirmedExport
        from video_composer.recovery import SourceGuard
        with TemporaryDirectory() as temp:
            root = Path(temp)
            adapter = OpenShotCLI("/bin/echo")
            adapter.guard = SourceGuard(root, root.parent / "work")
            calls = []
            adapter.export_checkpoint = lambda *args: calls.append(args)
            with (patch.object(adapter.guard, "check_root"), patch.object(adapter, "call",
                  side_effect=RuntimeError("lost reply")) as command, self.assertRaises(UnconfirmedExport)):
                adapter._export("session", root / "movie.mp4", 1800)
            self.assertEqual(calls, [("session", None, "starting")])
            command.assert_called_once()
            with patch.object(adapter, "call") as command, self.assertRaises(UnconfirmedExport):
                adapter.confirm_stopped("session", None)
            command.assert_not_called()

    @unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires VC_NATIVE=1")
    def test_trim_on_microsecond_clock(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            source = root / "edge.mp4"
            subprocess.run([
                DEFAULT_FFMPEG, "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                "color=red:s=160x90:r=30:d=65,drawbox=color=blue:t=fill:enable='gte(n,123)'",
                "-c:v", "libx264", "-preset", "ultrafast", "-video_track_timescale", "1000000", str(source),
            ], check=True, timeout=30)
            stat = source.stat()
            snapshot = Source(source, stat.st_size, stat.st_mtime_ns, 1950, False, verify.hash_file(source))
            cut = CutList(1, 30, 1800, (Scene(str(source), 123, 1923, 0, 1800, False),), (snapshot,))
            validate_cut_list(cut)
            for start in (123, 122):
                with self.subTest(start=start):
                    movie = root / f"trim-{start}.mp4"
                    subprocess.run([
                        DEFAULT_FFMPEG, "-v", "error", "-nostdin", "-i", str(source),
                        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=60",
                        "-vf", f"trim=start_frame={start}:end_frame={start + 1800},setpts=PTS-STARTPTS",
                        "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(movie),
                    ], check=True, timeout=30)
                    if start == 123:
                        try:
                            report = verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, movie, cut)
                        except verify.VerificationError as error:
                            self.fail(f"Correct trim rejected: {error}")
                        self.assertEqual(1800, report["actual_frames"])
                    else:
                        with self.assertRaisesRegex(verify.VerificationError, "Scene image mismatch at frame 0"):
                            verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, movie, cut)

    @unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires VC_NATIVE=1")
    def test_trim_on_coarse_source_clocks(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            for ext, rate, start, edge, first_blue in (("avi", 24, 126, 101, 1), ("mkv", 60, 125, 250, 0)):
                with self.subTest(ext=ext):
                    # At 4.2s the AVI still displays frame 100. The MKV stores
                    # the presentation time 125/30s rounded to 4167 ms.
                    pattern = "color=red:s=160x90:r={}:d={},drawbox=color=blue:t=fill:enable='gte(n,{})'"
                    source = _picture_case(root / f"source.{ext}", seconds=None, picture=pattern.format(rate, 6, edge))
                    movie = _picture_case(root / f"{ext}.mp4", seconds=1, picture=pattern.format(30, 1, first_blue))
                    cut = CutList(1, 30, 30, (Scene(str(source), start, start + 30, 0, 30, False),), ())
                    report = verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, movie, cut)
                    self.assertEqual(30, report["actual_frames"])

    @unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires VC_NATIVE=1")
    def test_scene_image_matches_source(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            red, blue = (create_media(DEFAULT_FFMPEG, root / f"{color}.mp4", with_audio=False,
                                     duration_seconds=30, color=color) for color in ("red", "blue"))
            cut = CutList(1, 30, 1800, (Scene(str(red), 0, 900, 0, 900, False),
                                       Scene(str(blue), 0, 900, 900, 1800, False)), ())
            base = "color=red:s=160x90:r=30:d=60"
            overlay = ",drawbox=color=blue:t=fill:enable="
            joined = base + overlay + "'gte(n,900)'"
            good = _picture_case(root / "joined.mp4", picture=joined)
            self.assertEqual(1800, verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, good, cut)["actual_frames"])
            for name, picture, frame in (
                ("missing", base, 900),
                ("reversed", base + overlay + "'lt(n,900)'", 0),
                ("flash", joined + ",drawbox=color=white:t=fill:enable='eq(n,1350)'", 1350),
                ("chroma", joined + ",drawbox=color=0x008200:t=fill:enable='eq(n,450)'", 450),
                ("late", base + overlay + "'gt(n,900)'", 900),
                ("early", base + overlay + "'gte(n,899)'", 899),
            ):
                with self.subTest(name=name):
                    movie = _picture_case(root / f"{name}.mp4", picture=picture)
                    with self.assertRaisesRegex(verify.VerificationError, f"Scene image.*frame {frame}\\b"):
                        verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, movie, cut)

    @unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires VC_NATIVE=1")
    def test_local_scene_detail(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            gray = "color=gray:s=160x90:r=30:d="
            box = ",drawbox=x=65:y=33:w=30:h=24:color=red:t=fill"
            plain = _picture_case(root / "plain.mp4", picture=gray + "30", seconds=None)
            detail = _picture_case(root / "detail.mp4", picture=gray + "30" + box, seconds=None)
            cut = CutList(1, 30, 1800, (Scene(str(plain), 0, 900, 0, 900, False),
                                       Scene(str(detail), 0, 900, 900, 1800, False)), ())
            joined = gray + "60" + box + ":enable="
            good = _picture_case(root / "joined.mp4", picture=joined + "'gte(n,900)'")
            self.assertEqual(1800, verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, good, cut)["actual_frames"])
            for frame, picture in ((900, gray + "60"), (1350, joined + "'gte(n,900)*not(eq(n,1350))'")):
                with self.subTest(frame=frame):
                    movie = _picture_case(root / f"lost-{frame}.mp4", picture=picture)
                    with self.assertRaisesRegex(verify.VerificationError, rf"Scene image.*frame {frame}\b"):
                        verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, movie, cut)

    @unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires VC_NATIVE=1")
    def test_close_color_cut(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            dark = "color=0x707070:s=160x90:r=30:d="
            light = "color=0x808080:s=160x90:r=30:d="
            first = _picture_case(root / "dark.mp4", picture=dark + "30", seconds=None)
            second = _picture_case(root / "light.mp4", picture=light + "30", seconds=None)
            colors = [subprocess.check_output([
                DEFAULT_FFMPEG, "-v", "error", "-nostdin", "-i", str(path), "-frames:v", "1",
                "-vf", "scale=1:1", "-pix_fmt", "rgb24", "-f", "rawvideo", "-",
            ], timeout=30) for path in (first, second)]
            self.assertEqual([3, 3], list(map(len, colors)))
            self.assertTrue(all(12 <= b - a <= 20 for a, b in zip(*colors)))
            for transition, right, error in ((900, second, None), (1800, first, None),
                                             (1800, second, 900), (0, second, 899),
                                             (899, second, 899), (901, second, 900)):
                with self.subTest(transition=transition, right=right):
                    cut = CutList(1, 30, 1800, (Scene(str(first), 0, 900, 0, 900, False),
                                               Scene(str(right), 0, 900, 900, 1800, False)), ())
                    picture = dark + f"60,drawbox=color=0x808080:t=fill:enable='gte(n,{transition})'"
                    movie = _picture_case(root / f"cut-{transition}-{right.stem}.mp4", picture=picture)
                    if error is None:
                        self.assertEqual(1800, verify.verify_movie(
                            DEFAULT_FFMPEG, DEFAULT_FFPROBE, movie, cut)["actual_frames"])
                    else:
                        with self.assertRaisesRegex(verify.VerificationError, rf"Scene image.*frame {error}\b"):
                            verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, movie, cut)

    @unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires VC_NATIVE=1")
    def test_internal_frame_candidates(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            red = "color=red:s=160x90:r="
            blue = ",drawbox=color=blue:t=fill:enable='gte(n,{})'"
            green = ",drawbox=color=green:t=fill:enable='gte(n,{})'"
            first = _picture_case(root / "change.mp4", seconds=None,
                                  picture=red + "24:d=2" + blue.format(13) + ",trim=end_frame=26")
            second = _picture_case(root / "green.mp4", seconds=None, picture="color=green:s=160x90:r=30:d=60")

            def check(name, source, change, cut_at, *, length=32, extra="", error=None):
                cut = CutList(1, 30, 1800, (Scene(str(source), 0, length, 0, length, False),
                                           Scene(str(second), 0, 1800 - length, length, 1800, False)), ())
                picture = red + "30:d=60" + blue.format(change) + green.format(cut_at) + extra
                movie = _picture_case(root / f"{name}.mp4", picture=picture)
                with self.subTest(name=name):
                    if error is None:
                        self.assertEqual(1800, verify.verify_movie(
                            DEFAULT_FFMPEG, DEFAULT_FFPROBE, movie, cut)["actual_frames"])
                    else:
                        with self.assertRaisesRegex(verify.VerificationError, rf"Scene image.*frame {error}\b"):
                            verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, movie, cut)

            check("left", first, 17, 32)
            check("right", first, 16, 32)
            check("alien", first, 16, 32, extra=",drawbox=color=green:t=fill:enable='eq(n,16)'", error=16)
            check("early", first, 17, 31, error=31)
            check("late", first, 17, 33, error=32)
            check("exact", first, 15, 30, length=30, error=15)
            # Two neighboring samples alone do not establish a 24 fps clock.
            for name, pattern in (("vfr", "24:d=2" + blue.format(13) + ",select='not(eq(n,10))'"),
                                  ("other", "25:d=2" + blue.format(14))):
                source = _picture_case(root / f"source-{name}.mp4", seconds=None, picture=red + pattern)
                check(name, source, 16, 32, error=16)
            offset = _picture_case(root / "offset.mkv", seconds=None,
                                   picture=red + "24:d=2" + blue.format(13) + ",setpts=PTS+2/TB")
            check("offset", offset, 16, 32)

    @unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires VC_NATIVE=1")
    def test_trimmed_windows_and_portrait(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            pattern = ("color=red:s=90x160:r=60:d=4,"
                       "drawbox=color=blue:t=fill:enable='between(n,60,119)',"
                       "drawbox=color=green:t=fill:enable='gte(n,180)',setpts=PTS+2/TB")
            source = _picture_case(root / "source.mp4", picture=pattern, seconds=None)
            clock = subprocess.check_output([
                DEFAULT_FFPROBE, "-v", "error", "-select_streams", "V:0", "-show_entries",
                "stream=start_time", "-of", "json", str(source),
            ], timeout=30)
            self.assertEqual(2, float(json.loads(clock)["streams"][0]["start_time"]))
            cut = CutList(1, 30, 60, (Scene(str(source), 30, 60, 0, 30, False),
                                     Scene(str(source), 90, 120, 30, 60, False)), ())
            portrait = ("color=blue:s=90x160:r=30:d=2,drawbox=color=green:t=fill:enable='gte(n,30)',"
                        "scale=90:162,setsar=1,pad=288:162:(ow-iw)/2:(oh-ih)/2")
            movie = _picture_case(root / "portrait.mp4", picture=portrait, seconds=2)
            self.assertEqual(60, verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, movie, cut)["actual_frames"])
            missing = CutList(1, 30, 60, (Scene(str(source), 150, 210, 0, 60, False),), ())
            with self.assertRaisesRegex(verify.VerificationError, "Scene image.*frame 0"):
                verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, movie, missing)

    @unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires VC_NATIVE=1")
    def test_many_cut_positions_in_one_pass(self):
        with TemporaryDirectory() as temp:
            movie = _picture_case(Path(temp) / "many.mp4")
            positions = list(range(0, 1800, 3))
            samples = verify._picture_sample(DEFAULT_FFMPEG, movie, (64, 36), positions)
            self.assertEqual(len(positions), len(samples))

    @unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires VC_NATIVE=1")
    def test_spatial_swap_preserves_average_color(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            base = "color=blue:s=160x90:r=30:d=1,drawbox=color=red:w=80:t=fill:x="
            source = _picture_case(root / "left.mp4", picture=base + "0", seconds=None)
            movie = _picture_case(root / "right.mp4", picture=base + "80", seconds=1)
            cut = CutList(1, 30, 30, (Scene(str(source), 0, 30, 0, 30, False),), ())
            with self.assertRaisesRegex(verify.VerificationError, "Scene image.*frame 0"):
                verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, movie, cut)

    @unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires VC_NATIVE=1")
    def test_similar_neighbors_and_last_source_frame(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            movie = _picture_case(root / "square.mp4", picture="color=red:s=80x80:r=30:d=2", seconds=2)
            for index, (rate, extra) in enumerate((("24", ""), ("30000/1001", ""),
                                                    ("60", ",select='not(eq(mod(n,5),3))'"))):
                with self.subTest(rate=rate):
                    source = _picture_case(root / f"red-{index}.mp4", seconds=None,
                                           picture=f"color=red:s=80x80:r={rate}:d=2{extra}")
                    scenes = tuple(Scene(str(source), n, n + 30, n, n + 30, False) for n in (0, 30))
                    report = verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, movie, CutList(1, 30, 60, scenes, ()))
                    self.assertEqual(60, report["actual_frames"])

    def test_clock_checks_absolute_positions_and_final_duration(self):
        cut = CutList(1, 30, 4, (), ())
        stream = {"time_base": "1/3000", "start_pts": 0, "duration_ts": 400}

        def check(times, duration=None, metadata=stream):
            frames = [{"pts": t} for t in times]
            if duration is not None:
                frames[-1]["pkt_duration"] = duration
            result = subprocess.CompletedProcess([], 0, json.dumps({"frames": frames}), "")
            with patch.object(subprocess, "run", return_value=result):
                return verify._verify_video_clock(DEFAULT_FFPROBE, Path("clock.mp4"), cut, metadata)

        grid = [0, 100, 200, 300]
        self.assertEqual(Fraction(4, 30), check(grid))
        self.assertEqual(Fraction(401, 3000), check([0, 101, 200, 300], 101))
        for times, duration in (([100, 200, 300, 400], 100), ([0, 100, 300, 300], 100),
                                ([0, 101, 202, 303], 97), (grid, 200), (grid[:-1], 200)):
            with self.subTest(times=times), self.assertRaisesRegex(verify.VerificationError, "Video clock"):
                check(times, duration)
        with self.assertRaisesRegex(verify.VerificationError, "Video clock"):
            check(grid, metadata={"time_base": "1/3000"})

    @unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires VC_NATIVE=1")
    def test_movie_clock(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            source = create_media(DEFAULT_FFMPEG, root / "red.mp4", with_audio=False,
                                  duration_seconds=60, color="red")
            cut = CutList(1, 30, 1800, (Scene(str(source), 0, 1800, 0, 1800, False),),
                          (_snapshot(source, False),))
            validate_cut_list(cut)
            for rate in (30, 24):
                movie = _picture_case(root / f"film-{rate}.mp4", rate)
                probe = subprocess.run([
                    DEFAULT_FFPROBE, "-v", "error", "-count_frames", "-show_streams", "-of", "json", str(movie),
                ], check=True, capture_output=True, text=True, timeout=30)
                video, audio = json.loads(probe.stdout)["streams"]
                self.assertEqual(1800, int(video["nb_read_frames"]))
                self.assertEqual(rate, Fraction(video["avg_frame_rate"]))
                self.assertEqual(Fraction(1800, rate), Fraction(video["time_base"]) * int(video["duration_ts"]))
                self.assertAlmostEqual(60, float(audio["duration"]), delta=1024 / 48000)
                verify._verify_audio_coverage(DEFAULT_FFPROBE, movie, cut, audio)
                if rate == 24:
                    with self.assertRaisesRegex(verify.VerificationError, "Video clock"):
                        verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, movie, cut)
                else:
                    report = verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, movie, cut)
                    self.assertEqual(1800, report["actual_frames"])

    @unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires VC_NATIVE=1")
    def test_one_frame_silence(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            tone = _audio_case(root / "tone.mp4")
            silent = create_media(DEFAULT_FFMPEG, root / "silent.mp4", with_audio=False,
                                  duration_seconds=60, color="green")
            sources = (_snapshot(tone, True), _snapshot(silent, False))
            for left, right, leak in ((1799, 1800, 1), (900, 901, 2), (1798, 1800, 1)):
                scenes = [Scene(str(tone), 0, left, 0, left, True),
                          Scene(str(silent), 0, right - left, left, right, False)]
                if right < 1800:
                    scenes.append(Scene(str(tone), right, 1800, right, 1800, True))
                cut = CutList(1, 30, 1800, tuple(scenes), sources)
                validate_cut_list(cut)
                with self.subTest(start=left, silent=True):
                    movie = _audio_case(root / f"quiet-{left}.mp4", quiet=(left, right))
                    try:
                        report = verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, movie, cut)
                    except verify.VerificationError as error:
                        self.fail(f"Valid silence rejected: {error}")
                    matching = [window for window in report["silence_intervals"]
                                if abs(window["start_seconds"] - left / 30) < 0.005
                                and abs(window["end_seconds"] - right / 30) < 0.005]
                    self.assertEqual(1, len(matching), report["silence_intervals"])
                with self.subTest(start=left, leaking_channel=leak):
                    movie = _audio_case(root / f"leak-{left}.mp4", quiet=(left, right), leak=leak)
                    with self.assertRaisesRegex(verify.VerificationError, "silent interval"):
                        verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, movie, cut)

    @unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires VC_NATIVE=1")
    def test_truncated_audio_coverage(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            original = _audio_case(root / "tone.mp4")
            cut = CutList(1, 30, 1800, (Scene(str(original), 0, 1800, 0, 1800, True),),
                          (_snapshot(original, True),))
            validate_cut_list(cut)
            full = _audio_case(root / "full.mp4")
            short = _audio_case(root / "short.mp4", "atrim=end_sample=48000")
            for movie, seconds in ((full, 60), (short, 1)):
                probe = subprocess.run([
                    DEFAULT_FFPROBE, "-v", "error", "-count_frames", "-show_streams", "-of", "json", str(movie),
                ], check=True, capture_output=True, text=True, timeout=30)
                video, audio = json.loads(probe.stdout)["streams"]
                self.assertEqual(1800, int(video["nb_read_frames"]))
                self.assertEqual(60, float(video["duration"]))
                self.assertAlmostEqual(seconds, float(audio["duration"]), delta=1024 / 48000)
            reference = verify._channel_rms(DEFAULT_FFMPEG, original, 0, 1)
            measured = verify._channel_rms(DEFAULT_FFMPEG, short, 0, 1)
            for channel in ("1", "2"):
                self.assertAlmostEqual(reference[channel], measured[channel], delta=1)
            report = verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, full, cut)
            self.assertEqual({"1", "2"}, set(report["audio_rms_db"]))
            for movie in (
                short,
                _audio_case(root / "late.mp4", "atrim=start_sample=4800"),
                _audio_case(root / "gap.mp4", "aselect='not(between(t,30,30.1))'"),
            ):
                with self.subTest(movie=movie.name), self.assertRaisesRegex(
                    verify.VerificationError, r"Audio coverage.*frame \d+"
                ):
                    verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, movie, cut)

    @unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires VC_NATIVE=1")
    def test_padded_audio(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            tone = _audio_case(root / "tone.mp4")
            movie = _audio_case(root / "padded.mp4", "atrim=end_sample=48000,apad=whole_len=2880000")

            def plan(source):
                return CutList(1, 30, 1800, (Scene(str(source), 0, 1800, 0, 1800, True),),
                               (_snapshot(source, True),))

            cut = plan(tone)
            probe = subprocess.check_output([
                DEFAULT_FFPROBE, "-v", "error", "-count_frames", "-show_streams", "-of", "json", str(movie),
            ], timeout=30)
            video, audio = json.loads(probe)["streams"]
            self.assertEqual(1800, int(video["nb_read_frames"]))
            self.assertEqual(("aac", "stereo", "48000"), (audio["codec_name"], audio["channel_layout"],
                                                        audio["sample_rate"]))
            self.assertAlmostEqual(60, float(audio["duration"]), delta=1024 / 48000)
            verify._verify_audio_coverage(DEFAULT_FFPROBE, movie, cut, audio)
            original = verify._channel_rms(DEFAULT_FFMPEG, tone, 0, 60)
            rendered = verify._channel_rms(DEFAULT_FFMPEG, movie, 0, 60)
            for channel in ("1", "2"):
                self.assertAlmostEqual(17.84, original[channel] - rendered[channel], delta=0.2)
            with self.subTest(padded=True), self.assertRaisesRegex(
                verify.VerificationError, r"Lost audio in channel 1 at frame 30\b"
            ):
                verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, movie, cut)
            natural = _audio_case(root / "natural.mp4", quiet=(30, 1800), rate=44100)
            for output, source in ((movie, natural), (_audio_case(root / "full.mp4"), tone)):
                report = verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, output, plan(source))
                self.assertEqual(1800, report["actual_frames"])

    @unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires VC_NATIVE=1")
    def test_channel_pauses_with_trim(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            tone = _audio_case(root / "tone.mp4")
            for channel in (1, 2):
                movie = _audio_case(root / f"film-{channel}.mp4", quiet=(600, 1200), leak=3 - channel)
                natural = _audio_case(root / f"source-{channel}.mp4", quiet=(750, 1350),
                                      leak=3 - channel, rate=44100)
                # [600, 900) maps to [750, 1050). The same pause continues
                # after the join, so both halves must be checked separately.
                for start, second, lost in ((300, natural, None), (150, natural, 600), (300, tone, 900)):
                    scenes = (Scene(str(tone), 0, 150, 0, 150, True),
                              Scene(str(natural), start, start + 750, 150, 900, True),
                              Scene(str(second), 1050, 1800, 900, 1650, True),
                              Scene(str(tone), 150, 300, 1650, 1800, True))
                    cut = CutList(1, 30, 1800, scenes, (_snapshot(tone, True), _snapshot(natural, True)))
                    validate_cut_list(cut)
                    with self.subTest(channel=channel, lost=lost):
                        if lost is None:
                            report = verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, movie, cut)
                            self.assertEqual([], report["silence_intervals"])
                        else:
                            with self.assertRaisesRegex(verify.VerificationError,
                                                        rf"Lost audio in channel {channel} at frame {lost}\b"):
                                verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, movie, cut)

    @unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires VC_NATIVE=1")
    def test_audio_ends_before_source_video(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            for seconds in (1, 59):
                trim = f"atrim=end_sample={seconds * 48000}"
                source = _audio_case(root / f"short-{seconds}.mp4", trim)
                movie = _audio_case(root / f"film-{seconds}.mp4", trim + ",apad=whole_len=2880000")
                scene = Scene(str(source), 0, 1800, 0, 1800, True)
                cut = CutList(1, 30, 1800, (scene,), (_snapshot(source, True),))
                with self.subTest(seconds=seconds):
                    report = verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, movie, cut)
                    self.assertEqual(1800, report["actual_frames"])
                    self.assertEqual({"1", "2"}, set(report["audio_checks"][0]["source_db"]))
            # A pause overlapping the end must still preserve the audible part.
            with self.assertRaisesRegex(verify.VerificationError, "Lost audio in channel"):
                verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, root / "film-1.mp4", cut)
            # A trim can land entirely after the last source sample.
            silent = _audio_case(root / "silent.mp4", "volume=0")
            short = root / "short-1.mp4"
            tail = CutList(1, 30, 1800, (Scene(str(short), 30, 1800, 0, 1770, True),
                                         Scene(str(silent), 0, 30, 1770, 1800, True)), ())
            report = verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, silent, tail)
            self.assertEqual({}, report["audio_checks"][0]["source_db"])
            with self.assertRaises(verify.VerificationError):
                verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, movie, tail)

    @unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires VC_NATIVE=1")
    def test_silence_words_in_path(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            source = _audio_case(root / "original.mp4", quiet=(300, 600))
            movie = root / "silence_start" / "silence_end.mp4"
            movie.parent.mkdir()
            os.link(source, movie)
            cut = CutList(1, 30, 1800, (Scene(str(source), 0, 1800, 0, 1800, True),), ())
            report = verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, movie, cut)
            self.assertEqual(1, len(report["silence_intervals"]))
            with self.assertRaises(verify.VerificationError):
                verify._silence_intervals("[Parsed_silencedetect_0 @ 0x1] silence_start: bad\n"
                                          "Number of samples: 48000", per_channel=False)

    def test_audio_tool_errors(self):
        cut = CutList(1, 30, 3, (Scene("mute.mp4", 0, 1, 0, 1, False),
                                 Scene("source.mp4", 30, 32, 1, 3, True)), ())
        streams = [{"codec_type": "video", "nb_read_frames": "3", "time_base": "1/30"},
                   {"codec_type": "audio", "channels": 2, "channel_layout": "stereo",
                    "sample_rate": "48000", "time_base": "1/48000"}]
        levels = "Channel: 1\nRMS level dB: -21\nChannel: 2\nRMS level dB: -21\nOverall\nNumber of samples: 4800"
        responses = {
            "video": (json.dumps({"frames": [{"pts": n, "duration": 1} for n in range(3)]}), ""),
            "coverage": (json.dumps({"frames": [{"pts": 0, "nb_samples": 4800}]}), ""),
            "span": (json.dumps({"streams": [{"time_base": "1/48000", "start_pts": 0, "duration_ts": 96000}],
                                 "format": {"start_time": "0.000000"}}), ""),
            "channels": ("", "Overall\nNumber of samples: 4800"),
            "movie": ("", levels),
            "short": ("", levels.replace("RMS", "Peak").replace("-21", "-inf")),
            "source": ("", levels),
            "output": ("", levels),
        }

        def measure(command, **options):
            if "-count_frames" in command:
                return subprocess.CompletedProcess(command, 0, json.dumps({"streams": streams}), "")
            if "source.mp4" in command and "-select_streams" in command:
                point = "span"
            elif "-select_streams" in command:
                point = "video" if "V:0" in command else "coverage"
            else:
                graph = command[command.index("-af") + 1]
                if "silencedetect" in graph:
                    point = "channels" if "mono=1" in graph else "movie"
                elif "Peak_level" in graph:
                    point = "short"
                else:
                    point = "source" if "source.mp4" in command else "output"
            if point == target:
                if isinstance(failure, Exception):
                    raise failure
                return subprocess.CompletedProcess(command, 0, "", failure)
            return subprocess.CompletedProcess(command, 0, *responses[point])

        arguments = ["compose", "--source", "clips", "--work", "work", "--duration-seconds", "60"]
        for target, position in (("video", ""), ("coverage", "frame 0"), ("span", "frame 0"), ("channels", "frame 0"),
                                 ("movie", "frame 0"), ("short", "sample 0"), ("source", "1.0 seconds"),
                                 ("output", "0.033333333")):
            tool = "ffprobe" if target in ("video", "coverage", "span") else "ffmpeg"
            for failure in (subprocess.CalledProcessError(1, tool, stderr="private"),
                            subprocess.TimeoutExpired(tool, 120), OSError("private")):
                with self.subTest(point=target, failure=type(failure).__name__):
                    with patch.object(subprocess, "run", side_effect=measure), self.assertRaises(
                        (verify.VerificationError, subprocess.SubprocessError, OSError)
                    ) as caught:
                        verify.verify_movie("ffmpeg", "ffprobe", Path("movie.mp4"), cut)
                    error = caught.exception
                    with patch.object(cli, "run_preflight"), patch.object(cli, "compose", side_effect=error) as compose, \
                            contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                        code = cli.main(arguments)
                    compose.assert_called_once()
                    self.assertEqual((6, 6), (cli._classify_compose_error(error), code))
                    self.assertIsInstance(error, verify.VerificationError)
                    self.assertIs(failure, error.__cause__)
                    self.assertEqual("", out.getvalue())
                    self.assertNotIn("private", err.getvalue())
                    if target != "video":
                        self.assertIn(tool, err.getvalue().lower())
                        self.assertIn(position, err.getvalue())

        for target, failure in (("coverage", ""), ("span", ""), ("channels", ""), ("movie", ""),
                                ("channels", "[Parsed_silencedetect_0 @ 0x1] channel: 0 | silence_start: 0\n"
                                             "Number of samples: 4800"),
                                ("movie", "[silencedetect @ 0x1] silence_start: invalid\n" + levels),
                                ("source", levels.replace("Overall", "").split("Number of samples")[0]),
                                ("output", levels.replace("Channel: 2", "Channel: 2\nOverall")),
                                ("short", responses["short"][1].replace("Channel: 2", "Channel: 2\nOverall"))):
            with self.subTest(malformed=target), patch.object(subprocess, "run", side_effect=measure), \
                    patch.object(verify, "_verify_scene_frames"), \
                    patch.object(verify, "_boundary_observations", return_value=([], [], [])), \
                    self.assertRaises(verify.VerificationError):
                verify.verify_movie("ffmpeg", "ffprobe", Path("movie.mp4"), cut)

    def test_rejects_wrong_end_even_if_start_and_trim_match(self):
        path = str(Path("clip.mp4").resolve())
        cut = CutList(1, 30, 1800, (Scene(path, 0, 1800, 0, 1800, True),), ())
        item = {"kind": "clip", "id": "a", "file_id": "f", "timeline": {"start": 0, "end": 59},
                "source": {"trim": {"start": 0, "end": 60}}}
        readback = {"overview": {"items": [item]}, "files": [{"id": "f", "path": path}]}
        with self.assertRaises(verify.VerificationError):
            verify.verify_project(None, Path("test.osp"), cut, readback=readback)

    def test_wait_failure_rechecks_same_job_and_does_not_export_twice(self):
        adapter = OpenShotCLI("/bin/echo")
        responses = [{"data": {"job_id": "job", "state": "queued"}},
                     RuntimeError("timed out"), {"data": {"job_id": "job", "state": "completed"}}]
        with patch.object(adapter, "call", side_effect=responses) as call:
            adapter._export("test", Path("film.mp4"), 1800)
        self.assertEqual([c.args[1] for c in call.call_args_list], ["start", "status", "status"])
        self.assertEqual([c.args[2] for c in call.call_args_list[1:]], ["job", "job"])
        self.assertNotIn("--wait", call.call_args_list[0].args)

    def test_unresolved_wait_cancels_only_own_export(self):
        adapter = OpenShotCLI("/bin/echo")
        running = {"data": {"job_id": "job", "state": "running"}}
        responses = [running, RuntimeError("timed out"), running, {},
                     {"data": {"job_id": "job", "state": "cancelled"}}]
        with patch.object(adapter, "call", side_effect=responses) as call:
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                adapter._export("test", Path("film.mp4"), 1800)
        self.assertEqual(call.call_args_list[3].args, ("export", "cancel", "job"))
        self.assertEqual(call.call_args_list[4].args[0:3], ("export", "status", "job"))

    def test_project_write_failure_is_not_reported_as_saved(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            source.mkdir()
            clip = source / "test.mp4"
            clip.touch()
            selected = Source(clip.resolve(), 0, clip.stat().st_mtime_ns, 1800, False)
            request = pipeline.ComposeRequest(source, root / "work", 60, None, *["/bin/echo"] * 3)
            with patch.object(pipeline, "_probe_video", return_value=selected), patch.object(
                    OpenShotCLI, "create_project", side_effect=RuntimeError("save failure")):
                with self.assertRaisesRegex(RuntimeError, "save failure"):
                    pipeline.compose(request)
            job = json.loads((request.work_dir / "job.json").read_text())
            self.assertEqual(("failed", "creating_project"), (job["status"], job["stage"]))

    @unittest.skipUnless(Path(DEFAULT_FFMPEG).is_file() and Path(DEFAULT_FFPROBE).is_file(), "FFmpeg required")
    def test_rms_measures_entire_movie_including_quiet_first_scene(self):
        with TemporaryDirectory() as temp:
            movie = Path(temp) / "mix.mp4"
            subprocess.run([
                DEFAULT_FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:d=4:r=30",
                "-f", "lavfi", "-i", "sine=d=4:r=48000", "-af", "volume=0.05:enable='lt(t,2)'",
                "-ac", "2", "-c:a", "aac", "-c:v", "libx264", str(movie),
            ], check=True)
            scenes = tuple(Scene(str(movie), n, n + 60, n, n + 60, True) for n in (0, 60))
            report = verify.verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, movie, CutList(1, 30, 120, scenes, ()))
            first, second = [row["output_db"]["1"] for row in report["audio_checks"]]
            measured = report["audio_rms_db"]["1"]
            self.assertGreater(measured, first + 15)
            self.assertAlmostEqual(measured, second - 3, delta=0.25)

    @unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires VC_NATIVE=1")
    def test_missing_signal_fails_but_original_silence_is_valid(self):
        ffmpeg = os.environ.get("VC_FFMPEG", DEFAULT_FFMPEG)
        ffprobe = os.environ.get("VC_FFPROBE", DEFAULT_FFPROBE)
        with TemporaryDirectory() as temp:
            root = Path(temp)
            tone = create_media(ffmpeg, root / "tone.mp4", with_audio=True, duration_seconds=2)
            muted = root / "muted.mp4"
            subprocess.run([ffmpeg, "-v", "error", "-i", str(tone), "-c:v", "copy",
                            "-af", "volume=0", "-ac", "2", str(muted)], check=True, timeout=30)
            def plan(path):
                return CutList(1, 30, 60, (Scene(str(path), 0, 60, 0, 60, True),), ())
            with self.assertRaises(verify.VerificationError):
                verify.verify_movie(ffmpeg, ffprobe, muted, plan(tone))
            self.assertEqual(60, verify.verify_movie(ffmpeg, ffprobe, muted, plan(muted))["actual_frames"])
