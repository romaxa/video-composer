"""Contracts for local-only outfit evidence."""

from __future__ import annotations

from pathlib import Path
import unittest


class OutfitContractTest(unittest.TestCase):
    def _api(self):
        try:
            from video_composer import outfits
        except ImportError:
            self.fail("local outfit evidence API is not implemented")
        return outfits

    def test_specs_policy_and_observations_are_strict_and_local(self) -> None:
        outfits = self._api()
        policy = outfits.OutfitPolicy()
        self.assertEqual("proposed_default", policy.to_dict()["status"])
        self.assertEqual(3, policy.continuity_frames)
        spec = outfits.OutfitSpec("label1", "blue jacket", Path("/synthetic/sample.jpg"), (0.1, 0.2, 0.3, 0.4))
        self.assertEqual(spec, outfits.OutfitSpec.from_dict(spec.to_dict()))
        observation = outfits.LocalObservation(0, (0.1, 0.2, 0.3, 0.4), "t1", ("blue", "helmet"), 0.1)
        self.assertEqual(observation, outfits.LocalObservation.from_dict(observation.to_dict()))
        with self.assertRaises(ValueError):
            outfits.OutfitSpec.from_dict({"label": "label1"})
        with self.assertRaises(ValueError):
            outfits.OutfitSpec.from_dict({**spec.to_dict(), "schema_version": True})

    def test_day_spec_only_overrides_explicitly_matching_day(self) -> None:
        outfits = self._api()
        trip = outfits.OutfitSpec("label1", "blue jacket")
        day = outfits.OutfitSpec("label1", "red jacket", day_key="2000-01-03")
        self.assertEqual(day, outfits.resolve_spec((trip, day), "label1", "2000-01-03"))
        self.assertEqual(trip, outfits.resolve_spec((trip, day), "label1", None))

    def test_ambiguous_or_broken_tracking_is_unknown_and_intervals_are_half_open(self) -> None:
        outfits = self._api()
        spec = outfits.OutfitSpec("label1", "blue jacket")
        rows = (
            outfits.LocalObservation(0, (0.1, 0.1, 0.2, 0.2), "one", ("blue", "helmet"), 0.1),
            outfits.LocalObservation(1, (0.1, 0.1, 0.2, 0.2), "one", ("blue", "helmet"), 0.1),
            outfits.LocalObservation(2, (0.1, 0.1, 0.2, 0.2), "one", ("blue", "helmet"), 0.1),
            outfits.LocalObservation(8, (0.1, 0.1, 0.2, 0.2), "one", ("blue", "helmet"), 0.1),
            outfits.LocalObservation(9, (0.1, 0.1, 0.2, 0.2), "one", ("blue", "helmet"), 0.1),
            outfits.LocalObservation(10, (0.1, 0.1, 0.2, 0.2), "one", ("blue", "helmet"), 0.1),
        )
        appearances = outfits.match_appearances("source-a", "/synthetic/a.mov", rows, spec)
        self.assertEqual([(0, 3), (8, 11)], [(row.source_in_frame, row.source_out_frame) for row in appearances])
        self.assertTrue(all(row.participant == "label1" for row in appearances))
        collision = rows[:3] + (outfits.LocalObservation(2, (0.5, 0.1, 0.2, 0.2), "two", ("blue", "helmet"), 0.11),)
        self.assertEqual("participant_unknown", outfits.match_appearances("source-a", "/synthetic/a.mov", collision, spec)[0].participant)

    def test_observation_validator_rejects_untrusted_echo_or_frame(self) -> None:
        outfits = self._api()
        request = {"schema_version": 1, "source_key": "s1", "day_key": None,
                   "frames": [{"image_path": "/synthetic/f.jpg", "frame_index": 7}]}
        good = {"schema_version": 1, "source_key": "s1", "day_key": None, "processed_frames": 1,
                "observations": []}
        self.assertEqual((), outfits.validate_observations(request, good))
        with self.assertRaises(ValueError):
            outfits.validate_observations(request, {**good, "source_key": "other"})
        with self.assertRaises(ValueError):
            outfits.validate_observations(request, {**good, "observations": [{"frame_index": 8}]})
        with self.assertRaises(ValueError):
            outfits.validate_observations({**request, "schema_version": True}, good)
        with self.assertRaises(ValueError):
            outfits.LocalObservation(0, (0.1, 0.1, 0.2, 0.2), "t1", ("torso:red",), float("nan"))

    def test_garment_colors_sample_distance_and_track_id_are_local_evidence(self) -> None:
        """A jacket noun alone must never turn the wrong color into a match."""
        outfits = self._api()
        spec = outfits.OutfitSpec(
            "label1",
            "red jacket and black pants",
            Path("/synthetic/sample.jpg"),
            (0.1, 0.1, 0.3, 0.5),
        )
        matching = tuple(
            outfits.LocalObservation(frame, (0.1, 0.1, 0.2, 0.4), "one", ("torso:red", "lower:black"), 0.1)
            for frame in range(3)
        )
        wrong_jacket = tuple(
            outfits.LocalObservation(frame, (0.1, 0.1, 0.2, 0.4), "two", ("torso:blue", "lower:black"), 0.1)
            for frame in range(3)
        )
        self.assertEqual("label1", outfits.match_appearances("source-a", "/synthetic/a.mov", matching, spec)[0].participant)
        self.assertEqual("participant_unknown", outfits.match_appearances("source-a", "/synthetic/a.mov", wrong_jacket, spec)[0].participant)
        no_sample_distance = tuple(
            outfits.LocalObservation(row.frame_index, row.box, row.track_id, row.visible_cues, None)
            for row in matching
        )
        self.assertEqual("participant_unknown", outfits.match_appearances("source-a", "/synthetic/a.mov", no_sample_distance, spec)[0].participant)
        sample_only = outfits.OutfitSpec("label2", sample_path=Path("/synthetic/sample.jpg"), sample_box=(0.1, 0.1, 0.3, 0.5))
        self.assertEqual("label2", outfits.match_appearances("source-a", "/synthetic/a.mov", matching, sample_only)[0].participant)
        self.assertEqual("participant_unknown", outfits.match_appearances("source-a", "/synthetic/a.mov", no_sample_distance, sample_only)[0].participant)
        appearance = outfits.match_appearances("source-a", "/synthetic/a.mov", matching, spec)[0]
        self.assertEqual("one", appearance.track_id)
        self.assertNotIn("track_id", appearance.to_dict())

    def test_separated_tracks_need_distinct_torso_and_lower_cues(self) -> None:
        outfits = self._api()
        spec = outfits.OutfitSpec("label1", "красная куртка и чёрные брюки")
        rows = tuple(
            row
            for frame in range(3)
            for row in (
                outfits.LocalObservation(frame, (0.1, 0.1, 0.2, 0.4), "red-black", ("torso:red", "lower:black"), None),
                outfits.LocalObservation(frame, (0.7, 0.1, 0.2, 0.4), "red-blue", ("torso:red", "lower:blue"), None),
            )
        )
        appearances = outfits.match_appearances("source-a", "/synthetic/a.mov", rows, spec)
        self.assertEqual(["label1", "participant_unknown"], [row.participant for row in appearances])
        close_collision = tuple(
            row
            for frame in range(3)
            for row in (
                outfits.LocalObservation(frame, (0.1, 0.1, 0.2, 0.4), "near-red-black", ("torso:red", "lower:black"), None),
                outfits.LocalObservation(frame, (0.31, 0.1, 0.2, 0.4), "near-red-blue", ("torso:red", "lower:blue"), None),
            )
        )
        red_jacket = outfits.OutfitSpec("label1", "red jacket")
        self.assertTrue(all(row.participant == "participant_unknown" for row in outfits.match_appearances("source-a", "/synthetic/a.mov", close_collision, red_jacket)))


if __name__ == "__main__":
    unittest.main()
