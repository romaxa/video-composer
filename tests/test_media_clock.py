"""Regression cases for timestamps, input selection and safe publication."""

import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fixtures import create_media
from video_composer import pipeline
from video_composer.model import InsufficientMaterial, Source


class MediaClockTest(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires FFmpeg and ffprobe")
    def test_fractional_mkv_preserves_partial_project_frame(self):
        actual = []
        with TemporaryDirectory() as temp:
            for rate, count in (("30000/1001", 1978), ("24000/1001", 1990)):
                path = Path(temp) / f"clip-{count}.mkv"
                subprocess.run(
                    [pipeline.DEFAULT_FFMPEG, "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                     f"color=c=blue:s=64x64:r={rate}", "-frames:v", str(count),
                     "-c:v", "libx264", "-preset", "ultrafast", str(path)],
                    check=True, capture_output=True, timeout=90,
                )
                actual.append(pipeline._probe_video(pipeline.DEFAULT_FFPROBE, path).duration_frames)
        self.assertEqual([1979, 2489], actual)

    @unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires FFmpeg and ffprobe")
    def test_replaced_during_decode_does_not_mix_duration_and_hash(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp).resolve()
            clip = create_media(pipeline.DEFAULT_FFMPEG, folder / "clip.mkv", with_audio=False,
                                duration_seconds=60, color="green")
            replacement = create_media(pipeline.DEFAULT_FFMPEG, folder / "new.mkv", with_audio=False,
                                       duration_seconds=30, color="blue")
            run = subprocess.run

            def replace_after_decode(args, **kwargs):
                result = run(args, **kwargs)
                if "-show_frames" in args:
                    replacement.replace(clip)
                return result

            with patch.object(pipeline.subprocess, "run", side_effect=replace_after_decode):
                with self.assertRaises(pipeline.SourceChanged):
                    pipeline._select_sources(pipeline.DEFAULT_FFPROBE, folder, 1800)
            with self.assertRaises(InsufficientMaterial) as raised:
                pipeline._select_sources(pipeline.DEFAULT_FFPROBE, folder, 1800)
            self.assertEqual(900, raised.exception.available_frames)

    def test_replaced_during_header_with_matching_size_and_mtime(self):
        with TemporaryDirectory() as temp:
            clip = Path(temp) / "clip.mp4"
            replacement = Path(temp) / "other.mp4"
            clip.write_bytes(b"one")
            replacement.write_bytes(b"two")
            stamp = clip.stat().st_mtime_ns
            os.utime(replacement, ns=(stamp, stamp))

            def replace_after_header(args, **kwargs):
                replacement.replace(clip)
                streams = [dict(index=0, codec_type="video", duration="60")]
                return subprocess.CompletedProcess(args, 0, json.dumps({"streams": streams}), "")

            with patch.object(pipeline.subprocess, "run", side_effect=replace_after_header) as run:
                with self.assertRaises(pipeline.SourceChanged):
                    pipeline._probe_video("ffprobe", clip)
                run.assert_called_once()

    @unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires FFmpeg and ffprobe")
    def test_mkv_without_stream_duration(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp).resolve()
            path = create_media(pipeline.DEFAULT_FFMPEG, folder / "minute.mkv", with_audio=False,
                                color="green", duration_seconds=60, rate=30)
            probe = subprocess.run(
                [pipeline.DEFAULT_FFPROBE, "-v", "error", "-show_streams", "-count_frames",
                 "-of", "json", str(path)], check=True, capture_output=True, text=True, timeout=90,
            )
            stream, = json.loads(probe.stdout)["streams"]
            self.assertEqual("h264", stream["codec_name"])
            self.assertTrue({"duration_ts", "duration", "nb_frames"}.isdisjoint(stream))
            self.assertEqual(1800, int(stream["nb_read_frames"]))
            try:
                cut = pipeline._select_sources(pipeline.DEFAULT_FFPROBE, folder, 1800)
            except ValueError as error:
                self.fail(str(error))
            self.assertEqual(1800, cut.sources[0].duration_frames)
            scene, = cut.scenes
            self.assertEqual((str(path), 0, 1800), (scene.source_path, scene.source_in_frame, scene.source_out_frame))

    def test_decoded_duration_limits(self):
        path = Path(__file__)

        def measure(rows, rate=30, stderr="", **metadata):
            streams = [
                dict(index=0, codec_type="video", disposition={"attached_pic": 1}, duration="100"),
                dict(index=1, codec_type="audio", duration="120"),
                dict(index=2, codec_type="video", time_base="1/1000", avg_frame_rate=f"{rate}/1", **metadata),
            ]
            header = subprocess.CompletedProcess([], 0, json.dumps({"streams": streams}), "")
            decoded = subprocess.CompletedProcess([], 0, json.dumps({"frames": rows}), stderr)
            with patch.object(pipeline.subprocess, "run", side_effect=[header, decoded]) as run:
                result = pipeline._probe_video("ffprobe", path)
            if "duration" in metadata:
                run.assert_called_once()
            else:
                args = run.call_args.args[0]
                self.assertEqual("2", args[args.index("-select_streams") + 1])
                self.assertIn("-show_frames", args)
                self.assertGreater(run.call_args.kwargs["timeout"], 0)
            return result.duration_frames

        self.assertEqual(1800, measure([], duration="60"))
        for rate, count, expected in ((24, 1440, 1800), (60, 3600, 1800), (30, 1799, 1799)):
            with self.subTest(rate=rate):
                rows = [{"best_effort_timestamp": 517 + round(i * 1000 / rate)} for i in range(count)]
                rows[-1]["duration"] = 1000 // rate
                if rate != 30:
                    self.assertEqual(59999, rows[-1]["best_effort_timestamp"] - 517 + rows[-1]["duration"])
                    self.assertEqual(1799, measure(rows, 30))
                    self.assertEqual(1799, measure(rows, 0))
                    # Same number of frames and same span, but a changing cadence.
                    varying = [{"pts": 517 + i * (1000 // rate) + min(i, count * 2 // 3 - 1)}
                               for i in range(count)]
                    varying[-1]["duration"] = 1000 // rate
                    self.assertEqual(1799, measure(varying, rate))
                self.assertEqual(expected, measure(rows, rate))
                del rows[-1]["duration"]
                self.assertEqual(expected, measure(rows, rate))
        self.assertEqual(2, measure([{"pts": 0}, {"pts": 33}, {"pts": 67, "pkt_duration": 24}]))
        self.assertEqual(2, measure([{"pts": 0}, {"pts": 33}, {"pts": 67, "duration": 32}]))
        for rows in ([], [{}], [{"pts": 10}], [{"pts": 10}, {"pts": 9, "duration": 33}],
                     [{"pts": 0}, {"pts": 33}, {"pts": 33, "duration": 33}],
                     [{"pts": 0}, {"pts": 33}, {"pts": 100}], [{"pts": 0, "duration": -1}]):
            with self.subTest(rows=rows), self.assertRaisesRegex(ValueError, "Cannot read source video .*test_media_clock.py.*Check"):
                measure(rows)
        with self.assertRaisesRegex(ValueError, "Cannot read source video .*Check"):
            measure([{"pts": 0, "duration": 100}], stderr="decode error")

    def test_measure_video_in_project_frames(self):
        for rate, frames in ((60, 1920), (24, 768), (30, 960)):
            with self.subTest(rate=rate):
                stream = {"duration": "32.0", "nb_frames": frames, "avg_frame_rate": f"{rate}/1"}
                self.assertEqual(pipeline._available_frames(stream), 960)

    def test_fractional_rate_and_rounded_metadata(self):
        self.assertEqual(pipeline._available_frames({
            "duration_ts": "32032", "time_base": "1/1000",
            "nb_frames": "960", "avg_frame_rate": "30000/1001"
        }), 960)
        self.assertEqual(pipeline._available_frames({"nb_frames": 1440, "avg_frame_rate": "24/1"}), 1800)
        with self.assertRaises(ValueError):
            pipeline._available_frames({"nb_frames": 1500, "avg_frame_rate": "0/0"})

    def test_probe_only_unique_sources_until_duration_is_met(self):
        with TemporaryDirectory() as temp:
            source = Path(temp)
            a, b, last = [source / name for name in ("a.mp4", "c.mp4", "d.mp4")]
            for path in (a, b, last):
                path.write_bytes(path.name.encode())
            os.link(a, source / "b.mp4")
            def probe(_tool, path):
                stat = path.stat()
                return Source(path, stat.st_size, stat.st_mtime_ns, 960, False)
            with patch.object(pipeline, "_probe_video", side_effect=probe) as mock:
                cuts = pipeline._select_sources("ffprobe", source, 1800)
            self.assertEqual([a, b], [call.args[1] for call in mock.call_args_list])
            self.assertEqual([960, 840], [scene.duration_frames for scene in cuts.scenes])

    def test_bad_video_has_clear_error_without_decoding_entire_file(self):
        with TemporaryDirectory() as temp:
            bad = Path(temp) / "bad.mp4"
            bad.write_bytes(b"bad")
            with patch.object(pipeline.subprocess, "run", side_effect=subprocess.CalledProcessError(1, ["ffprobe"])) as run:
                with self.assertRaisesRegex(ValueError, "Cannot read source video .*bad.mp4"):
                    pipeline._probe_video("ffprobe", bad)
        self.assertNotIn("-count_frames", run.call_args.args[0])
        run.assert_called_once()

    def test_earlier_work_and_output_links_are_not_overwritten(self):
        with TemporaryDirectory() as temp:
            source, work = Path(temp) / "source", Path(temp) / "work"
            source.mkdir()
            work.mkdir()
            clip = source / "clip.mp4"
            clip.write_bytes(b"original")
            (work / "first-film.mp4").symlink_to(clip)
            (work / "report.json").write_text("earlier report")
            request = pipeline.ComposeRequest(source, work, 60, openshot_path="/bin/echo",
                                              ffmpeg_path="/bin/echo", ffprobe_path="/bin/echo")
            with self.assertRaisesRegex(ValueError, "--work"):
                pipeline.compose(request)
            self.assertEqual((work / "report.json").read_text(), "earlier report")
            self.assertEqual(clip.read_bytes(), b"original")
