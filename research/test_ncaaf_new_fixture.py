"""Pinned real Week 13 identities. Pregame/postgame states and market prices below are test inputs."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from shared.ncaaf_auto_builder import MarketGame, match_schedule, protected_matchup
from shared.ncaaf_new_fixture import resolve_builder_schedule
from shared.ncaaf_schedule_clock import resolve_schedule, utc_clock


DAY = "2026-11-28"
NOW = utc_clock("2026-11-28T22:37:00Z")
FIXTURES = json.loads((Path(__file__).parent / "fixtures/ncaaf_pac12_week13.json").read_text())


def competitor(role, school_id, name):
    return {"id":school_id, "homeAway":role, "team":{"id":school_id, "location":name}}


def inputs(f):
    sides = [competitor(side, f[side]["team_id"], f[side]["name"]) for side in ("away", "home")]
    comp = {"id":f["id"], "date":f["utc"], "competitors":sides, "timeValid":True,
            "status":{"type":{"state":"pre", "name":"STATUS_SCHEDULED", "completed":False}},
            "neutralSite":False, "conferenceCompetition":False,
            "venue":{"id":f["venue_id"], "fullName":f["venue"]}}
    season = {"year":2026, "type":2}
    current = {"id":f["id"], "date":f["utc"], "week":{"number":13}, "season":season,
               "seasonType":{"type":2}, "competitions":[comp]}
    payloads = {}
    for side in ("away", "home"):
        d = f[side]
        prior_roles = ("home", "away") if d["prior_home"] else ("away", "home")
        prior_comp = {"id":d["prior_id"], "date":d["prior_utc"], "timeValid":True,
                      "competitors":[competitor(prior_roles[0], d["team_id"], d["name"]),
                                     competitor(prior_roles[1], d["opponent_id"], d["opponent"])],
                      "status":{"type":{"completed":True}}}
        payloads[d["team_id"]] = {
            "team":{"id":d["team_id"], "location":d["name"], "groups":{"parent":{"id":"80"}}},
            "season":season.copy(), "events":[{"id":d["prior_id"], "competitions":[prior_comp]},deepcopy(current)]}
    previous = f["previous_meeting"]
    old = {"Game ID":previous["id"], "Game Date":previous["date"][:10], "Game Time":previous["date"],
           "Away Team":previous["away"], "Home Team":previous["home"], "Total":99, "Home Spread":-30,
           "Away Score":60, "Home Score":0, "Away Rest":30, "Completed":True}
    return old, current, payloads


@pytest.mark.parametrize("f", FIXTURES, ids=[f["id"] for f in FIXTURES])
def test_exact_rematch_repeated_capture_and_kickoff(f):
    old, event, schools = inputs(f)
    def fetch(team_id, year, season_type):
        assert (year, season_type) == (2026, 2)
        return schools[team_id]
    assert resolve_schedule([old], [event], DAY)[1][0]["category"] == "missing_cached_event_id"
    schedule, issues = resolve_builder_schedule([old], [event,event], DAY, NOW, fetch)
    assert len(schedule) == 1 and issues[0]["category"] == "new_fixture_verified"
    row = schedule[0]
    assert row["Game ID"] == f["id"] and row["Game Date"] == DAY
    assert (row["Away Team"],row["Home Team"]) == (f["away"]["name"],f["home"]["name"])
    assert row["Away Classification"] == row["Home Classification"] == "fbs"
    assert 6 <= row["Away Rest"] <= 8 and row["Stadium"] == f["venue"]
    assert not {"Total","Home Spread","Away Score","Home Score","Wind"} & row.keys()
    m = MarketGame(DAY,row["Away Team"],row["Home Team"],utc_clock(f["utc"]),NOW,0,50,None,None,"test")
    assert match_schedule(m,schedule)["Game ID"] == f["id"]
    assert not protected_matchup(m,row,[old]) and protected_matchup(m,row,[{"Game ID":f["id"]}])
    with pytest.raises(ValueError):
        match_schedule(MarketGame(DAY,m.away,m.home,utc_clock(old["Game Time"]),NOW,0,50,None,None,"test"), schedule)
    assert resolve_builder_schedule([old],[event],DAY,NOW,fetch)[0] == schedule
    assert not resolve_builder_schedule([old],[event],DAY,m.kickoff,lambda *_:pytest.fail())[0]
    assert old["Home Spread"] == -30 and old["Game ID"] != row["Game ID"]


@pytest.mark.parametrize("fault", ["prior_id","reverse","minute","fcs","duplicate","venue","status",
                                   "prior_missing","wrong_season","same_day_cache","missing_feed","two_official_ids"])
def test_conflicts_require_clearance_from_both_school_schedules(fault):
    f = FIXTURES[-1]
    old, event, schools = inputs(f)
    home = schools[f["home"]["team_id"]]
    current = home["events"][-1]
    comp = current["competitions"][0]
    official = [event]
    if fault == "prior_id": current["id"] = old["Game ID"]
    if fault == "minute": comp["date"] = "2026-11-29T03:01Z"
    if fault == "fcs": home["team"]["groups"]["parent"]["id"] = "81"
    if fault == "reverse":
        for team in comp["competitors"]:
            team["homeAway"] = "home" if team["homeAway"] == "away" else "away"
    if fault == "duplicate": home["events"].append(deepcopy(current))
    if fault == "venue": comp["venue"]["fullName"] = "Other stadium"
    if fault == "status": comp["status"]["type"]["state"] = "in"
    if fault == "prior_missing": home["events"] = [current]
    if fault == "wrong_season": home["season"]["year"] = 2025
    if fault == "same_day_cache": old["Game Date"] = DAY
    if fault == "two_official_ids":
        second = deepcopy(event)
        second["competitions"][0]["id"] = second["id"] = "123456789"
        official.append(second)
    def read(school, *_):
        if fault == "missing_feed": raise OSError("unavailable")
        return schools[school]
    schedule, issues = resolve_builder_schedule([old],official,DAY,NOW,read)
    assert not schedule and all(e["category"] == "new_fixture_unavailable" for e in issues)


def test_missing_event_cannot_leave_ambiguous_cached_twin_selectable():
    f = FIXTURES[0]
    _, event, schools = inputs(f)
    other = deepcopy(event)
    other["id"] = other["competitions"][0]["id"] = "123456789"
    stored = {"Game ID":other["id"], "Away Team":f["away"]["name"], "Home Team":f["home"]["name"],
              "Game Time":f["utc"], "Game Date":DAY, "Season":2026, "Week":13, "Season Type":"regular"}
    rows, issues = resolve_builder_schedule([stored], [event,other], DAY, NOW, lambda *_:pytest.fail())
    assert not rows and any(e["category"] == "ambiguous_event_ids" for e in issues)


@pytest.mark.parametrize("missing", [None, "rating", "personnel", "weather", "native"])
def test_new_fixture_uses_the_scheduled_compute_entry_point(missing, monkeypatch):
    from types import SimpleNamespace
    import pandas as pd
    from scripts.run_ncaaf_builder import compute
    f = FIXTURES[-1]
    old, event, schools = inputs(f)
    row = resolve_builder_schedule([old], [event], DAY, NOW, lambda school,*_: schools[school])[0][0]
    market = MarketGame(DAY,row["Away Team"],row["Home Team"],utc_clock(f["utc"]),NOW,-1.5,59,None,None,"test")
    teams = [market.away, market.home]
    builder = SimpleNamespace(
        st=SimpleNamespace(session_state={}), _canonical_team_name=str,
        _rating_row_for_game=lambda *args:{}, default_personnel=lambda *args,**kw:SimpleNamespace(_covers_personnel_ready=missing!="personnel"),
        build_fixture_environment=lambda *_: SimpleNamespace())
    def weather(_):
        if missing == "weather":
            raise ValueError("New outdoor fixture requires verified weather")
        return {"game_id": f["id"]}
    monkeypatch.setattr("scripts.run_ncaaf_builder.fixture_forecast", weather)
    def evaluate(game, *args, **kwargs):
        assert game["Game ID"] == f["id"] and game["Total"] == 59 and game["Home Spread"] == -1.5
        return {"projection":{"matchup_projection_applied":missing!="native"}}
    builder.evaluate_game = evaluate
    ratings = pd.DataFrame({"Team":teams[:1] if missing=="rating" else teams})
    if missing:
        with pytest.raises(ValueError, match="New .*fixture"):
            compute(builder,row,market,ratings)
    else:
        assert compute(builder,row,market,ratings)["projection"]["matchup_projection_applied"]


@pytest.mark.parametrize("fault", [None, "schedule_identity", "event_season", "event_type", "event_clock", "incomplete"])
def test_bowl_uses_separate_verified_regular_season_rest(fault):
    f = FIXTURES[-1]
    _, event, schools = inputs(f)
    event["season"]["type"] = event["seasonType"]["type"] = 3
    regular = deepcopy(schools)
    for team_id, payload in schools.items():
        payload["season"]["type"] = 3
        payload["events"] = [deepcopy(event)]
        regular[team_id]["events"] = regular[team_id]["events"][:1]
        # ESPN's wrapper reflects the current postseason on both endpoints.
        regular[team_id]["season"]["type"] = 3
        prior = regular[team_id]["events"][0]
        prior["date"] = prior["competitions"][0]["date"]
        prior["season"] = {"year": 2026}
        prior["seasonType"] = {"type": 2}
    home = regular[f["home"]["team_id"]]
    prior = home["events"][0]
    if fault == "schedule_identity": home["team"]["id"] = "1234"
    if fault == "event_season": prior["season"]["year"] = 2025
    if fault == "event_type": prior["seasonType"]["type"] = 3
    if fault == "event_clock": prior["date"] = event["date"]
    if fault == "incomplete": prior["competitions"][0]["status"]["type"]["completed"] = False
    requests = []
    def read(team_id, year, season_type):
        requests.append((team_id, year, season_type))
        return (schools if season_type == 3 else regular)[team_id]
    rows, issues = resolve_builder_schedule([], [event], DAY, NOW, read)
    for side in ("away", "home"):
        team_id = f[side]["team_id"]
        assert requests.index((team_id, 2026, 3)) < requests.index((team_id, 2026, 2))
    if fault:
        assert not rows and issues[0]["category"] == "new_fixture_unavailable"
        return
    assert len(rows) == 1 and rows[0]["Season Type"] == "postseason"
    assert all(6 <= rows[0][f"{side} Rest"] <= 8 for side in ("Away","Home"))
    assert issues[0]["category"] == "new_fixture_verified"
