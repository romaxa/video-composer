"""Held-out frames are a local measurement, never inferred ground truth."""

import unittest
from unittest.mock import patch
from pathlib import Path
import tempfile
from video_composer.pilot import evaluate
from video_composer.pipeline import write_json_atomic
from video_composer.pilot import score_frames


class PilotTests(unittest.TestCase):
    def test_resumed_job_uses_verified_frame_count_and_requires_user_observation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            attempt = root / "attempt-001"
            write_json_atomic(root / "trip.json", {"outfits": []})
            write_json_atomic(
                root / "run-report.json",
                dict(
                    status="verified",
                    attempt=str(attempt),
                    cumulative_processing_seconds=18.4,
                    catalog_digest="catalog",
                ),
            )
            write_json_atomic(root / "index.json", dict(catalog_digest="catalog"))
            write_json_atomic(attempt / "report.json", dict(actual_frames=1800))
            with patch("video_composer.pilot.verify_freshness") as verify:
                with self.assertRaises(ValueError):
                    evaluate(root, {})
                result = evaluate(root, {"reviewed_entire_archive": True})
                self.assertEqual(result["actual_frames"], 1800)
                self.assertEqual(result["processing_seconds"], 18.4)
                self.assertTrue(result["reviewed_entire_archive"])
                self.assertIsNone(result["setup_seconds"])
                verify.assert_called()

    def test_counts_per_person_and_scenario(self):
        rows = [
            dict(source_path="ski", participant=name, source_in_frame=a, source_out_frame=b)
            for name, a, b in (("A", 0, 30), ("B", 20, 50), ("participant_unknown", 50, 60))
        ]
        frames = [
            dict(source_path="ski", frame=i, participants=people, case=case)
            for i, people, case in (
                (10, ["A"], "solo"),
                (25, ["A", "B"], "together"),
                (35, ["A"], "similar"),
                (55, ["B"], "crossing"),
            )
        ]
        result = score_frames(frames, {"ski": 60}, rows, {"A", "B"}, set())
        self.assertEqual(
            result["by_participant"], {"A": {"tp": 2, "fp": 0, "fn": 1}, "B": {"tp": 1, "fp": 1, "fn": 1}}
        )
        self.assertEqual(result["by_case"]["together"]["B"]["tp"], 1)
        self.assertEqual(result["unknown_frames"], 1)

    def test_reference_clip_unknown_label_and_duplicates_rejected(self):
        row = dict(source_path="ski", frame=3, participants=["A"])
        for data, excluded in (
            ([row], {"ski"}),
            ([row, row], set()),
            ([dict(row, participants=["X"])], set()),
            ([dict(row, frame=True)], set()),
            ([dict(row, frame=100)], set()),
        ):
            with self.assertRaises(ValueError):
                score_frames(data, {"ski": 100}, [], {"A"}, excluded)
