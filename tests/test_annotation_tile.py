"""Synthetic, font-independent checks for the optional annotation renderer."""

import sys
import unittest
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from video_composer.annotation_tile import render_tile


class OptionalTileTests(unittest.TestCase):
    def test_missing_pillow_is_a_render_time_error(self):
        with patch.dict(sys.modules, {"PIL": None}), self.assertRaisesRegex(ValueError, "Pillow"):
            render_tile(Path("unused.png"), 1280, 720, "A title", "", "minimal")


@unittest.skipUnless(find_spec("PIL"), "Optional Pillow dependency required")
class TileTests(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.path = Path(work.name) / "tile.png"

    def render(self, *args):
        from PIL import Image

        render_tile(self.path, *args)
        with Image.open(self.path) as tile:
            self.assertEqual((tile.format, tile.mode), ("PNG", "RGBA"))
            self.assertTrue(tile.getbbox())
            self.assertLessEqual(tile.width, .86 * args[0])
            self.assertLessEqual(tile.height, .35 * args[1])
            self.assertLess(tile.getpixel((0, 0))[3], 40)
            return tile.copy()

    def test_styles_and_long_labels_in_landscape_and_portrait(self):
        styles = set()
        for style in ("minimal", "cinematic", "travel", "playful"):
            tile = self.render(1920, 1080, "North shore", "", style)
            styles.add(tile.tobytes())
            self.assertEqual(tile.getchannel("A").getextrema(), (0, 255))
            self.render(360, 640, "Wide " * 11, "", style, "M" * 70)
            self.render(320, 180, "W" * 56, "", style)
        self.assertEqual(len(styles), 4)

    def test_unsupported_font_and_emoji_do_not_leave_an_empty_box(self):
        for title, emoji in (("", "x"), ("\U0010ffff", ""), ("", "🌲🌲")):
            with self.assertRaises(ValueError):
                render_tile(self.path, 1920, 1080, title, emoji, "travel")
            self.assertFalse(self.path.exists())

    @unittest.skipUnless(Path("/System/Library/Fonts/Apple Color Emoji.ttc").is_file() or
                         Path("/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf").is_file(),
                         "A local color emoji font is required")
    def test_combined_and_emoji_only(self):
        badge = self.render(1920, 1080, "", "🌲", "minimal")
        self.assertEqual(badge.width, badge.height)
        self.assertTrue(any(g > r + 20 and a > 100 for _, (r, g, b, a)
                            in badge.getcolors(badge.width * badge.height)))
        both = self.render(1920, 1080, "Sunny skies", "☀️", "travel", "2025-01-15")
        self.assertGreater(both.width, badge.width)
        self.assertTrue(any(r > b + 20 and a > 100 for _, (r, g, b, a)
                            in both.getcolors(both.width * both.height)))
