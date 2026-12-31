"""Field extracts from the dated ESPN FBS board, season/team and group endpoints,
and NWS point/hourly products, 2026-12-04. Market and personnel are test doubles.
"""
from copy import deepcopy
from datetime import timedelta
import json
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from scripts import run_ncaaf_builder as runner
from shared.ncaaf_auto_builder import MarketGame, match_schedule
from shared.ncaaf_fixture_weather import fixture_forecast, instant
from shared.ncaaf_new_fixture import resolve_builder_schedule

DATA = json.loads((Path(__file__).parent / "fixtures/ncaaf_dec4_2026.json").read_text())
AS_OF = instant("2026-12-04T15:30:00Z")
DAY = "2026-12-04"
SUN = "401869546"
LIB = "401869535"
NM = "401874049"


def resolve(key, data=DATA, stored=()):
    return resolve_builder_schedule(stored, [data["events"][key]], DAY, AS_OF,
                                    lambda team, y, t: data["schools"][team],
                                    lambda group, y, t: data["groups"][group])


@pytest.mark.parametrize("older_issue", [False, True])
@pytest.mark.parametrize(("key", "expected"), [(SUN, (69, 3, .51)), (LIB, (58, 5, .49)), (NM, (45, 5, .02))])
def test_scheduled_fixture_to_native_weather(key, expected, older_issue, monkeypatch):
    from builders import cfb_builder as native
    row = resolve(key)[0][0]
    assert row["Game ID"] == key and row["New Verified Fixture"]
    kickoff = instant(DATA["events"][key]["date"])
    market = MarketGame(DAY, row["Away Team"], row["Home Team"], kickoff, AS_OF, 0, 50, None, None, "fixture")
    row = match_schedule(market, [row])
    monkeypatch.setattr(native, "_historical_hfa", lambda *_: (1.5, 0, 0, 0))
    monkeypatch.setattr(native, "_team_home_coordinates", lambda *_: {})
    monkeypatch.setattr(native, "_nws_weather", lambda *_: pytest.fail("unverified legacy fallback"))
    feed = deepcopy(DATA["weather"])
    if older_issue:
        # Freshly generated, location-specific NWS product still covers kickoff;
        # older issue time is preserved in the actual builder receipt.
        for product in feed.values():
            props = product.get("properties", {})
            if "updateTime" in props:
                props["updateTime"] = (AS_OF - timedelta(hours=9)).isoformat()
    monkeypatch.setattr(runner, "fixture_forecast", lambda r: fixture_forecast(r, feed.__getitem__, lambda: AS_OF))
    receipts = []
    monkeypatch.setattr(runner, "emit", lambda event, **r: receipts.append((event, r)))
    def evaluate(game, ratings, away, home, env, *args, **kwargs):
        assert (env.temperature, env.wind, env.precipitation_probability) == expected
        assert env.weather_total_adjustment == native._weather_adjustment(*expected, env.roof)[0]
        return {"projection": {"matchup_projection_applied": True}}
    builder = SimpleNamespace(st=SimpleNamespace(session_state={}), _canonical_team_name=str,
                              _rating_row_for_game=lambda *_: {}, default_personnel=lambda *a, **kw: SimpleNamespace(_covers_personnel_ready=True),
                              build_fixture_environment=native.build_fixture_environment, evaluate_game=evaluate)
    runner.compute(builder, row, market, pd.DataFrame({"Team": [market.away, market.home]}))
    event, receipt = receipts[0]
    assert event == "new_fixture_weather" and receipt["game_id"] == key
    assert instant(receipt["start"]) == kickoff and instant(receipt["received"]) < kickoff
    if older_issue:
        assert instant(receipt["issued"]) == AS_OF - timedelta(hours=9)
        assert instant(receipt["issued"]) < instant(receipt["generated"]) <= instant(receipt["received"])
    assert receipt["venue_id"] == row["Venue ID"] and receipt["hourly"].startswith("https://api.weather.gov/")


def test_two_team_schedules_have_both_distinct_event_ids():
    old_id = "401869954"
    for team in ("290", "2348"):
        earlier, title = DATA["schools"][team]["events"]
        assert (earlier["id"], title["id"]) == (old_id, SUN)
        assert earlier["date"] == "2026-11-28T17:00Z"
    old = {"Game ID": old_id, "Game Date": "2026-11-28", "Total": 99, "Completed": True}
    row = resolve(SUN, stored=[old])[0][0]
    assert (row["Away Team"], row["Home Team"]) == ("Louisiana Tech", "Georgia Southern")
    assert row["Game Time"] == "2026-12-05T00:00:00+00:00"
    assert row["Home Rest"] == row["Away Rest"] == 6.3 and "Total" not in row


@pytest.mark.parametrize("fault", ["fcs", "other_season_ref", "wrong_group", "not_conference",
                                   "missing_group", "other_team_conference", "old_event_only", "wrong_kickoff", "venue"])
def test_hierarchy_and_team_schedule_holds(fault):
    d = deepcopy(DATA)
    conf = d["groups"]["37"]
    home = d["schools"]["290"]["events"][-1]
    if fault == "fcs": conf["parent"]["$ref"] = conf["parent"]["$ref"].replace("/80?", "/81?")
    if fault == "other_season_ref": conf["$ref"] = conf["$ref"].replace("/2026/", "/2025/")
    if fault == "wrong_group": conf["id"] = "81"
    if fault == "not_conference": conf["isConference"] = False
    if fault == "missing_group": del d["groups"]["37"]
    if fault == "other_team_conference": d["events"][SUN]["competitions"][0]["competitors"][0]["team"]["conferenceId"] = "81"
    if fault == "old_event_only": d["schools"]["290"]["events"].pop()
    if fault == "wrong_kickoff": home["date"] = "2026-12-05T00:01Z"
    if fault == "venue": home["competitions"][0]["venue"]["id"] = "111"
    rows, issues = resolve(SUN, d)
    assert not rows and issues[0]["category"] == "new_fixture_unavailable"


@pytest.mark.parametrize("fault", ["issue_after_product", "future", "early_product", "overlap", "adjacent", "offset", "two_hours",
                                   "unit", "temp_nan", "wind_range", "pop_missing", "pop_over", "pop_bool", "pop_units",
                                   "venue", "coordinate_conflict", "missing_coordinates", "timezone", "point", "grid", "polygon", "kickoff", "unreachable"])
def test_reject_unverified_weather(fault):
    row = resolve(LIB)[0][0]
    feed = deepcopy(DATA["weather"])
    point = feed["https://api.weather.gov/points/37.3543,-79.1749"]
    props = point["properties"]
    product = feed[props["forecastHourly"]]
    data = product["properties"]
    r = data["periods"][1]
    assert instant(r["startTime"]) == instant(row["Game Time"])
    if fault == "issue_after_product": data["updateTime"] = "2026-12-04T15:32:00Z"
    if fault == "future": data["generatedAt"] = "2026-12-04T15:32:00Z"
    if fault == "early_product": data["generatedAt"] = "2026-12-04T13:00:00Z"
    if fault == "overlap": data["periods"].append(deepcopy(r))
    if fault == "adjacent": data["periods"].remove(r)
    if fault == "offset": r["startTime"] = instant(r["startTime"]).astimezone(AS_OF.tzinfo).isoformat()
    if fault == "two_hours": r["endTime"] = "2026-12-04T20:00:00-05:00"
    if fault == "unit": r["temperatureUnit"] = "C"
    if fault == "temp_nan": r["temperature"] = float("nan")
    if fault == "wind_range": r["windSpeed"] = "3 to 8 mph"
    if fault == "pop_missing": r["probabilityOfPrecipitation"]["value"] = None
    if fault == "pop_over": r["probabilityOfPrecipitation"]["value"] = 101
    if fault == "pop_bool": r["probabilityOfPrecipitation"]["value"] = False
    if fault == "pop_units": r["probabilityOfPrecipitation"]["unitCode"] = "mm"
    if fault == "venue": row["Stadium"] = "Other University Stadium"
    if fault == "coordinate_conflict": row["Weather Coordinates Conflict"] = True
    if fault == "missing_coordinates": row["Venue ID"] = "0"
    if fault == "timezone": props["timeZone"] = "America/Denver"
    if fault == "point": point["geometry"]["coordinates"][0] += .01
    if fault == "grid": props["forecastHourly"] = props["forecastHourly"].replace("101,76", "102,76")
    if fault == "polygon": product["geometry"]["coordinates"] = [[[0, 0], [1, 1], [2, 0], [0, 0]]]
    if fault == "unreachable": feed.clear()
    clock = instant(row["Game Time"]) if fault == "kickoff" else AS_OF
    with pytest.raises(ValueError, match="New outdoor fixture"):
        fixture_forecast(row, feed.__getitem__, lambda: clock)


def test_genuine_zero_and_partial_hour_are_valid():
    row = resolve(LIB)[0][0]
    row["Game Time"] = "2026-12-04T23:15:00Z"
    feed = deepcopy(DATA["weather"])
    period = feed["https://api.weather.gov/gridpoints/RNK/101,76/forecast/hourly"]["properties"]["periods"][1]
    period.update(temperature=0, windSpeed="0 mph")
    period["probabilityOfPrecipitation"]["value"] = 0
    got = fixture_forecast(row, feed.__getitem__, lambda: AS_OF)
    assert (got["temperature_f"], got["wind_mph"], got["precipitation_probability"]) == (0, 0, 0)


@pytest.mark.parametrize("fault", ["issue_after_product", "missing_pop", "wrong_grid"])
def test_scheduled_compute_holds_before_evaluation(fault, monkeypatch):
    row = resolve(NM)[0][0]
    feed = deepcopy(DATA["weather"])
    p = feed["https://api.weather.gov/gridpoints/ABQ/99,120/forecast/hourly"]["properties"]
    if fault == "issue_after_product": p["updateTime"] = "2026-12-04T15:32:00Z"
    if fault == "missing_pop": del p["periods"][1]["probabilityOfPrecipitation"]
    if fault == "wrong_grid": del feed["https://api.weather.gov/gridpoints/ABQ/99,120/forecast/hourly"]
    monkeypatch.setattr(runner, "fixture_forecast", lambda r: fixture_forecast(r, feed.__getitem__, lambda: AS_OF))
    builder = SimpleNamespace(st=SimpleNamespace(session_state={}), _canonical_team_name=str,
                              _rating_row_for_game=lambda *_: {}, default_personnel=lambda *a, **kw: SimpleNamespace(_covers_personnel_ready=True))
    market = MarketGame(DAY, row["Away Team"], row["Home Team"], instant(row["Game Time"]), AS_OF, 0, 50, None, None, "fixture")
    with pytest.raises(ValueError, match="verified kickoff-hour forecast"):
        runner.compute(builder, row, market, pd.DataFrame({"Team": [market.away, market.home]}))


def test_neutral_outdoor_uses_real_weather_and_preserves_zero_home_field():
    from builders import cfb_builder as native
    row = resolve(SUN)[0][0]
    row["Neutral Site"] = True
    forecast = fixture_forecast(row, DATA["weather"].__getitem__, lambda: AS_OF)
    env = native.build_fixture_environment(pd.Series(row), 2026, forecast)
    assert (env.temperature, env.wind, env.precipitation_probability) == (69, 3, .51)
    assert env.home_field == 0 and env.weather_total_adjustment == -1.2


def test_partial_coordinates_from_separate_rows_do_not_make_a_venue():
    row = resolve(LIB)[0][0]
    shared = {k: row[k] for k in ("Season", "Venue ID", "Stadium", "Location")}
    records = [{**shared, "Latitude": 37.3543}, {**shared, "Longitude": -79.1749}]
    assert "Latitude" not in resolve(LIB, stored=records)[0][0]
    records = [{**shared, "Latitude": 37.3543, "Longitude": -79.1749},
               {**shared, "Latitude": 37.3543, "Longitude": -80}]
    row = resolve(LIB, stored=records)[0][0]
    with pytest.raises(ValueError, match="conflicting venue"):
        fixture_forecast(row, lambda _: pytest.fail(), lambda: AS_OF)
