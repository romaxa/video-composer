"""Smoke contract for the checked-in local Apple Vision helper."""

from __future__ import annotations

from pathlib import Path
import base64
import json
import subprocess
import tempfile
import unittest


class OutfitHelperContractTest(unittest.TestCase):
    def test_checked_in_helper_compiles_and_validates_a_local_synthetic_image(self) -> None:
        helper = Path(__file__).parents[1] / "src" / "video_composer" / "outfit_vision.swift"
        self.assertTrue(helper.is_file(), "checked-in local Vision helper is required")
        from video_composer.outfits import OutfitSpec, VisionOutfitRunner
        with tempfile.TemporaryDirectory(prefix="vc-outfit-helper-") as temporary:
            root = Path(temporary)
            image = root / "blank.png"
            image.write_bytes(base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScL6aQAAAABJRU5ErkJggg=="))
            runner = VisionOutfitRunner(root / "run")
            spec = OutfitSpec("local-label", sample_path=image, sample_box=(0.0, 0.0, 1.0, 1.0))
            observations = runner.run("opaque-source", "day-1", ((image, 7),), spec=spec)
            self.assertEqual((), observations, "a blank image may validly contain no people")
            request = json.loads((root / "run" / "outfit-request.json").read_text(encoding="utf-8"))
            self.assertEqual({"image_path", "box"}, set(request["sample"]))
            self.assertNotIn("local-label", json.dumps(request))
            output = json.loads((root / "run" / "outfit-observations.json").read_text(encoding="utf-8"))
            self.assertEqual(("opaque-source", "day-1", 1, []),
                             (output["source_key"], output["day_key"], output["processed_frames"], output["observations"]))
            self.assertEqual((), runner.run("opaque-source", "day-1", ((image, 7),)))
            plain_request = json.loads((root / "run" / "outfit-request.json").read_text(encoding="utf-8"))
            self.assertNotIn("sample", plain_request, "callers without a local crop remain compatible")

    def test_helper_rejects_missing_arguments_and_unreadable_image(self) -> None:
        from video_composer.outfits import VisionOutfitRunner
        with tempfile.TemporaryDirectory(prefix="vc-outfit-helper-") as temporary:
            root = Path(temporary)
            runner = VisionOutfitRunner(root / "run")
            executable = runner.compile()
            self.assertNotEqual(0, subprocess.run([str(executable)], check=False).returncode)
            request = root / "request.json"
            output = root / "output.json"
            request.write_text(json.dumps({"schema_version": 1, "source_key": "opaque", "day_key": None,
                                           "frames": [{"image_path": str(root / "missing.png"), "frame_index": 0}]}), encoding="utf-8")
            output.write_text("stale-success", encoding="utf-8")
            self.assertNotEqual(0, subprocess.run([str(executable), "--request", str(request), "--output", str(output)], check=False).returncode)
            self.assertFalse(output.exists(), "an unreadable image must not create trusted observations")


if __name__ == "__main__":
    unittest.main()
