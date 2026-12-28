"""Revision and readback checks for addressable, versioned edits."""

from __future__ import annotations

from pathlib import Path
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from video_composer import edits
from video_composer.archive import TripCache, read
from video_composer.preflight import DEFAULT_FFMPEG, DEFAULT_FFPROBE, DEFAULT_OPENSHOT
from video_composer.openshot_cli import OpenShotCLI
from video_composer.verify import hash_file

if __package__:
    from .fixtures import create_media
else:
    from fixtures import create_media


class EditTests(unittest.TestCase):
    def test_empty_gaps_and_shortening(self):
        clips = [edits.Clip("a", "a", 1, 0, 100, 200), edits.Clip("b", "b", 1, 100, 0, 200)]
        self.assertEqual(
            list(edits.free_ranges(10, 100, [(20, 50), (35, 55), (76, 83)])), [(10, 20), (55, 76), (83, 100)]
        )
        result = edits.change(clips, "shorten", 1, 50)
        self.assertEqual((result[0].start, result[0].end, result[1].position), (100, 150, 50))
        self.assertEqual(clips[1].position, 100)
        with self.assertRaises(ValueError):
            edits.change(clips[:1], "remove", 1)
        with self.assertRaises(ValueError):
            edits.change(clips, "shorten", 1, 130)

    def test_stale_file_rejected_before_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "input.osp"
            path.write_bytes(b"before")
            expected = hash_file(path)
            path.write_bytes(b"after")
            with patch.object(edits, "OpenShotCLI") as editor, self.assertRaisesRegex(ValueError, "changed"):
                edits.edit(path, expected, "remove", 2)
            editor.assert_not_called()

    @unittest.skipUnless(os.environ.get("VC_NATIVE") == "1", "requires VC_NATIVE=1")
    def test_manual_change_preserved_across_all_four_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            folder = root / "clips"
            destinations = root / "projects"
            destinations.mkdir()
            files = [
                create_media(
                    DEFAULT_FFMPEG, folder / f"{label}.mp4", with_audio=True, duration_seconds=4, color=color
                )
                for label, color in (("family", "blue"), ("ski", "red"), ("mountain", "green"))
            ]
            (root / "job").mkdir()
            cache = TripCache(root / "job")
            cache.index(folder, DEFAULT_FFPROBE)
            index = root / "job" / "index.json"
            project = destinations / "movie.osp"
            adapter = OpenShotCLI(DEFAULT_OPENSHOT)
            adapter.create_project(
                [
                    dict(
                        source_path=str(path),
                        timeline_start_frame=90 * i,
                        source_start_frame=0,
                        source_end_frame=90,
                    )
                    for i, path in enumerate(files[:2])
                ],
                project,
            )
            old = hash_file(project)
            session = adapter.start_session(project)
            try:
                clips = edits.linear(adapter.read_timeline_from_session(session))
                first = clips[0].id
                adapter.call(
                    "clip",
                    "set",
                    first,
                    "--json",
                    json.dumps({"volume": 0.5, "title": "manual"}),
                    session_id=session,
                )
                adapter.call("project", "save", str(project), "--overwrite", session_id=session)
            finally:
                adapter.stop_session(session, discard=True)
            with self.assertRaisesRegex(ValueError, "changed"):
                edits.edit(project, old, "remove", 2)
            history = {}
            for action, number, count, query, expected in [
                ("shorten", 2, 45, None, 135),
                ("replace", 2, 45, "mountain", 135),
                ("insert", 1, 30, "ski", 165),
                ("remove", 2, None, None, 135),
            ]:
                state = edits.inspect(project)
                history[project] = state["revision"]
                report = edits.edit(
                    project, state["revision"], action, number, count=count, index=index, query=query
                )
                self.assertEqual(report["actual_frames"], expected)
                project = Path(report["osp_path"])
                history[Path(report["mp4_path"])] = report["mp4_sha256"]
                self.assertEqual(read(project.parent / "changes.json")["action"], action)
                self.assertEqual({p: hash_file(p) for p in history}, history)
                session = adapter.start_session(project)
                try:
                    clip = adapter._data(adapter.call("clip", "get", first, session_id=session))
                    self.assertEqual(clip["title"], "manual")
                    self.assertEqual(clip["volume"]["Points"][0]["co"]["Y"], 0.5)
                finally:
                    adapter.stop_session(session)
