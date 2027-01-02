"""Release checks use synthetic sources and local fixtures only."""

import io
import json
import os
import re
import runpy
import shlex
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from video_composer import preflight
from video_composer.openshot_cli import OpenShotCLI
from video_composer.pipeline import ComposeRequest

ROOT = Path(__file__).resolve().parents[1]


class ReleaseTests(unittest.TestCase):
    def test_language_check_applies_to_public_markdown_only(self):
        with patch.object(sys, "path", sys.path.copy()), patch.object(sys, "dont_write_bytecode", True):
            package = runpy.run_path(str(ROOT / "scripts" / "package-release"))
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            for directory in ("docs", "reference", "tests"):
                (root / directory).mkdir()
            guides = ("README.md", "docs/agent-guide.md", "reference/README.md")
            (root / "release-files.txt").write_text(
                "\n".join([*guides, "release-files.txt", "tests/example.py"]), encoding="utf-8"
            )
            for guide in guides:
                (root / guide).write_text("# Film guide — café footage 🎬\n", encoding="utf-8")
            (root / "tests/example.py").write_text('brief = "прыжки"\n', encoding="utf-8")
            (root / "docs/private.md").write_text("Заметки", encoding="utf-8")
            package["build"](root)
            for guide in guides:
                with self.subTest(guide=guide):
                    path = root / guide
                    original = path.read_text(encoding="utf-8")
                    path.write_text(original + "\nОтбор кадров\n", encoding="utf-8")
                    with self.assertRaises(ValueError) as error:
                        package["build"](root)
                    self.assertIn(f"Cyrillic text in {guide} at line 3", str(error.exception))
                    self.assertNotIn("Отбор кадров", str(error.exception))
                    path.write_text(original, encoding="utf-8")

    def test_packaged_text_has_no_personal_paths_or_credential_markers(self):
        # Keep failure output safe to share. These patterns supplement manual review.
        markers = {
            "user or volume path": r"(?i)(?:/(?:Users|home|Volumes)/|[a-z]:[\\/]+Users[\\/]+)[^/\s\\]+",
            "email address": r"(?i)[\w.+-]+@[\w.-]+\.[a-z]{2,}\b",
            "private key": r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----",
            "access token": r"\b(?:gh[pousr]_|github_pat_|sk-(?:proj-)?|xox[baprs]-)[\w-]{20,}",
        }
        with patch.object(sys, "path", sys.path.copy()), patch.object(sys, "dont_write_bytecode", True):
            package = runpy.run_path(str(ROOT / "scripts" / "package-release"))
        for name, data in package["source_files"](ROOT):
            text = data.decode("utf-8")
            for label, pattern in markers.items():
                match = re.search(pattern, text)
                if match:
                    line = text.count("\n", 0, match.start()) + 1
                    self.fail(f"Review {label} in {name} at line {line}")

    def test_default_paths_and_absolute_search(self):
        with tempfile.TemporaryDirectory() as folder:
            tool = Path(folder).resolve() / "ffmpeg"
            tool.touch(mode=0o700)
            with patch.dict(os.environ, {"PATH": ".:" + str(tool.parent), "VC_TEST": ""}):
                self.assertEqual(preflight._executable("VC_TEST", "ffmpeg", "fallback"), str(tool))
                os.environ["PATH"] = "."
                self.assertEqual(preflight._executable("VC_TEST", "ffmpeg", "fallback"), "fallback")
                os.environ["VC_TEST"] = "/custom/app"
                self.assertEqual(preflight._executable("VC_TEST", "ffmpeg", "fallback"), "/custom/app")
            request = ComposeRequest(tool.parent, tool.parent, 60)
            self.assertEqual(request.ffmpeg_path, preflight.DEFAULT_FFMPEG)
            self.assertEqual(request.ffprobe_path, preflight.DEFAULT_FFPROBE)
            self.assertEqual(request.openshot_path, preflight.DEFAULT_OPENSHOT)

    def test_batches_have_local_aliases_and_reuse_previous_imports(self):
        batches = []

        def call(*args, session_id):
            ops = json.loads(Path(args[3][1:]).read_text())
            batches.append((args[-1] == "--dry-run", ops))
            return {"data": [{"id": "id1", "path": "/clips/first.mov"}]}

        adapter = OpenShotCLI("/unused")
        scenes = [
            dict(
                source_path="/clips/first.mov" if i != 10 else "/clips/second.mov",
                source_start_frame=i * 30,
                source_end_frame=i * 30 + 30,
                timeline_start_frame=i * 30,
            )
            for i in range(12)
        ]
        with patch.object(adapter, "call", side_effect=call):
            adapter._apply_scenes("s", 42, scenes)
        self.assertEqual([x for x, _ in batches], [True, False, True, False])
        self.assertEqual(batches[0][1], batches[1][1])
        self.assertEqual(batches[2][1], batches[3][1])
        second = batches[-1][1]
        self.assertEqual(len(second), 3)
        self.assertEqual(second[0]["params"]["path"], "/clips/second.mov")
        self.assertEqual(second[2]["params"]["file_id"], "id1")
        self.assertEqual(second[2]["params"]["position"], 11)
        with patch.object(adapter, "call", return_value={"data": []}):
            with self.assertRaisesRegex(RuntimeError, "confirm every imported"):
                adapter._apply_scenes("s", 42, scenes)

    def test_source_archive_is_reproducible_complete_and_private(self):
        with patch.object(sys, "path", sys.path.copy()), patch.object(sys, "dont_write_bytecode", True):
            package = runpy.run_path(str(ROOT / "scripts" / "package-release"))
        payload = package["build"](ROOT)
        self.assertEqual(payload, package["build"](ROOT))
        with zipfile.ZipFile(io.BytesIO(payload)) as bundle:
            self.assertIsNone(bundle.testzip())
            names = {name.split("/", 1)[1] for name in bundle.namelist()}
            notice = bundle.read(package["NAME"] + "/LICENSE")
            self.assertEqual(notice, (ROOT / "LICENSE").read_bytes())
            self.assertTrue(notice.startswith(b"MIT License\n"))
            for guide in ("CONTRIBUTING.md", "docs/ARCHITECTURE.md", "docs/CONFIGURATION.md"):
                self.assertEqual(bundle.read(package["NAME"] + "/" + guide), (ROOT / guide).read_bytes())
            self.assertEqual(
                {name for name in names if name.startswith("reference/")},
                {"reference/README.md"},
            )
            self.assertEqual(
                bundle.read(package["NAME"] + "/AGENTS.md"),
                (ROOT / "docs" / "agent-guide.md").read_bytes(),
            )
            for pattern in [
                "src/video_composer/*.py",
                "src/video_composer/*.swift",
                "tests/*.py",
                "scripts/*",
            ]:
                for path in ROOT.glob(pattern):
                    if path.is_file() and not path.name.startswith("."):
                        self.assertIn(path.relative_to(ROOT).as_posix(), names)
            for name in names:
                self.assertNotIn(" ", name)
                self.assertNotIn(
                    name.split("/")[0], {".planning", ".git", ".gsd", ".codex"}
                )
                item = bundle.getinfo(package["NAME"] + "/" + name)
                if name.startswith("scripts/"):
                    self.assertTrue((item.external_attr >> 16) & 0o111)
                if name.endswith(".md"):
                    text = bundle.read(item).decode()
                    for target in re.findall(r"\]\(([^)#]+)", text):
                        if "://" not in target:
                            self.assertIn((Path(name).parent / target).as_posix(), names)

    def test_trip_recovery_package(self):
        with patch.object(sys, "path", sys.path.copy()), patch.object(sys, "dont_write_bytecode", True):
            package = runpy.run_path(str(ROOT / "scripts" / "package-release"))
        with tempfile.TemporaryDirectory(prefix="trip-") as folder:
            root = Path(folder).resolve()
            release = root / package["NAME"]
            with zipfile.ZipFile(io.BytesIO(package["build"](ROOT))) as bundle:
                manifest = (ROOT / "release-files.txt").read_text().splitlines()
                self.assertEqual(manifest, sorted(set(manifest)))
                self.assertCountEqual(bundle.namelist(), [f"{release.name}/{name}" for name in
                                                           [*manifest, "AGENTS.md"]])
                self.assertIn("src/video_composer/recovery.py", manifest)
                self.assertFalse(any(name.endswith((".json", ".mp4", ".mov", ".osp")) for name in manifest))
                bundle.extractall(root)
                mode = bundle.getinfo(f"{release.name}/scripts/trip").external_attr >> 16
                (release / "scripts/trip").chmod(mode & 0o777)

            # A deterministic ffprobe stand-in keeps this package check independent of native tools.
            probe = root / "probe"
            probe.write_text(
                "#!/bin/sh\n"
                'if [ "$1" = "-version" ]; then echo fixture; exit 0; fi\n'
                """echo '{"streams":[{"codec_type":"video","duration":"65"}]}'\n"""
            )
            probe.chmod(0o700)
            source, job = root / "clips", root / "job"
            clip = source / "day-1/clip.mov"
            clip.parent.mkdir(parents=True)
            clip.write_bytes(b"synthetic clip")
            env = dict(HOME=str(root), PATH=os.defpath, VC_FFPROBE=str(probe))
            for reused, args in enumerate((["--source", str(source), "--work", str(job)],
                                           ["--resume", str(job)])):
                result = subprocess.run(["scripts/trip", *args, "--index-only"], cwd=release, env=env,
                                        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                report = json.loads((job / "run-report.json").read_text())
                self.assertEqual(json.loads(result.stdout), report)
                self.assertEqual(report["status"], "indexed")
                self.assertEqual(shlex.split(report["resume"]), ["scripts/trip", "--resume", str(job)])
                self.assertEqual(report["processing"]["indexed"], [str(clip)])
                self.assertEqual(report["counts"]["probes_reused"], reused)
            self.assertEqual(list(root.rglob("trip.json")), [job / "trip.json"])
            self.assertFalse(list(job.glob("attempt-*")))

            instructions = {
                "trip-jobs": ("scripts/trip --resume", "300 seconds", "archive_unavailable",
                              "codex_usage_limit", "pending-cut.json", "export-state.json",
                              "export_unconfirmed", "job_id", "missing_frames", "--summary"),
                "vision": ("vision_unavailable", "300 seconds", "--vision-approval",
                           "budget_exhausted", "--vision-reuse"),
                "development": ("VC_NATIVE=1", "VC_LARGE=1", "test_large_unattended_export"),
            }
            for guide, terms in instructions.items():
                text = (release / "docs" / f"{guide}.md").read_text()
                for term in terms:
                    self.assertTrue(term in text, f"Missing {term} in {guide}.md")

    def test_manifest_rejects_links_and_non_source_material(self):
        package = runpy.run_path(str(ROOT / "scripts" / "package-release"))
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            manifest = root / "release-files.txt"
            manifest.write_text("README.md\nrelease-files.txt\n")
            (root / "README.md").symlink_to(ROOT / "README.md")
            with self.assertRaises(ValueError):
                package["build"](root)
            (root / "vacation.mp4").write_text("private")
            manifest.write_text("release-files.txt\nvacation.mp4\n")
            with self.assertRaises(ValueError):
                package["build"](root)
            (root / "reference").mkdir()
            (root / "reference" / "notes.md").write_text("private")
            manifest.write_text("reference/notes.md\nrelease-files.txt\n")
            with self.assertRaisesRegex(ValueError, "Invalid release path"):
                package["build"](root)
