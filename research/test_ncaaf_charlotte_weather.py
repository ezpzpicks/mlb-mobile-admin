"""December 5 ESPN venue identity and NWS kickoff-hour response extracts."""
import json
from pathlib import Path
import unittest

from shared.ncaaf_fixture_weather import fixture_forecast, instant, stadium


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


class BowlVenueCoordinates(unittest.TestCase):
    def test_exact_bowl_venue_uses_attributed_stadium_geometry(self):
        for identifier, name, location, lat, lon, zone, feature in [
            ("3715", "Flagler Credit Union Stadium", "Boca Raton, FL", 26.3760708, -80.1019601, "America/New_York", "342629210"),
            ("3886", "Raymond James Stadium", "Tampa, FL", 27.97596855, -82.5033558, "America/New_York", "154387076"),
            ("3801", "LaVell Edwards Stadium", "Provo, UT", 40.2574692, -111.65458195, "America/Denver", "36322635"),
        ]:
            row = {"Verified Schedule": True, "Venue ID": identifier, "Stadium": name, "Location": location}
            with self.subTest(venue=identifier):
                self.assertEqual(stadium(row), (lat, lon, zone, "https://www.openstreetmap.org/way/" + feature))
                with self.assertRaisesRegex(ValueError, "venue identity conflict"):
                    stadium(dict(row, Location="Different city"))
                with self.assertRaisesRegex(ValueError, "coordinates disagree"):
                    stadium(dict(row, Latitude=lat + .1, Longitude=lon))


class PlayoffVenueCoordinates(unittest.TestCase):
    def test_sat_first_round_coordinates_require_verified_exact_venue(self):
        for venue, stadium_name, city, zone, feature in (
            ("3853", "Neyland Stadium", "Knoxville, TN", "America/New_York", "relation/21459078"),
            ("3910", "DKR-Texas Memorial Stadium", "Austin, TX", "America/Chicago", "way/128637559"),
            ("3948", "Hard Rock Stadium", "Miami Gardens, FL", "America/New_York", "way/171419981"),
        ):
            row = {"Venue ID": venue, "Stadium": stadium_name, "Location": city, "Verified Schedule": True}
            with self.subTest(venue=venue):
                lat, lon, actual_zone, source = stadium(row)
                self.assertEqual(actual_zone, zone)
                self.assertEqual(source, "https://www.openstreetmap.org/" + feature)
                with self.assertRaisesRegex(ValueError, "coordinates disagree"):
                    stadium(dict(row, Latitude=lat + .1, Longitude=lon))
                with self.assertRaisesRegex(ValueError, "identity conflict"):
                    stadium(dict(row, Location="Different city"))
                with self.assertRaisesRegex(ValueError, "unverified"):
                    stadium(dict(row, **{"Verified Schedule": False}))
