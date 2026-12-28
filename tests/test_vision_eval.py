"""Closed labels must never enter the trip selection path."""
from pathlib import Path
import unittest
from video_composer.action import Take
from video_composer.vision_eval import compare_cuts, score_events


def take(letter, start=0, end=100):
    return Take(Path("check.mp4"), letter*64, start, end)


class VisionEval(unittest.TestCase):
    def test_distinguish_crop_reorder_replace_and_no_input(self):
        a, b = take("a"), take("b")
        self.assertEqual(compare_cuts([a,b], [b,a])["reordered"], 2)
        self.assertEqual(compare_cuts([a,b], [a,take("b",1)])["trimmed"], 1)
        self.assertEqual(compare_cuts([a,b], [a,take("c")])["replaced"], 1)
        self.assertTrue(compare_cuts([a,b], [a,b])["identical"])

    def test_score_by_event_not_by_angle(self):
        labels = dict(events=[dict(id=letter, action="jump", views=[
            dict(sha256=letter*64, start=1, peak=50, end=90)]) for letter in "abc"])
        labels["events"][0]["views"].append(dict(sha256="d"*64, start=0, peak=50, end=100))
        obs = [dict(sha256=l*64, start=10, end=70, action="jump") for l in "ab"]
        clips = [take("a"),take("b",30,80),take("d")]
        scored = score_events(clips, labels, obs, [])
        self.assertEqual(scored["recognized"], [2,3])
        self.assertEqual(scored["complete"], [1,3])
        self.assertEqual(scored["duplicates"], 1)
        self.assertIsNone(score_events(clips, {}, None, [])["recognized"])
        self.assertIsNone(score_events(clips, {}, [], [])["complete"])

    def test_only_count_false_fall_when_its_frames_are_selected(self):
        labels = dict(negative=[dict(sha256="a"*64, start=0, end=120, forbidden=True, kind="pocket")])
        obs = [dict(sha256="a"*64, start=10, end=35, action="fall")]
        result = score_events([take("a", 70, 110)], labels, obs, [])
        self.assertEqual(result["false_falls"], 1)
        self.assertEqual(result["false_selected"], 0)
        self.assertEqual(result["violations"], 1)
        self.assertIsNone(score_events([], {}, [], [])["false_falls"])
        self.assertIsNone(score_events([], labels, None, [])["false_selected"])

    def test_even_unused_source_must_still_match(self):
        import tempfile
        from video_composer.vision_eval import checked_sources
        from video_composer.verify import hash_file
        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp)/"input.mp4"
            clip.write_bytes(b"v1")
            sha = hash_file(clip)
            index = dict(files=[dict(status="indexed", path=str(clip), sha256=sha, duration_frames=1)])
            self.assertEqual(checked_sources(index), {sha: 1})
            clip.write_bytes(b"v2")
            self.assertRaises(ValueError, checked_sources, index)

    def test_identical_cut_can_have_evidence_or_no_analysis(self):
        from video_composer.vision_eval import explain_edit
        clip = take("a")
        selected = dict(sha256=clip.sha256, selected_start=0, selected_end=100, reason="selected",
                        action="ski", scores={"theme":10}, evidence_ids=["b1-e1"], context_frames=[3, 4])
        no_model = explain_edit([clip], [clip], {}, {})
        ranked = explain_edit([clip], [clip], {"c":selected}, {"analysis_status":"cache"})
        self.assertEqual(no_model["impact"], "no_analysis")
        self.assertEqual(ranked["impact"], "scored_same_edit")
        self.assertEqual(ranked["selection"][0]["evidence_ids"], ["b1-e1"])
        self.assertEqual(ranked["selection"][0]["context_frames"], [3, 4])
        changed = explain_edit([take("b")], [clip], {"c":selected}, {"analysis_status":"fresh"})
        self.assertEqual(changed["impact"], "changed_edit")

    def test_near_peak_sampling_and_recovery_are_separate(self):
        labels = dict(events=[dict(id=letter, action="spin", views=[
            dict(sha256=letter*64, start=0, peak=60, end=105)]) for letter in "abc"])
        samples = [dict(sha256=letter*64, frames=[pos]) for letter,pos in zip("abc",[70,71,60])]
        clips = [take("a",40,105),take("b",0,61),take("b",61,105),take("c",0,105)]
        scored = score_events(clips, labels, [], samples)
        self.assertEqual(scored["near_peak"], [2,3])
        self.assertEqual(scored["recovery"], [2,3])
        self.assertEqual(scored["complete"], [1,3])
        self.assertIsNone(score_events(clips,labels,None,[])["near_peak"])
