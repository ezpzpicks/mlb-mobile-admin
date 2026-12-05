"""December 5 ESPN venue identity and NWS kickoff-hour response extracts."""
import json
from pathlib import Path
import unittest

from shared.ncaaf_fixture_weather import fixture_forecast, instant


class CharlotteKickoffWeather(unittest.TestCase):
    row = {"Game ID": "401858318", "Game Time": "2026-12-05T17:00:00Z",
           "Verified Schedule": True, "Neutral Site": True, "Venue ID": "3628",
           "Stadium": "Bank of America Stadium", "Location": "Charlotte, NC"}

    def forecast(self, row):
        path = Path(__file__).parent / "fixtures/ncaaf_charlotte_kickoff_weather.json"
        return fixture_forecast(row, json.loads(path.read_text()).__getitem__,
                                lambda: instant("2026-12-05T13:09:00Z"))

    def test_missing_espn_coordinates_use_the_attributed_stadium(self):
        receipt = self.forecast(self.row)
        self.assertEqual(receipt["venue_coordinates_source"], "https://www.openstreetmap.org/way/180768146")
        self.assertEqual(receipt["hourly"], "https://api.weather.gov/gridpoints/GSP/118,65/forecast/hourly")
        self.assertEqual(receipt["start"], "2026-12-05T12:00:00-05:00")
        self.assertEqual(receipt["end"], "2026-12-05T13:00:00-05:00")
        self.assertEqual((receipt["temperature_f"], receipt["wind_mph"], receipt["precipitation_probability"]),
                         (73, 5, 0.01))

    def test_conflicting_or_unverified_venue_still_fails_closed(self):
        for change, reason in [
            ({"Location": "Winston-Salem, NC"}, "identity conflict"),
            ({"Stadium": "Other Stadium"}, "identity conflict"),
            ({"Venue ID": "unknown"}, "missing verified venue coordinates"),
            ({"Latitude": 35.0, "Longitude": -80.0}, "coordinates disagree"),
            ({"Verified Schedule": False}, "unverified or conflicting venue"),
        ]:
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, reason):
                self.forecast(dict(self.row, **change))
