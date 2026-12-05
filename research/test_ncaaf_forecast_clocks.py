"""Exercise the existing forecast reader using controlled NWS and receipt clocks."""
import json
from pathlib import Path
import unittest

from shared.ncaaf_fixture_weather import fixture_forecast, instant


class ForecastClocks(unittest.TestCase):
    def read_at(self, issued, generated):
        fixture = Path(__file__).parent / "fixtures/ncaaf_charlotte_kickoff_weather.json"
        feed = json.loads(fixture.read_text())
        hourly = "https://api.weather.gov/gridpoints/GSP/118,65/forecast/hourly"
        feed[hourly]["properties"].update(updateTime=issued, generatedAt=generated)
        reads = []

        def read(url):
            reads.append(url)
            return feed[url]

        def clock():
            self.assertEqual(reads, ["https://api.weather.gov/points/35.2258,-80.8528", hourly])
            return instant("2026-12-05T14:08:58Z")

        row = {"Verified Schedule": True, "Stadium": "Bank of America Stadium",
               "Location": "Charlotte, NC", "Venue ID": "3628", "Game ID": "401858318",
               "Game Time": "2026-12-05T17:00:00Z"}
        return fixture_forecast(row, read, clock)

    def test_each_rejection_identifies_the_comparison_and_clocks(self):
        for issued, generated, reason in [
            ("08:08:57", "14:08:58", "forecast update older than six hours"),
            ("14:08:58", "14:08:57", "forecast generated before update"),
            ("10:09:03", "14:08:59", "forecast generated after receipt"),
            ("10:09:03", "13:08:57", "forecast generation older than one hour"),
        ]:
            with self.subTest(reason=reason), self.assertRaises(ValueError) as caught:
                self.read_at("2026-12-05T" + issued + "Z", "2026-12-05T" + generated + "Z")
            message = str(caught.exception)
            for expected in (reason, "issued=2026-12-05T" + issued, "generated=2026-12-05T" + generated,
                             "received=2026-12-05T14:08:58+00:00", "gridpoints/GSP/118,65/forecast/hourly"):
                self.assertIn(expected, message)

    def test_exact_age_limits_and_generation_at_receipt_are_accepted(self):
        for generated in ("13:08:58", "14:08:58"):
            with self.subTest(generated=generated):
                receipt = self.read_at("2026-12-05T08:08:58Z", "2026-12-05T" + generated + "Z")
                self.assertEqual(receipt["start"], "2026-12-05T12:00:00-05:00")
