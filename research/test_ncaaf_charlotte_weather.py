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


class MyrtleBeachBowlWeather(unittest.TestCase):
    row = {"Game ID": "401874407", "Game Time": "2026-12-21T16:00:00Z",
           "Verified Schedule": True, "Neutral Site": True, "Venue ID": "3654",
           "Stadium": "Brooks Stadium (SC)", "Location": "Conway, SC"}

    def test_exact_bowl_venue_and_existing_weather_gate(self):
        self.assertEqual(stadium(self.row), (33.7929364, -79.0174918, "America/New_York",
                                             "https://www.openstreetmap.org/way/610210985"))
        # Protocol fixture only: not a live NOAA forecast or a model input.
        point = "https://api.weather.gov/points/33.7929,-79.0175"
        hourly = "https://api.weather.gov/gridpoints/ILM/1,2/forecast/hourly"
        coords = [[-79.02, 33.79], [-79.01, 33.79], [-79.01, 33.80], [-79.02, 33.80], [-79.02, 33.79]]
        responses = {
            point: {"id": point, "geometry": {"type": "Point", "coordinates": [-79.0175, 33.7929]},
                    "properties": {"@id": point, "gridId": "ILM", "gridX": 1, "gridY": 2,
                                   "forecastHourly": hourly, "timeZone": "America/New_York"}},
            hourly: {"geometry": {"type": "Polygon", "coordinates": [coords]},
                     "properties": {"units": "us", "forecastGenerator": "HourlyForecastGenerator",
                                    "updateTime": "2026-12-21T11:00:00Z", "generatedAt": "2026-12-21T13:20:00Z",
                                    "periods": [{"startTime": "2026-12-21T11:00:00-05:00",
                                                 "endTime": "2026-12-21T12:00:00-05:00",
                                                 "temperature": 55, "temperatureUnit": "F", "windSpeed": "8 mph",
                                                 "probabilityOfPrecipitation": {"unitCode": "wmoUnit:percent", "value": 5}}]}}
        }
        proof = fixture_forecast(self.row, responses.__getitem__, lambda: instant("2026-12-21T13:30:00Z"))
        self.assertEqual((proof["game_id"], proof["venue_id"], proof["point"]), ("401874407", "3654", point))
        self.assertEqual(proof["start"], "2026-12-21T11:00:00-05:00")
        with self.assertRaisesRegex(ValueError, "received after kickoff"):
            fixture_forecast(self.row, responses.__getitem__, lambda: instant("2026-12-21T16:00:00Z"))
        with self.assertRaisesRegex(ValueError, "verified kickoff-hour forecast"):
            fixture_forecast(self.row, {}.__getitem__, lambda: instant("2026-12-21T13:30:00Z"))

    def test_does_not_accept_the_adjacent_baseball_stadium_or_unverified_schedule(self):
        for fields, reason in [
            ({"Stadium": "Springs Brooks Stadium"}, "identity conflict"),
            ({"Location": "Myrtle Beach, SC"}, "identity conflict"),
            ({"Latitude": 33.7933, "Longitude": -79.0149}, "coordinates disagree"),
            ({"Verified Schedule": False}, "unverified"),
        ]:
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, reason):
                stadium(dict(self.row, **fields))


class December22And23BowlVenues(unittest.TestCase):
    def test_exact_identity_and_rounded_field_coordinate(self):
        for venue, name, location, lat, lon, zone, feature in (
            ("11946", "Juan Ramón Loubriel Stadium", "Bayamon", 18.3932652, -66.1508798, "America/Puerto_Rico", "778190331"),
            ("3652", "Acrisure Bounce House", "Orlando, FL", 28.6082416, -81.1926254, "America/New_York", "157938236"),
            ("3766", "Independence Stadium", "Shreveport, LA", 32.4755822, -93.79196, "America/Chicago", "134398065"),
            ("3616", "Amon G. Carter Stadium", "Fort Worth, TX", 32.7097507, -97.3680395, "America/Chicago", "468819191"),
            ("7311", "Snapdragon Stadium", "San Diego, CA", 32.7842418, -117.1223904, "America/Los_Angeles", "1092512810"),
        ):
            row = {"Venue ID": venue, "Stadium": name, "Location": location, "Verified Schedule": True}
            with self.subTest(venue=venue):
                self.assertEqual(stadium(row), (lat, lon, zone, "https://www.openstreetmap.org/way/" + feature))
                for change, regex in (
                    ({"Stadium": "Wrong Stadium"}, "identity conflict"),
                    ({"Location": "Wrong city"}, "identity conflict"),
                    ({"Latitude": lat + 0.1, "Longitude": lon}, "coordinates disagree"),
                    ({"Verified Schedule": False}, "unverified"),
                ):
                    with self.assertRaisesRegex(ValueError, regex):
                        stadium(dict(row, **change))


class December26ThroughJanuary2BowlVenues(unittest.TestCase):
    def test_exact_missing_coordinate_fallbacks_and_conflicts(self):
        # ESPN postseason venue IDs and names; OSM verified points inside each
        # stadium or its field. No weather or market input is fabricated here.
        for venue, name, location, lat, lon, zone, feature in (
            ("4102", "Yankee Stadium", "Bronx, NY", 40.82962, -73.9265, "America/New_York", "way/24801630"),
            ("4245", "Fenway Park", "Boston, MA", 42.34668, -71.09734, "America/New_York", "relation/11188464"),
            ("6526", "Hancock Whitney Stadium", "Mobile, AL", 30.696904, -88.192013, "America/Chicago", "way/1241586375"),
            ("3947", "Mountain America Stadium", "Tempe, AZ", 33.42643, -111.93257, "America/Phoenix", "way/30420677"),
            ("3852", "Navy-Marine Corps Memorial Stadium", "Annapolis, MD", 38.9847567, -76.5070765, "America/New_York", "way/38305512"),
            ("7221", "Protective Stadium", "Birmingham, AL", 33.52785, -86.80906, "America/Chicago", "way/1020016814"),
            ("4013", "Camping World Stadium", "Orlando, FL", 28.5390398, -81.4027504, "America/New_York", "way/400475584"),
            ("3712", "EverBank Stadium", "Jacksonville, FL", 30.32394, -81.63728, "America/New_York", "way/27258894"),
            ("3810", "Nissan Stadium", "Nashville, TN", 36.16652, -86.77138, "America/Chicago", "way/58759639"),
            ("3946", "Sun Bowl", "El Paso, TX", 31.77337, -106.50796, "America/Denver", "way/265062524"),
            ("1056", "Rose Bowl", "Pasadena, CA", 34.16132, -118.16778, "America/Los_Angeles", "way/5208863"),
            ("3735", "Gerald J. Ford Stadium", "Dallas, TX", 32.83785, -96.7828, "America/Chicago", "way/1312507360"),
            ("3619", "Casino Del Sol Stadium", "Tucson, AZ", 32.22886, -110.94878, "America/Phoenix", "way/31791120"),
            ("3805", "Simmons Bank Liberty Stadium", "Memphis, TN", 35.12111, -89.97741, "America/Chicago", "way/127419516"),
        ):
            row = {"Venue ID": venue, "Stadium": name, "Location": location, "Verified Schedule": True}
            with self.subTest(venue=venue):
                self.assertEqual(stadium(row), (lat, lon, zone, "https://www.openstreetmap.org/" + feature))
                for change, regex in (
                    ({"Stadium": "Wrong venue"}, "identity conflict"),
                    ({"Location": "Wrong city"}, "identity conflict"),
                    ({"Latitude": lat + 0.1, "Longitude": lon}, "coordinates disagree"),
                    ({"Verified Schedule": False}, "unverified"),
                    ({"Weather Coordinates Conflict": True}, "conflicting venue"),
                ):
                    with self.assertRaisesRegex(ValueError, regex):
                        stadium(dict(row, **change))
