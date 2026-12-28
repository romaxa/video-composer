"""Native acceptance with generated media, captured review and controlled Vision."""

from pathlib import Path
import tempfile
import unittest
import os
from video_composer.preflight import DEFAULT_OPENSHOT, DEFAULT_FFMPEG, DEFAULT_FFPROBE
from video_composer.verify import hash_file

if __package__:
    from .fixtures import create_phase2_case
    from .phase2_support import THEME, invoke, read, assert_success, reject_cases
else:
    from fixtures import create_phase2_case
    from phase2_support import THEME, invoke, read, assert_success, reject_cases

TOOLS = tuple(
    os.environ.get("VC_" + key, str(default))
    for key, default in zip(
        ("OPENSHOT", "FFMPEG", "FFPROBE"), (DEFAULT_OPENSHOT, DEFAULT_FFMPEG, DEFAULT_FFPROBE)
    )
)


@unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires VC_NATIVE=1")
class Phase2Native(unittest.TestCase):
    def test_theme_and_empty_brief_native_exports(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            case = create_phase2_case(TOOLS[1], root)

            def snapshot():
                return [(hash_file(p), p.stat().st_size, p.stat().st_mtime_ns) for p in case.sources]

            before = snapshot()
            for name, brief in (("theme", THEME), ("default", None)):
                work = root / name
                code, error, captures, _ = invoke(case, work, TOOLS, native=True, brief=brief)
                self.assertEqual(code, 0, error)
                assert_success(self, work, captures)
                report = read(work, "report")
                self.assertEqual(report["actual_frames"], 1800)
                self.assertEqual(report["audio_channels"], 2)
                self.assertTrue(report["silence_intervals"])
                self.assertTrue(report["fresh_readback"])
                for ext in ("osp", "mp4"):
                    self.assertEqual(report[ext + "_sha256"], hash_file(work / f"first-film.{ext}"))
                self.assertEqual(before, snapshot())

    def test_native_rejections_before_project_creation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            reject_cases(self, create_phase2_case(TOOLS[1], root), root, TOOLS, True)
