"""Tests compare actual edit intervals independently of the explanation text."""
import json
from pathlib import Path
from unittest.mock import patch
from video_composer.model import Source
from video_composer.moments import Moment
from video_composer.vision_provider import VisionClient, VisionError

if __package__:
    from .test_vision import VisionCase, event
else:
    from test_vision import VisionCase, event


def row(source, kind, start, end, number):
    return dict(event(["p1", "p2", "p3"], kind), id=f"r{number}", sha256=source.sha256,
                start=start, end=end, peak_frame=(start+end)//2, frames=[start, (start+end)//2, end-1])


class VisionSelection(VisionCase):
    def test_same_evidence_different_theme(self):
        self.media()
        a = self.run_to_cut(self.args())
        with patch.object(VisionClient, "request", side_effect=AssertionError("unexpected HTTP")):
            b = self.run_to_cut(self.args("b", "панорамы")+["--vision-reuse", str(self.root/"job")])
        self.assertNotEqual(a["sources"][0]["sha256"], b["sources"][0]["sha256"])
        self.assertTrue(b["scenes"][0]["source_path"].endswith("two.mp4"))

    def test_full_event_and_pinned_interval(self):
        from video_composer.vision_select import select_events
        a = Source(Path("a.mp4"), 1, 1, 3000, True, "a"*64)
        rows = [row(a, "spin", 0, 100, 1), row(a, "jump", 130, 180, 2),
                row(a, "panorama", 200, 500, 3)]
        result, _ = select_events([a], rows, "spin", 135, {}, [Moment(a.sha256, 200, 235)])
        self.assertEqual(sorted((s.source_in_frame, s.source_out_frame) for s in result.cut_list.scenes),
                         [(0, 100), (200, 235)])
        rules = dict(exclude=[dict(sha256=a.sha256, start_s=7, end_s=8)])
        with self.assertRaisesRegex(VisionError, "keep_conflict"):
            select_events([a], rows, "spin", 135, rules, [Moment(a.sha256, 200, 235)])

    def test_exclusion_breaks_window(self):
        from video_composer.vision import plan_batches
        a = Source(Path("a.mp4"), 1, 1, 900, True, "a"*64)
        rules = dict(exclude=[dict(sha256=a.sha256, start_s=2, end_s=9)])
        for batch in plan_batches([a], allowed=True, rules=rules):
            self.assertTrue(max(batch.samples) < 60 or min(batch.samples) >= 270)

    def test_two_angles_and_distinct_actions(self):
        from video_composer.vision_select import select_events
        a, b = (Source(Path(x+".mp4"), 1, 1, 400, True, x*64) for x in "ab")
        rules = dict(offsets={a.sha256: 0, b.sha256: -1})
        rows = [row(a, "jump", 0, 100, 1), row(b, "jump", 30, 130, 2),
                row(b, "turn", 30, 130, 3)]
        result, audit = select_events([a,b], rows, "jumps", 200, rules, [])
        self.assertEqual(audit["r2"]["reason"], "duplicate")
        self.assertEqual([c.action for c in result.trace.intervals], ["jump","turn"])

    def test_all_trace_links_resolve(self):
        self.media()
        self.run_to_cut(self.args())
        attempt = self.root/"job"/"attempt-001"
        scene = json.loads((attempt/"selection-trace.json").read_text())["scenes"][0]
        events = json.loads((attempt/"vision-observations.json").read_text())["events"]
        self.assertEqual(scene["model"], "fixture")
        self.assertTrue(set(scene["evidence_ids"]) <= {r["id"] for r in events})
        self.assertGreater(len(scene["evidence_ids"]), 1)
        self.assertEqual(scene["timeline_out_frame"], 1800)

    def test_no_jump_from_pattern_or_camera_motion(self):
        from video_composer.vision_select import select_events
        a = Source(Path("a.mp4"), 1, 1, 400, True, "a"*64)
        rows = [dict(row(a,"jump",0,100,1), signs=["airborne","landing","movement"]),
                dict(row(a,"fall",110,220,2), signs=["shake","people"])]
        result, audit = select_events([a], rows, "fun", 100, {}, [])
        self.assertIsNone(result.cut_list)
        self.assertEqual(audit["r1"]["reason"], "unconfirmed_action")
        self.assertEqual(audit["r2"]["reason"], "unconfirmed_action")

    def test_overview_shares_time_between_long_sources(self):
        from video_composer.vision_select import select_events
        catalog = [Source(Path(x+".mp4"), 1, 1, 1800, True, x*64) for x in "abc"]
        rows = [row(source, "other", 0, 1800, i) for i,source in enumerate(catalog)]
        result, _ = select_events(catalog, rows, "overview", 1800, {}, [])
        self.assertEqual(len(result.cut_list.sources), 3)
        self.assertEqual(sum(s.duration_frames for s in result.cut_list.scenes), 1800)
        self.assertTrue(all(30 <= s.duration_frames <= 600 for s in result.cut_list.scenes))

    def test_single_frame_does_not_become_a_shot(self):
        from video_composer.vision_select import select_events
        a = Source(Path("a.mp4"), 1,1,900,True,"a"*64)
        result, _ = select_events([a], [row(a,"jump",0,1,1),row(a,"other",30,300,2)],"jumps",180,{},[])
        self.assertEqual(len(result.cut_list.scenes), 1)
        self.assertEqual(result.cut_list.scenes[0].source_in_frame, 30)

    def test_pocket_across_chunk_boundary_outside_scored_peak(self):
        from video_composer.quality import motion_cues, SIZE
        from video_composer.vision_select import select_events
        a = Source(Path("long.mp4"), 1, 1, 3600, True, "a"*64)
        light, dark = bytes([135])*SIZE, bytes(SIZE)
        spans = []
        with patch("subprocess.check_output", side_effect=[light*358+dark*2, dark*2+light*358]):
            list(motion_cues("ffmpeg", a, dark_spans=spans))
        self.assertEqual(len(spans), 1)
        self.assertLessEqual(spans[0][0], 1790)
        self.assertGreaterEqual(spans[0][1], 1810)
        rows = [dict(row(a, "panorama", 0, 3600, 1), dark_spans=spans),
                dict(row(a, "jump", 1600, 1900, 2), dark_spans=spans)]
        result, audit = select_events([a], rows, "fun", 1800, {}, [])
        self.assertEqual(audit["r2"]["reason"], "obscured_action")
        self.assertTrue(all(s.source_out_frame <= 1790 or s.source_in_frame >= 1810
                            for s in result.cut_list.scenes))
        self.assertEqual(sum(s.duration_frames for s in result.cut_list.scenes), 1800)

    def test_activity_brief_does_not_treat_fun_as_a_person(self):
        from video_composer.vision_select import topic_constraints
        _, _, wanted = topic_constraints("fun jumps falls spins and reactions", {})
        self.assertTrue({"jump", "fall", "spin"} <= wanted)
        self.assertEqual(topic_constraints("only jumps", {})[1], {"jump"})
        self.assertEqual(topic_constraints("exclude jumps, fun", {})[0], {"jump"})
        with self.assertRaisesRegex(VisionError, "unsupported_constraint"):
            topic_constraints("Person1 jumps", {})

    def test_shortfall_counts_feasible_duration_instead_of_zero(self):
        from video_composer.vision_select import select_events
        src = Source(Path("s.mp4"), 1, 1, 500, True, "a"*64)
        observations = [row(src, "jump", 40, 140, 1), row(src, "spin", 280, 370, 2)]
        result, _ = select_events([src], observations, "fun", 220, {}, [])
        self.assertIsNone(result.cut_list)
        self.assertEqual(result.shortfall.available_frames, 190)
        self.assertEqual(result.shortfall.missing_frames, 30)

    def test_bounded_context_preserves_cores_and_prohibited_ranges(self):
        from video_composer.vision_select import select_events
        src = Source(Path("s.mp4"), 1, 1, 500, True, "a"*64)
        observations = [dict(row(src, "ski", 60, 120, 1), dark_spans=[(0,55)]),
                        row(src, "other", 150, 210, 2), row(src, "spin", 240, 290, 3)]
        rules = dict(exclude=[dict(sha256=src.sha256, start_s=7.2, end_s=7.8)])
        result, audit = select_events([src], observations, "fun", 210, rules, [])
        self.assertIsNotNone(result.cut_list)
        clips = {e.asset_id:(e.source_in_frame,e.source_out_frame) for e in result.trace.intervals}
        self.assertEqual(clips["r3"], (240,290))
        self.assertGreaterEqual(clips["r1"][0], 55)
        self.assertLessEqual(clips["r2"][1], 216)
        self.assertLessEqual(clips["r1"][1], clips["r2"][0])
        self.assertEqual(40, sum(sum(a.get("context_frames", [0,0])) for a in audit.values()))
        self.assertEqual(210,sum(b-a for a,b in clips.values()))
        result, _ = select_events([src], observations, "only ski", 65, {}, [])
        self.assertIsNone(result.cut_list)

    def test_context_never_turns_a_single_photo_into_an_event(self):
        from video_composer.vision_select import select_events
        src = Source(Path("s.mp4"), 1, 1, 500, True, "a"*64)
        observations = [row(src, "ski", 100, 145, 1), row(src, "jump", 150, 151, 2)]
        result, _ = select_events([src], observations, "fun", 90, {}, [])
        self.assertIsNone(result.cut_list)
        self.assertEqual(result.shortfall.available_frames, 80)

    def test_consistent_dense_descriptions_supply_ordinary_footage_only(self):
        from video_composer.vision import VisionBatch, bind, supported_shots
        src = Source(Path("s.mp4"), 1, 1, 600, True, "a"*64)

        def descriptions(frames, kinds, number=1):
            ids = [f"p{i+1}" for i in range(len(frames))]
            rows = [event([key], kind) for key,kind in zip(ids,kinds)]
            return list(bind(VisionBatch(src, 0, frames), dict(events=rows, seen=ids), number))

        close = (0,15,30,45)
        group = descriptions(close, ["ski"]*4)
        shot, = supported_shots(group)
        self.assertEqual((shot["start"],shot["end"]), (0,46))
        self.assertEqual(shot["ids"], [r["id"] for r in group])
        self.assertFalse(list(supported_shots(group[:2]+descriptions(close, ["ski"]*4, 2)[2:])))
        self.assertFalse(list(supported_shots(descriptions((0,240,480), ["ski"]*3))))
        self.assertFalse(list(supported_shots(descriptions(close, ["jump"]*4))))
        self.assertFalse(list(supported_shots(descriptions(close, ["ski","other","ski","ski"]))))
        group[1]["signs"].append("obscured")
        self.assertFalse(list(supported_shots(group)))

    def test_per_picture_provider_builds_an_edit_with_raw_evidence_links(self):
        self.media()
        def label_each(data):
            return dict(seen=data["seen"], events=[event([key], "ski") for key in data["seen"]])
        self.server.change = label_each
        with patch("video_composer.vision.refine_windows",
                   side_effect=lambda src, *_: range(0, src.duration_frames, 15)):
            cut = self.run_to_cut(self.args(theme="ski"))
        self.assertEqual(cut["target_frames"],1800)
        attempt = self.root/"job"/"attempt-001"
        trace = json.loads((attempt/"selection-trace.json").read_text())
        raw = json.loads((attempt/"vision-observations.json").read_text())["events"]
        self.assertTrue(all(r["end"]-r["start"]==1 for r in raw))
        for scene in trace["scenes"]:
            self.assertTrue(scene["candidate_id"].startswith("series-"))
            self.assertGreaterEqual(len(scene["evidence_ids"]),3)
            self.assertTrue(set(scene["evidence_ids"]) <= {r["id"] for r in raw})

    def test_action_context_preserves_core_and_recovers_ending(self):
        from video_composer.vision_select import select_events, trace_events
        from types import SimpleNamespace
        a, b = [Source(Path(f"{x}.mp4"), 1, 1, 960, True, x*64) for x in "ab"]
        rows = [dict(row(a, "fall", 160, 230, 1), signs=["people", "down"]),
                row(b, "panorama", 0, 500, 2)]
        result, audit = select_events([a,b], rows, "fun", 470, {}, [])
        self.assertEqual([(s.source_in_frame, s.source_out_frame) for s in result.cut_list.scenes],
                         [(40,350),(0,160)])
        details = trace_events(result, audit, rows, SimpleNamespace(model="example", revision="1"))
        self.assertEqual(details["r1"]["context_frames"], [120,120])
        self.assertEqual((audit["r1"]["start"], audit["r1"]["end"]), (160,230))
        self.assertEqual(details["r1"]["evidence_ids"], ["r1"])
        self.assertEqual(audit["r2"]["reason"], "trimmed")
        audit["r1"]["context_frames"][0] -= 1
        with self.assertRaisesRegex(VisionError, "truncated_action"):
            trace_events(result, audit, rows, SimpleNamespace(model="example", revision="1"))

    def test_action_context_respects_pins_dark_exclusions_and_other_actions(self):
        from video_composer.vision_select import select_events
        a, b = [Source(Path(f"{x}.mp4"), 1, 1, 1000, True, x*64) for x in "ab"]
        rows = [dict(row(a, "spin", 90, 150, 1), signs=["people","rotation"], dark_spans=[(0,75)]),
                row(a, "jump", 210, 280, 2), row(b, "panorama", 0, 900, 3)]
        rules = dict(exclude=[dict(sha256=a.sha256, start_s=10, end_s=11)])
        result, _ = select_events([a,b], rows, "fun", 560, rules, [Moment(a.sha256,160,200)])
        clips = {s.asset_id:(s.source_in_frame,s.source_out_frame) for s in result.trace.intervals}
        self.assertEqual(clips["r1"], (75,160))
        self.assertEqual(clips["keep-0"], (160,200))
        self.assertEqual(clips["r2"], (200,300))
        self.assertEqual(sum(end-start for start,end in clips.values()),560)
        result, _ = select_events([a,b],rows,"fun",560,dict(forbid=["travel"]),[])
        self.assertEqual([(s.source_in_frame,s.source_out_frame) for s in result.trace.intervals
                          if s.source == a], [(90,150),(210,280)])
        result, _ = select_events([a,b],rows,"fun",560,{},[])
        self.assertEqual(sorted((s.source_in_frame,s.source_out_frame) for s in result.trace.intervals
                                if s.source == a), [(75,210),(210,340)])

    def test_action_context_uses_surplus_only_and_leaves_reactions_intact(self):
        from video_composer.vision_select import select_events
        a = Source(Path("a.mp4"), 1, 1, 960, True, "a"*64)
        rows = [row(a, "jump", 10, 70, 1), dict(row(a,"people",180,270,2),reaction=True),
                row(a,"ski",300,510,3),dict(row(a,"other",100,101,4),signs=["obscured"])]
        result, _ = select_events([a], rows,"fun",360,{},[])
        shots = {c.asset_id:(c.source_in_frame,c.source_out_frame) for c in result.trace.intervals}
        self.assertEqual(shots, {"r1":(0,100),"r2":(180,270),"r3":(300,470)})
        short, _ = select_events([a],rows[:1],"fun",90,{},[])
        self.assertIsNone(short.cut_list)
        self.assertEqual(short.shortfall.available_frames,60)

    def test_action_sampling_keeps_one_pass_per_source_before_extra_calls(self):
        from video_composer.archive import read
        from video_composer.sampling import LocalEventCue
        self.media()
        args = self.args(theme="jumps") + ["--vision-sampling","action"]
        # 24 batches per 60 s source, two probes, then two refinements.
        args[args.index("--vision-max-calls")+1] = "52"
        def cues(ffmpeg, src, **kwargs):
            return [LocalEventCue(src.resolved_path,n) for n in (185,360)]
        with patch("video_composer.quality.motion_cues",side_effect=cues):
            self.run_to_cut(args)
        schedule = read(self.root/"job"/"attempt-001"/"vision-sampling.json")
        self.assertEqual(schedule["minimum_calls"],50)
        self.assertEqual(len(schedule["refined"]),2)
        self.assertEqual(len({r["sha256"] for r in schedule["refined"]}),2)
        self.assertGreater(len(schedule["denied"]),0)
        self.assertEqual(len(self.server.requests),52)

    def test_shared_batch_boundary_keeps_ordinary_views_around_a_jump(self):
        from video_composer.vision_select import select_events
        a,b = [Source(Path(f"{x}.mp4"),1,1,1200,True,x*64) for x in "ab"]
        rows = [row(a,"panorama",0,376,1),row(a,"jump",375,451,2),
                row(a,"panorama",390,1200,3),row(b,"panorama",0,1200,4)]
        result, audit = select_events([a,b],rows,"jumps",1800,{},[])
        self.assertIsNotNone(result.cut_list)
        shots = {c.asset_id:(c.source_in_frame,c.source_out_frame) for c in result.trace.intervals}
        self.assertEqual(shots["r2"], (315,511))
        self.assertEqual(audit["r2"]["context_frames"], [60,60])
        self.assertEqual(sum(end-start for start,end in shots.values()),1800)
        views = [(start,end) for key,(start,end) in shots.items()
                 if key.startswith(("r1-part","r3-part"))]
        self.assertTrue(views)
        self.assertTrue(all(end<=315 or start>=511 for start,end in views))

    def test_overlapping_panorama_cannot_suppress_or_duplicate_a_second_action(self):
        from video_composer.vision_select import select_events
        src = Source(Path("a.mp4"),1,1,600,True,"a"*64)
        rows = [row(src,"panorama",0,600,1),row(src,"jump",150,210,2),
                row(src,"spin",280,380,3)]
        result, audit = select_events([src],rows,"fun",600,{},[])
        intervals = sorted((c.source_in_frame,c.source_out_frame) for c in result.trace.intervals)
        self.assertEqual(intervals[0][0],0)
        self.assertEqual(intervals[-1][1],600)
        self.assertTrue(all(a[1]==b[0] for a,b in zip(intervals,intervals[1:])))
        self.assertEqual({c.action for c in result.trace.intervals},{"jump","spin","panorama"})
        self.assertEqual(audit["r2"]["context_frames"],[60,25])

    def test_overlapping_filler_is_not_recovered_at_the_expense_of_an_ending(self):
        from video_composer.vision_select import select_events
        a,b = [Source(Path(f"{x}.mp4"),1,1,1200,True,x*64) for x in "ab"]
        rows = [dict(row(a,"fall",300,376,1),signs=["people","down"]),
                row(a,"ski",375,421,2),row(b,"panorama",0,600,3)]
        result, audit = select_events([a,b],rows,"fun",480,{},[])
        self.assertEqual(audit["r1"]["context_frames"],[120,120])
        self.assertEqual(len(result.cut_list.scenes),2)
