"""D-15 sampling contracts: all scheduling precedes annotation scoring."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import tempfile
import unittest

from video_composer.model import Source
from video_composer.sampling import (
    AnnotatedEvent,
    LocalEventCue,
    SamplingMetrics,
    SamplingPolicy,
    decide_sampling_policy,
    generate_sample_schedule,
)


class SamplingContractTest(unittest.TestCase):
    def _catalog(self) -> tuple[Source, Source]:
        root = Path(self._temporary.name)
        result = []
        for name, duration in (("a.mp4", 750), ("z-final.mp4", 390)):
            path = root / name
            path.write_bytes(name.encode("ascii"))
            stat = path.stat()
            result.append(Source(path, stat.st_size, stat.st_mtime_ns, duration, True))
        return tuple(result)  # type: ignore[return-value]

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory(prefix="sampling-")

    def tearDown(self) -> None:
        self._temporary.cleanup()

    def test_annotation_blind_full_catalog_sampling_api_exists(self) -> None:
        """The D-15 comparator is a production API, not a tracer-only JPEG helper."""
        module = importlib.util.find_spec("video_composer.sampling")
        self.assertIsNotNone(
            module,
            "D-15 requires video_composer.sampling with full-catalog annotation-blind schedules",
        )

    def test_dense_covers_every_full_and_clipped_window_with_twelve_frames(self) -> None:
        catalog = self._catalog()
        schedule = generate_sample_schedule(catalog, SamplingPolicy.dense())
        self.assertEqual(60, len(schedule.samples))
        for source in catalog:
            samples = [sample for sample in schedule.samples if sample.source == source]
            self.assertEqual(12 * 3 if source.duration_frames == 750 else 12 * 2, len(samples))
            self.assertEqual({0, 1, 2} if source.duration_frames == 750 else {0, 1}, {s.window_index for s in samples})
        self.assertEqual(389, [s.source_frame for s in schedule.samples if s.source == catalog[-1]][-1])

    def test_schedule_is_independent_of_mutated_annotation_truth(self) -> None:
        catalog = self._catalog()
        cue = LocalEventCue(str(catalog[-1].resolved_path), 370)
        before = generate_sample_schedule(catalog, SamplingPolicy.sparse(), (cue,))
        annotations = [AnnotatedEvent("late", str(catalog[-1].resolved_path), 360, 389, frozenset({"family"}))]
        annotations[0] = AnnotatedEvent("mutated", str(catalog[0].resolved_path), 1, 2, frozenset({"road"}), True)
        after = generate_sample_schedule(catalog, SamplingPolicy.sparse(), (cue,))
        self.assertEqual(before.manifest(), after.manifest())
        self.assertEqual(before.digest, after.digest)
        self.assertIn(340, [sample.source_frame for sample in after.samples if sample.source == catalog[-1]])

    def test_synthetic_or_zero_call_metrics_always_keep_dense_default(self) -> None:
        synthetic = SamplingMetrics("synthetic_double", 1, 1, 0, 1)
        decision = decide_sampling_policy(synthetic, synthetic)
        self.assertEqual("dense_default_no_actual_evidence", decision.policy_decision)
        self.assertEqual("synthetic_only_not_model_quality", decision.quality_conclusion)

    def test_sparse_requires_every_actual_non_regression_check(self) -> None:
        dense = SamplingMetrics("actual_provider", 2, 2, 8, 0, theme_hits=4, outfit_tp=2)
        sparse = SamplingMetrics("actual_provider", 2, 2, 4, 0, theme_hits=4, outfit_tp=2)
        self.assertEqual("sparse_promoted", decide_sampling_policy(dense, sparse).policy_decision)
        regressed = SamplingMetrics("actual_provider", 2, 2, 4, 0, theme_hits=4, outfit_tp=2, outfit_fp=1)
        self.assertEqual("dense_default_quality_regression", decide_sampling_policy(dense, regressed).policy_decision)


if __name__ == "__main__":
    unittest.main()


class VisionScheduleTest(unittest.TestCase):
    def test_tail_and_bounded_batches(self):
        from video_composer.sampling import vision_schedule
        from video_composer.vision import plan_batches
        clip = Source(Path("test.mp4"), 1, 1, 925, False, "a"*64)
        self.assertEqual(vision_schedule(clip).base, (0, 240, 480, 720, 924))
        single = Source(Path("one.mp4"), 1, 1, 1, False, "b"*64)
        self.assertEqual(vision_schedule(single).base, (0,))
        self.assertEqual(plan_batches([clip])[-1].samples[-1], 924)
        self.assertEqual(len(vision_schedule(clip, "dense").base), 36)

    def test_cue_and_open_edge_expand_without_leaking_into_next_take(self):
        from video_composer.sampling import refine_windows
        src = Source(Path("test.mp4"), 1, 1, 925, False, "a"*64)
        events = [dict(sha256="a"*64, peak_frame=720, start=480, end=721, action="spin",
                       left_open=False, right_open=True)]
        positions = refine_windows(src, events, [LocalEventCue(src.resolved_path, 85)])
        self.assertIn(75, positions)
        self.assertIn(105, positions)
        self.assertIn(915, positions)
        self.assertEqual(len(positions), len(set(positions)))
        self.assertEqual(refine_windows(src, [{**events[0], "sha256": "b"*64}], []), ())
        self.assertLess(max(positions), src.duration_frames)

    def test_action_bursts_cover_motion_and_stay_within_staged_ranges(self):
        from video_composer.sampling import action_bursts, vision_schedule
        from video_composer.vision import plan_batches
        src = Source(Path("a.mp4"), 1, 1, 311, True, "a"*64)
        cues = [LocalEventCue(src.resolved_path, n) for n in (70,75,125,185,310)]
        cues.append(LocalEventCue("foreign", 250))
        rules = dict(exclude=[dict(sha256=src.sha256, start_s=4, end_s=6)])
        allowed = {f for b in plan_batches([src], "action", allowed=True, rules=rules) for f in b.samples}
        base = vision_schedule(src, "action").base
        self.assertEqual(base, tuple(range(0,311,15))+(310,))
        self.assertTrue(all(min(abs(peak-f) for f in base) <= 7 for peak in range(311)))
        bursts = action_bursts(src, [], cues, [(120,180)])
        self.assertEqual(len(bursts),3)
        self.assertEqual(bursts[0], (40,55,70,80,95,110))
        self.assertIn(185,bursts[1])
        self.assertIn(310,bursts[2])
        for batch in bursts:
            self.assertTrue(set(batch) <= allowed)
            self.assertEqual(tuple(sorted(set(batch))),batch)
            self.assertTrue(2 <= len(batch) <= 6)
            self.assertTrue(max(batch)<120 or min(batch)>=180)

    def test_action_bursts_prioritize_observed_peaks_and_follow_open_edges(self):
        from video_composer.sampling import action_bursts
        src = Source(Path("b.mp4"), 1, 1, 450, True, "b"*64)
        event = dict(sha256=src.sha256, peak_frame=180, start=120, end=241, action="spin",
                     left_open=True, right_open=True)
        bursts = action_bursts(src, [event], [LocalEventCue(src.resolved_path,35)], [])
        self.assertIn(180,bursts[0])
        self.assertTrue(any(min(batch)<120 for batch in bursts[:-1]))
        self.assertTrue(any(max(batch)>240 for batch in bursts[:-1]))
        self.assertEqual(action_bursts(src, [dict(event,sha256="a"*64)], [], []),[])
