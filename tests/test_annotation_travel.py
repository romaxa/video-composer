"""Travel subtitles always use private lookups and recorded dates."""
import json
import tempfile
import unittest
from pathlib import Path

from video_composer.annotation_travel import travel_subtitle


class TravelTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.places = Path(folder.name) / "places.json"
        self.lake = {"name": "The lake", "lat": 45, "lon": -90, "radius_km": 2}
        self.places.write_text(json.dumps([self.lake]))

    def test_private_gps_and_dates(self):
        data = {"format": {"tags": {
            "com.apple.quicktime.location.ISO6709": "+45.000-090.005+21.05/",
            "com.apple.quicktime.creationdate": "2024-08-03T22:01:00-0500",
            "creation_time": "2024-08-04T03:01:00.000000Z",
        }}}
        self.assertEqual(travel_subtitle(data), "2024-08-03")
        self.assertEqual(travel_subtitle(data, self.places), "The lake · 2024-08-03")

    def test_ignores_attachments_and_unrelated_streams(self):
        data = {"streams": [
            {"codec_type": "audio", "tags": {"creation_time": "2009-03-10T01:00:00Z"}},
            {"codec_type": "video", "disposition": {"attached_pic": 1}, "tags": {"location": "+45-090/"}},
            {"codec_type": "video", "tags": {"location": "+40-090/", "creation_time": "2020-01-02T01:00:00Z"}},
        ]}
        self.assertEqual(travel_subtitle(data, self.places), "2020-01-02")

    def test_original_camera_tag_takes_priority(self):
        data = {
            "format": {"tags": {"creation_time": "2024-07-10T01:00:00Z"}},
            "streams": [{"codec_type": "video", "tags": {"DateTimeOriginal": "2024:05:04 18:34:10"}}],
        }
        self.assertEqual(travel_subtitle(data), "2024-05-04")

    def test_no_guessing_or_raw_coordinates(self):
        self.assertEqual(travel_subtitle({}), "")
        for value in ("+45-090 extra", "+91-090/", "+45-181/", "The lake", "", None, "+44.98-090/"):
            data = {"format": {"filename": "2024-08-09.mp4", "tags": {
                "location": value, "creation_time": "1904-01-01T00:00:00Z",
            }}}
            with self.subTest(value=value):
                self.assertEqual(travel_subtitle(data, self.places), "")

    def test_nearest_in_radius_and_antimeridian(self):
        west = dict(self.lake, name="West", lon=-179.995)
        east = dict(self.lake, name="East", lon=179.99)
        data = {"streams": [{"codec_type": "video", "tags": {"location-eng": "+45.0+179.999/"}}]}
        self.places.write_text(json.dumps([east, west]))
        self.assertEqual(travel_subtitle(data, self.places), "West")
        self.places.write_text(json.dumps([east, dict(west, radius_km=0.1)]))
        self.assertEqual(travel_subtitle(data, self.places), "East")

    def test_invalid_maps_fail_even_without_tags(self):
        for bad in (
            None, {}, [3], [{"name": "Unknown"}], [dict(self.lake, lat=True)],
            [dict(self.lake, name="+45-090/")], [dict(self.lake, name="A\nB")],
            [dict(self.lake, lon=181)], [dict(self.lake, radius_km=0)],
            [dict(self.lake, radius_km=float("nan"))], [dict(self.lake, radius_km=float("inf"))],
        ):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "Invalid places"):
                self.places.write_text(json.dumps(bad))
                travel_subtitle({}, self.places)
