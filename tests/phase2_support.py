"""Offline acceptance harness shared by native and process-free runs."""

from __future__ import annotations

from contextlib import ExitStack, redirect_stdout, redirect_stderr
from dataclasses import replace
from datetime import date
import io
import json
from pathlib import Path
from unittest.mock import Mock, patch

from video_composer import cli, pipeline, review
from video_composer.outfits import LocalObservation
from video_composer.model import Source
from video_composer.verify import hash_file
from video_composer.sampling import AnnotatedEvent, LocalEventCue

THEME = "больше семьи и гор, убрать дорогу и повторы"


class OfflineReview:
    """Respond to the anonymous samples only. No scoring annotations are visible."""

    def __init__(self, scenario):
        self.scenario = scenario
        self.prompts = []

    def __call__(self, argv, **kwargs):
        if argv[-1] == "--version":
            return Mock(returncode=0, stdout="codex 9.9")
        if argv[-1] == "--help":
            return Mock(returncode=0, stdout=" ".join(review.REQUIRED_CODEX_OPTIONS))
        assert argv[0] == "/usr/bin/sandbox-exec"
        payload = json.loads(kwargs["input"])
        self.prompts.append(payload)
        batch = payload["assets"]
        assert 1 <= len(batch) <= 12
        assert set(payload) == {"assets", "analysis_brief"}
        assert all(set(row) == {"asset_id", "image", "relative_time_ms"} for row in batch)
        assert all(Path(kwargs["cwd"], row["image"]).is_file() for row in batch)
        items = []

        def add(row, event, start, end, tags, stability=1.0):
            items.append(
                dict(
                    asset_id=row["asset_id"],
                    event_id=event,
                    in_ms=start,
                    out_ms=end,
                    tags=tags,
                    action=event,
                    complete=True,
                    stability=stability,
                    reaction=False,
                    visible_continuation_of=None,
                )
            )

        for row in batch:
            # The synthetic device streams have a fixed order. Dense has 3x3
            # batches and sparse one per source, with the same event responses.
            n = len(self.prompts) - 1
            camera = n // 3 if n < 9 else n - 9
            t = row["relative_time_ms"]
            if camera == 0 and t == 0:
                add(row, "panorama", 0, 8000, ["scenic"])
                if self.scenario != "short":
                    add(row, "family", 8000, 30000, ["family", "mountain"])
            if camera == 1 and self.scenario != "short":
                if t == 0:
                    add(row, "road", 0, 4000, ["road"])
                    add(row, "run", 8000, 32000, ["skiing"])
                if 5100 <= t < 5800:
                    add(row, "turn", 0, 5800 - t, ["turn"])
            if camera == 2 and self.scenario != "short":
                if t == 0:
                    add(row, "run", 8000, 16000, ["skiing"], 0.1)
                if t == 24000:
                    add(row, "late", 0, 6000, ["skiing", "mountain"])
        if self.scenario == "foreign":
            items = [dict(asset_id="a9999", in_ms=0, out_ms=100)]
        if self.scenario == "empty":
            items = []
        Path(argv[-1]).write_text(json.dumps({"items": items}))
        return Mock(returncode=0)


def observed(key, day, frames, *, spec):
    assert day == ("2000-01-02" if key.endswith("3") else "2000-01-01")
    for image, i in frames:
        assert image.is_file()
        tracks = ["track"]
        if key.endswith("2"):
            tracks = ["one", "two"] if i < 3 else []
        if key.endswith("3") and 63 <= i < 720:
            tracks = []
        for track in tracks:
            yield LocalObservation(
                i, (0.1, 0.1, 0.2, 0.3), track, ("torso:blue", "lower:black"), None, "moving"
            )


def invoke(case, work, tools, *, scenario="ok", brief=THEME, native=False):
    work = work.resolve()
    home, receipt = work.parent / (work.name + "-home"), work.parent / (work.name + "-receipt.json")
    home.mkdir()
    review.write_review_approval(
        receipt,
        review.ReviewApproval(
            1,
            "approved",
            "synthetic",
            "synthetic",
            "2000-01-03T00:00:00Z",
            home,
            "codex 9.9",
            review.isolation_profile_digest(),
            True,
        ),
    )
    argv = [
        "compose",
        "--source",
        str(case.source_dir),
        "--work",
        str(work),
        "--duration-seconds",
        "60",
        "--openshot",
        tools[0],
        "--ffmpeg",
        tools[1],
        "--ffprobe",
        tools[2],
        "--review-mode",
        "codex",
        "--review-codex-home",
        str(home),
        "--review-approval",
        str(receipt),
        "--outfit",
        "A=blue jacket",
    ]
    if scenario == "marker":
        brief = case.sources[0].name
    if brief:
        argv += ["--analysis-brief", brief]
    runner = OfflineReview(scenario)

    def request(**values):
        return pipeline.ComposeRequest(
            **values,
            review_runner=runner,
            sampling_annotations=tuple(AnnotatedEvent(**row) for row in case.annotations),
            local_event_cues=(LocalEventCue(str(case.sources[2]), 360),),
        )

    def probe(tool, path):
        stat = path.stat()
        return Source(
            path,
            stat.st_size,
            stat.st_mtime_ns,
            960,
            path != case.sources[1],
            capture_day=date(2000, 1, 2 if path == case.sources[2] else 1).toordinal(),
        )

    def preview(tool, path, frame, destination):
        destination.write_bytes(b"\xff\xd8\xff\xda\x00\x02\x00\xff\xd9")

    def frames(tool, source, folder):
        yield tuple((source.path, i) for i in range(960) if i % 60 < 3)

    stderr = io.StringIO()
    with ExitStack() as stack:

        def mock(obj, name, **kw):
            return stack.enter_context(patch.object(obj, name, **kw))

        mock(cli, "ComposeRequest", side_effect=request)
        mock(pipeline.VisionOutfitRunner, "run", side_effect=lambda *a, **k: tuple(observed(*a, **k)))
        # Even the executable resolved for preflight is an inert local command.
        mock(review.shutil, "which", return_value="/bin/echo")
        if not native:
            from video_composer.preflight import PreflightResult, ToolPaths

            mock(
                cli,
                "run_preflight",
                return_value=PreflightResult(case.source_dir, work, 60, None, ToolPaths(*tools), ()),
            )
            mock(review, "probe_os_isolation")
            mock(pipeline, "_probe_video", side_effect=probe)
            mock(pipeline, "_write_preview", side_effect=preview)
            mock(pipeline, "_outfit_frame_batches", side_effect=frames)
            mock(pipeline, "verify_project", return_value=[])
            mock(pipeline, "verify_movie", return_value={"actual_frames": 1800})
            mock(pipeline.subprocess, "run", side_effect=AssertionError("unexpected process"))
        adapter = None
        if not native or scenario != "ok":
            adapter = mock(pipeline, "OpenShotCLI")

            def save(rows, path):
                path.write_bytes(b"project")
                adapter.return_value._saved_sha256 = hash_file(path)

            def export(project, path, count):
                path.write_bytes(b"movie")
                adapter.return_value._exported_sha256 = hash_file(path)
                return {}

            adapter.return_value.create_project.side_effect = save
            adapter.return_value.reopen_and_export.side_effect = export
        with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
            code = cli.main(argv)
    return code, stderr.getvalue(), runner.prompts, adapter


def read(work, name):
    return json.loads((work / f"{name}.json").read_text())


def assert_success(test, work, captures):
    quality = read(work, "quality-report")
    test.assertEqual(len(captures), 12)
    test.assertEqual(quality["simulated_provider_calls"], len(captures))
    test.assertEqual(quality["real_provider_calls"], 0)
    for arm, count in (("dense", 9), ("sparse", 3)):
        row = quality[arm]
        test.assertEqual(row["evidence_kind"], "synthetic_double")
        test.assertEqual(row["real_provider_calls"], 0)
        test.assertEqual(row["simulated_provider_calls"], count)
        test.assertEqual(row["completed_batches"], count)
        test.assertTrue(row["all_batches_completed"])
        test.assertEqual(row["outfit_tp"], 3)
        test.assertGreaterEqual(row["outfit_unknown"], 1)
        test.assertEqual(row["repeated_events"], 0)
    test.assertEqual(quality["dense"]["missed_short_events"], 0)
    test.assertEqual(quality["sparse"]["missed_short_events"], 1)
    test.assertFalse(quality["decision_checks"]["missed_short_events"])
    test.assertEqual(quality["policy_decision"], "dense_default_no_actual_evidence")
    test.assertEqual(quality["quality_conclusion"], "synthetic_only_not_model_quality")
    trace = read(work, "selection-trace")["scenes"]
    cut = read(work, "cut-list")["scenes"]

    def ranges(rows):
        return [(r["source_path"], r["source_in_frame"], r["source_out_frame"]) for r in rows]

    test.assertEqual(ranges(trace), ranges(cut))
    test.assertTrue(
        any(name.endswith("03-late-finish.mp4") and start >= 720 for name, start, end in ranges(trace))
    )
    rows = read(work, "appearance-list")["appearances"]
    test.assertTrue(any(r["scene_number"] for r in rows))
    test.assertTrue(any(r["scene_number"] is None for r in rows))


def reject_cases(test, case, root, tools, native):
    for scenario, state, message in (
        ("foreign", "review_failed", "unknown evidence"),
        ("marker", "review_failed", "forbidden local marker"),
        ("short", "insufficient_allowed_material", "1560"),
        ("empty", "no_matches", "No allowed scenes"),
    ):
        with test.subTest(scenario=scenario):
            work = root / scenario
            code, error, captures, adapter = invoke(case, work, tools, scenario=scenario, native=native)
            test.assertEqual(
                code, cli.EXIT_OPENSHOT if state == "review_failed" else cli.EXIT_MATERIAL, error
            )
            test.assertIn(message, error)
            test.assertEqual(read(work, "job")["status"], state)
            adapter.assert_not_called()
            if scenario == "marker":
                test.assertEqual(captures, [])
