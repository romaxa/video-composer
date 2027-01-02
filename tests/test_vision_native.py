"""Exercise only the unpacked CLI, with a controlled image provider on loopback."""
import json
import os
from pathlib import Path
import subprocess
import unittest

from video_composer.preflight import DEFAULT_FFMPEG
from video_composer.verify import hash_file

if __package__:
    from .fixtures import create_media
    from .test_vision import VisionCase
else:
    from fixtures import create_media
    from test_vision import VisionCase


@unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires VC_NATIVE=1")
class VisionNative(VisionCase):
    def test_unpacked_pair(self):
        checkout = Path(__file__).resolve().parents[1]
        release = self.root/"kit"
        subprocess.run([checkout/"scripts/package-release", "--output", release], check=True,
                       stdout=subprocess.DEVNULL)
        bundle, = release.glob("*.zip")
        subprocess.run(["/usr/bin/unzip", "-q", bundle, "-d", release], check=True)
        kit = release/bundle.stem
        env = dict(os.environ, PYTHONPATH="", PYTHONNOUSERSITE="1")
        def run(*args):
            proc = subprocess.run(args, cwd=kit, env=env, capture_output=True, text=True, timeout=360)
            self.assertEqual(proc.returncode, 0, proc.stderr+proc.stdout)
            return json.loads(proc.stdout)

        first = create_media(DEFAULT_FFMPEG, self.src/"one.mp4", color="red", with_audio=True,
                             duration_seconds=31)
        # A brief white flash in the final second marks the payoff before the cut.
        marker = self.root/"marker.mp4"
        subprocess.run([DEFAULT_FFMPEG, "-v", "error", "-i", str(first), "-vf",
                        "drawbox=color=white:t=fill:enable='between(n,914,923)'",
                        "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "copy", str(marker)],
                       check=True)
        marker.replace(first)
        portrait = self.src/"two.mp4"
        subprocess.run([DEFAULT_FFMPEG, "-v", "error", "-f", "lavfi", "-i",
                        "color=c=cyan:s=180x320:r=30:d=31", "-c:v", "libx264", "-preset", "ultrafast",
                        str(portrait)], check=True)
        create_media(DEFAULT_FFMPEG, self.src/"zz.mp4", color="black", with_audio=False, duration_seconds=2)
        originals = {p: hash_file(p) for p in self.src.iterdir()}
        quality, vision = self.root/"quality", self.root/"vision"
        a = run("scripts/trip", "--source", self.src, "--work", quality, "--selection", "quality",
                "--group", "all", "--summary")
        b = run("scripts/trip", *self.args("vision"))
        for job, summary in [(quality, a), (vision, b)]:
            self.assertEqual(summary["actual_frames"], 1800)
            folder = job/summary["attempt"]
            report = json.loads((folder/"report.json").read_text())
            self.assertTrue(report["fresh_readback"])
            self.assertEqual(report["audio_channels"], 2)
            self.assertEqual(report["status"], "verified")
            for ext in ("mp4", "osp"):
                self.assertEqual(hash_file(folder/("first-film."+ext)), report[ext+"_sha256"])
        movies = vision/b["attempt"]
        cut = json.loads((movies/"cut-list.json").read_text())
        self.assertEqual([(s["source_path"],s["source_in_frame"],s["source_out_frame"])
                          for s in cut["scenes"]], [(str(first),0,930),(str(portrait),0,870)])
        def pixels(folder, frames):
            select = "+".join(f"eq(n,{frame})" for frame in frames)
            raw = subprocess.check_output([DEFAULT_FFMPEG, "-v", "error", "-i", folder/"first-film.mp4",
                       "-vf", f"select='{select}',scale=5:1", "-fps_mode", "passthrough",
                       "-pix_fmt", "rgb24", "-f", "rawvideo", "-"])
            self.assertEqual(len(raw), 15*len(frames))
            return [raw[i:i+15] for i in range(0, len(raw), 15)]

        before, payoff, last, after = pixels(movies, [913, 914, 929, 930])
        self.assertLess(before[7], 50)
        self.assertGreater(min(payoff[6:9]), 200)
        self.assertGreater(last[6], 180)
        self.assertGreater(min(after[7:9]), 160)
        self.assertLess(max(after[:3]+after[-3:]), 40)  # portrait side bars
        for job, summary in [(quality, a), (vision, b)]:
            folder = job/summary["attempt"]
            edit = json.loads((folder/"cut-list.json").read_text())
            spans = {}
            expected = {}
            for scene in edit["scenes"]:
                path = Path(scene["source_path"])
                start, end = scene["source_in_frame"], scene["source_out_frame"]
                self.assertFalse(any(start < hi and lo < end for lo, hi in spans.get(path, [])))
                spans.setdefault(path, []).append((start,end))
                for frame, src in [(scene["timeline_in_frame"],start), (scene["timeline_out_frame"]-1,end-1)]:
                    expected[frame] = ((0,255,255) if path == portrait else (0,0,0) if path != first
                                       else (255,255,255) if 914 <= src <= 923 else (255,0,0))
            borders = sorted(expected)
            for f, row in zip(borders, pixels(folder, borders)):
                self.assertLess(max(abs(x-y) for x,y in zip(row[6:9], expected[f])), 65)
        self.assertEqual(originals, {p: hash_file(p) for p in self.src.iterdir()})
        output = self.root/"scores"
        run("scripts/check-vision", "--baseline", quality, "--variant", vision, "--output", output, "--blind")
        data = json.loads((output/"comparison.json").read_text())
        self.assertFalse(data["versions"][1]["diff"]["identical"])
        self.assertEqual(len(list((output/"watch").glob("*.mp4"))), 2)
        self.assertTrue(run("scripts/trip", "--resume", vision, "--summary")["reused_export"])
