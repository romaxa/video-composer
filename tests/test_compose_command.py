"""Naming and handoff for the short macOS command."""

from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from video_composer import cli


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "compose"


class ComposeCommandTest(unittest.TestCase):
    def setUp(self):
        with patch.object(sys, "path", sys.path.copy()), patch.object(sys, "dont_write_bytecode", True):
            self.command = runpy.run_path(str(SCRIPT))

    def test_name_has_no_spaces_and_stays_under_movies(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            for title, expected in (("Trip  Film", "trip-film"), ("../Café / Day 2!", "cafe-day-2"),
                                    ("Зима", "film"), ("...", "film")):
                with self.subTest(title=title):
                    self.assertEqual(self.command["output_folder"](root, title), root / expected)

    def test_repeat_skips_existing_folders_and_broken_links_and_preserves_input(self):
        with TemporaryDirectory() as temp:
            home = Path(temp)
            root = home / "Movies" / "video-composer"
            (root / "family-ski").mkdir(parents=True)
            (root / "family-ski-02").symlink_to(root / "missing")
            source = home / "Family Ski"
            args = [str(SCRIPT), str(source), "60"]
            stderr = StringIO()
            with patch.object(Path, "home", return_value=home), patch.object(sys, "argv", args), \
                    patch.object(cli, "main", return_value=0) as compose, redirect_stderr(stderr):
                self.assertEqual(self.command["main"](), 0)
            command = compose.call_args.args[0]
            self.assertEqual(command[command.index("--source") + 1], str(source))
            self.assertEqual(command[command.index("--work") + 1], str(root / "family-ski-03"))
            self.assertEqual(stderr.getvalue().splitlines(), [
                "open ~/Movies/video-composer/family-ski-03/first-film.mp4",
                'open -na "OpenShot Video Editor" --args ~/Movies/video-composer/family-ski-03/first-film.osp',
            ])

    def test_failure_preserves_exit_status_without_open_commands(self):
        stderr = StringIO()
        with patch.object(sys, "argv", [str(SCRIPT), "source", "59", "Trip Film"]), \
                patch.object(cli, "main", return_value=cli.EXIT_USAGE), redirect_stderr(stderr):
            self.assertEqual(self.command["main"](), cli.EXIT_USAGE)
        self.assertNotIn("open ", stderr.getvalue())

    def test_optional_delivery_handoff_matches_music_mode(self):
        for flags, output in [
            (["--music", "auto", "--music-library", "recordings"], "index.html"),
            (["--music", "score.wav", "--music-preview", "1"], "index.html"),
            (["--music", "auto", "--music-library", "recordings", "--music-preview", "0"], "scored-01.mp4"),
            (["--music", "score.wav"], "scored-01.mp4"),
        ]:
            with self.subTest(flags=flags), TemporaryDirectory() as temp:
                args = [str(SCRIPT), "clips", "60", "edit", "--annotations", "titles",
                        "--annotation-profile", "local.json", *flags]
                with (
                    patch.object(Path, "home", return_value=Path(temp)),
                    patch.object(sys, "argv", args),
                    patch.object(cli, "main", return_value=0) as compose,
                    redirect_stderr(StringIO()) as err,
                ):
                    self.assertEqual(self.command["main"](), 0)
                command = compose.call_args.args[0]
                for flag, value in zip(args[4::2], args[5::2]):
                    self.assertEqual(command[command.index(flag) + 1], value)
                self.assertIn(f"edit/soundtrack/{output}", err.getvalue())
                self.assertIn("edit/first-film.osp", err.getvalue())
