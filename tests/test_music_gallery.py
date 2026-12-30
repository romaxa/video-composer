"""Local preview markup only. No user media or browser is required."""

import unittest
from html.parser import HTMLParser

from video_composer.music_gallery import gallery
from video_composer.soundtrack import AUDIO


def option(i=1, **fields):
    return {
        "number": i,
        "preview": f"preview-{i:02d}.mp4",
        "title": "Summer",
        "artist": "The band",
        "genre": "Jazz",
        "duration": 179.6,
        "bpm": 91.3,
        **fields,
    }


class Tags(HTMLParser):
    def __init__(self, page):
        super().__init__()
        self.tags = []
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))

    def get(self, name):
        return [params for tag, params in self.tags if tag == name]


class MusicGalleryTests(unittest.TestCase):
    def test_small_and_large_sets(self):
        for size in (1, 3, 6):
            with self.subTest(size=size):
                options = [option(i) for i in range(1, size + 1)]
                page = gallery(options, "cinematic")
                tags = Tags(page)
                players = tags.get("video")
                self.assertEqual(len(players), 1)
                self.assertIn("controls", players[0])
                self.assertNotIn("autoplay", players[0])
                self.assertEqual(players[0]["src"], "preview-01.mp4")
                buttons = tags.get("button")
                self.assertEqual([b["data-src"] for b in buttons], [o["preview"] for o in options])
                self.assertEqual([b["aria-pressed"] for b in buttons], ["true"] + ["false"] * (size - 1))
                self.assertIn("Theme · cinematic", page)
                self.assertIn("≈ 91 BPM", page)
                self.assertIn("3:00 track", page)
                self.assertIn("scripts/soundtrack --select", page)

    def test_song_tags_are_only_text(self):
        row = option(
            title='<img onerror="alert(1)">',
            artist="Band & Co",
            genre="</span><script>",
            path="private-file-do-not-include",
            library="secret-folder",
        )
        page = gallery([row], "a$theme<b")
        tags = Tags(page)
        self.assertEqual(len(tags.get("script")), 1)
        self.assertFalse(tags.get("img"))
        self.assertIn("&lt;img onerror=&quot;alert(1)&quot;&gt;", page)
        self.assertIn("Band &amp; Co", page)
        self.assertIn("a$theme&lt;b", page)
        self.assertNotIn("private-file-do-not-include", page)
        self.assertNotIn("secret-folder", page)
        self.assertIn("default-src 'none'", page)

    def test_missing_tags_use_neutral_labels(self):
        page = gallery([option(title="", artist=None, genre="/private/folder/", bpm=None, duration=-1)], "")
        for label in ("Track 1", "Unknown artist", "Tempo unknown", "Theme · Custom"):
            self.assertIn(label, page)
        self.assertNotIn("private", page)
        self.assertNotIn("None", page)

    def test_library_filenames_in_tags_are_not_shown(self):
        for suffix in AUDIO:
            with self.subTest(suffix=suffix):
                row = option(
                    title=f"private-song{suffix}",
                    artist=f"private-folder/recording{suffix.upper()}",
                    genre=f"source: private-take{suffix} (copy)",
                )
                page = gallery([row], r"private-folder\collection")
                self.assertNotIn("private-", page)
                for label in ("Track 1", "Unknown artist", "Theme · Custom"):
                    self.assertIn(label, page)

    def test_slashes_in_music_labels_are_preserved(self):
        row = option(title="Day/Night", artist="AC/DC", genre="Rock / Pop")
        page = gallery([row], "balanced")
        for label in ("Day/Night", "AC/DC", "Rock / Pop"):
            self.assertIn(label, page)

    def test_only_numbered_sibling_mp4s(self):
        for bad in ("../preview-01.mp4", "file:///a.mp4", "https://example.org/a.mp4",
                    "//example.org/a.mp4", "preview-99.mp4", "preview-01.mp4?test", "mp4"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                gallery([option(preview=bad)], "calm")
        for values in ([], [option(2)], [option(), option()], [option(i) for i in range(1, 8)]):
            with self.assertRaises(ValueError):
                gallery(values, "calm")
