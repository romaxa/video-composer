"""Deterministic local selection policy tests using synthetic metadata only."""

from __future__ import annotations

from pathlib import Path
import unittest

from video_composer.model import Source, validate_cut_list
from video_composer import select
from video_composer.select import CandidateInterval


def candidate(
    name: str,
    start: int,
    end: int,
    *,
    event: str,
    tags: tuple[str, ...] = (),
    people: tuple[str, ...] = (),
    action: str = "",
    complete: bool = True,
    day: int | None = 1,
    angle: str = "wide",
    continuation: str | None = None,
    reaction: bool = False,
) -> CandidateInterval:
    source = Source(Path(f"/synthetic/{name}.mp4"), 1, 1, 2_000, True)
    return CandidateInterval(
        source,
        start,
        end,
        f"asset-{name}-{start}",
        event_id=event,
        angle_id=angle,
        reliable_day=day,
        tags=frozenset(tags),
        participants=frozenset(people),
        action=action,
        complete=complete,
        visible_continuation_of=continuation,
        reaction=reaction,
    )


class SelectionPolicyTest(unittest.TestCase):
    def test_english_and_russian_outfit_briefs_have_the_same_effect(self) -> None:
        for english, russian in (
            ("only A", "только A"),
            ("more A", "больше A"),
            ("A and B together", "A и B вместе"),
            ("A jumps", "A прыгает"),
        ):
            with self.subTest(brief=english):
                constraints = select.parse_brief(english)
                self.assertNotEqual(constraints, select.parse_brief(""))
                self.assertEqual(constraints, select.parse_brief(russian))

    def test_exclusions_apply_before_preferences_and_shortfall_is_measured(self) -> None:
        self.assertTrue(
            hasattr(select, "select_candidates"), "selector API must expose local candidate selection"
        )
        rows = (
            candidate("road", 0, 600, event="road", tags=("road", "family"), people=("A",)),
            candidate("unknown", 0, 600, event="unknown", tags=("skiing",), people=("B",)),
            candidate("family", 0, 600, event="family", tags=("family",), people=("A",)),
        )
        result = select.select_candidates(
            rows, target_frames=900, brief="убрать дорогу, только A, больше семьи"
        )

        self.assertEqual("insufficient_allowed_material", result.status)
        self.assertEqual(600, result.shortfall.available_frames)
        self.assertEqual(300, result.shortfall.missing_frames)
        self.assertEqual(("family",), tuple(item.event_id for item in result.trace.intervals))

    def test_empty_brief_opens_strong_event_then_orders_remaining_days_without_reuse(self) -> None:
        rows = (
            candidate(
                "early-family",
                0,
                150,
                event="family-1",
                tags=("family",),
                people=("A",),
                action="meet",
                day=1,
            ),
            candidate(
                "late-ski", 0, 150, event="ski-3", tags=("skiing",), people=("A",), action="jump", day=3
            ),
            candidate("view", 0, 150, event="view-2", tags=("scenic",), day=2),
            candidate(
                "later-family",
                0,
                150,
                event="family-2",
                tags=("family",),
                people=("B",),
                action="return",
                day=2,
            ),
            candidate(
                "duplicate", 150, 300, event="ski-3", tags=("skiing",), people=("A",), action="jump", day=3
            ),
        )
        result = select.select_candidates(rows, target_frames=600)

        self.assertEqual("selected", result.status)
        self.assertEqual(
            ["ski-3", "family-1", "view-2", "family-2"], [row.event_id for row in result.trace.intervals]
        )
        self.assertEqual(4, len({row.event_id for row in result.trace.intervals}))
        self.assertIsNotNone(result.cut_list)
        validate_cut_list(result.cut_list)

    def test_topics_do_not_get_priority_without_a_preference(self):
        rows = (
            candidate("a", 0, 120, event="first", tags=("travel",)),
            candidate("b", 0, 120, event="second", tags=("art",)),
            candidate("c", 0, 120, event="third", tags=("family", "skiing")),
        )
        cut = select.select_candidates(rows, target_frames=360)
        self.assertEqual([row.event_id for row in cut.trace.intervals], ["first", "second", "third"])
        preferred = select.select_candidates(rows, target_frames=120, brief="more skiing")
        self.assertEqual(preferred.trace.intervals[0].event_id, "third")

    def test_clock_proximity_cannot_add_second_angle_but_visible_continuation_can(self) -> None:
        complete = candidate(
            "complete", 0, 360, event="turn", tags=("skiing",), people=("A",), action="turn", angle="front"
        )
        clock_only = candidate(
            "clock", 0, 360, event="turn", tags=("skiing",), people=("A",), action="turn", angle="side"
        )
        continuation = candidate(
            "reaction",
            0,
            360,
            event="reaction",
            tags=("family",),
            people=("A",),
            action="react",
            angle="side",
            continuation="turn",
            reaction=True,
        )
        unverified = candidate(
            "unverified",
            0,
            360,
            event="unverified",
            tags=("family",),
            people=("A",),
            action="react",
            angle="rear",
            continuation="turn",
        )

        rejected = select.select_candidates((complete, clock_only), target_frames=360)
        self.assertEqual(["front"], [row.angle_id for row in rejected.trace.intervals])
        unverified_result = select.select_candidates((complete, unverified), target_frames=360)
        self.assertEqual(["front"], [row.angle_id for row in unverified_result.trace.intervals])
        accepted = select.select_candidates((complete, continuation), target_frames=720)
        self.assertEqual(["front", "side"], [row.angle_id for row in accepted.trace.intervals])

    def test_no_matches_and_review_failed_have_distinct_user_results(self) -> None:
        empty = select.select_candidates((), target_frames=300)
        failed = select.select_candidates((), target_frames=300, review_failed=True)

        self.assertEqual("no_matches", empty.status)
        self.assertIn("No allowed", empty.message)
        self.assertEqual("review_failed", failed.status)
        self.assertIn("Review", failed.message)

    def test_unreliable_days_keep_source_order_without_fabricated_dates(self) -> None:
        first = candidate(
            "source", 400, 550, event="later-in-file", tags=("skiing",), action="turn", day=None
        )
        earlier = candidate(
            "source", 0, 150, event="earlier-in-file", tags=("family",), action="meet", day=None
        )
        result = select.select_candidates((first, earlier), target_frames=300)

        self.assertEqual(
            ["earlier-in-file", "later-in-file"], [row.event_id for row in result.trace.intervals]
        )

    def test_exclusions_match_compound_tags_but_not_substrings(self):
        for tag in ("road scene", "road-scene", "road_scene", "дорога в горы", "на дороге"):
            row = candidate("clip", 0, 600, event="x", tags=(tag,))
            self.assertEqual(
                "no_matches",
                select.select_candidates((row,), target_frames=60, brief="убрать дорогу").status,
                tag,
            )
        row = candidate("clip", 0, 600, event="x", tags=("broad view",))
        self.assertEqual(
            "selected", select.select_candidates((row,), target_frames=60, brief="убрать дорогу").status
        )

    def test_unknown_only_can_be_a_general_shot_but_never_a_required_participant(self):
        from video_composer.review import ReviewAsset, ReviewEvidence

        span = candidate("clip", 0, 600, event="x")
        asset = ReviewAsset("a0001", Path("a0001.jpg"), 0, span.source, 0)

        def run(brief):
            return select.select_cut_list(
                (asset,),
                (ReviewEvidence("a0001", 0, 20000),),
                target_frames=90,
                brief=brief,
                local_intervals=(span,),
            )

        self.assertEqual(run("только А").status, "no_matches")
        self.assertEqual(run("А и Б вместе").status, "no_matches")
        self.assertEqual(run("больше А").status, "selected")

    def test_opaque_semantics_reach_hard_filter_and_preference(self):
        from video_composer.review import ReviewAsset, ReviewFailure, validate_evidence

        source = Source(Path("/synthetic/clip.mp4"), 1, 1, 3600, False)
        assets = tuple(ReviewAsset(f"a{i:04d}", Path(f"a{i:04d}.jpg"), 0, source, 0) for i in (1, 2, 3))
        rows = [
            {
                "asset_id": asset.asset_id,
                "in_ms": i * 20000,
                "out_ms": (i + 1) * 20000,
                "tags": tags,
                "action": action,
                "event_id": f"e{i}",
                "complete": True,
                "stability": 0.9,
                "reaction": False,
                "visible_continuation_of": None,
            }
            for i, (asset, tags, action) in enumerate(
                zip(assets, (["skiing"], ["family"], ["road", "family"]), ("turn", "hug", "jump"))
            )
        ]
        evidence = validate_evidence({"items": rows}, assets)
        result = select.select_cut_list(
            assets, evidence, target_frames=300, brief="убрать дорогу, больше семьи"
        )
        self.assertEqual(result.trace.intervals[0].event_id, "e1")
        self.assertIn("family", result.trace.reasons[0])
        result = select.select_cut_list(assets, evidence, target_frames=1800, brief="убрать дорогу")
        self.assertEqual(result.shortfall.available_frames, 1200)
        for override in (
            {"tags": "road"},
            {"complete": 1},
            {"stability": float("nan")},
            {"event_id": "/private/clip.mov"},
            {"participants": ["A"]},
        ):
            with self.subTest(override=override), self.assertRaises(ReviewFailure):
                validate_evidence({"items": [dict(rows[0], **override)]}, assets)

    def test_long_approach_keeps_the_end_and_makes_room_for_other_events(self):
        rows = [
            candidate(f"clip-{i}", 0, 1500, event=f"event-{i}", tags=(tag,), action="turn", day=i)
            for i, tag in enumerate(("skiing", "family", "skiing", "scenic", "family", "skiing"))
        ]
        result = select.select_candidates(rows, target_frames=1800)
        validate_cut_list(result.cut_list)
        self.assertGreaterEqual(len(result.trace.intervals), 5)
        self.assertTrue(all(120 <= row.duration_frames <= 150 for row in result.trace.intervals[:2]))
        self.assertTrue(all(row.source_out_frame == 1500 for row in result.trace.intervals))
        self.assertTrue(all(row.duration_frames <= 600 for row in result.trace.intervals[2:]))
        self.assertIn("family", set().union(*(row.tags for row in result.trace.intervals)))

    def test_continuation_can_never_precede_its_parent_even_if_more_dynamic(self):
        main = candidate("base", 0, 360, event="turn", tags=("family",), action="wave")
        second = candidate(
            "angle",
            0,
            360,
            event="finish",
            tags=("skiing",),
            action="jump",
            continuation="turn",
            reaction=True,
            angle="side",
        )
        result = select.select_candidates((second, main), target_frames=720)
        self.assertEqual([row.event_id for row in result.trace.intervals], ["turn", "finish"])


if __name__ == "__main__":
    unittest.main()
