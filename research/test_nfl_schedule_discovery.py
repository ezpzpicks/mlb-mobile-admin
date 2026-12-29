"""Schedule-only shells must never silently drop a verified NFL fixture."""
from datetime import datetime
from types import SimpleNamespace

import pytest
import requests

from builders.nfl_automation import (
    espn_pregame_fixtures, normalize_game, phase_for_game, preview_matches_flex_clock,
    resolve_date_schedule, same_scheduled_game,
)

DAY = "2026-12-26"
NOW = datetime.fromisoformat("2026-12-26T15:07:00-05:00")


def event(eid, away, home, kickoff, *, state="pre", week=16):
    return {"id": eid, "date": kickoff, "season": {"year": 2026, "type": 2},
            "week": {"number": week},
            "status": {"type": {"state": state, "completed": state == "post"}},
            "competitions": [{"competitors": [
                {"homeAway": "away", "team": {"abbreviation": away}},
                {"homeAway": "home", "team": {"abbreviation": home}},
            ]}]}


def get_for(*events):
    def get(url, *, params, timeout):
        assert params["dates"] == "20261226" and timeout == 12
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"events": list(events)})
    return get


CIN = event("401873145", "CIN", "IND", "2026-12-26T21:30Z")
WAS = event("401873147", "WSH", "MIN", "2026-12-27T01:00Z")


def native(away, home, time, *, day=DAY, week=16, **changes):
    return {"Season": 2026, "Week": week, "Game ID": f"2026_{week:02d}_{away}_{home}",
            "Game Date": day, "Game Time": time, "Away Team": away, "Home Team": home,
            "Away Score": "", "Home Score": "", **changes}


CIN_NATIVE = native("CIN", "IND", "16:30", Stadium="Lucas Oil Stadium")
WAS_NATIVE = native("WAS", "MIN", "20:00", Stadium="U.S. Bank Stadium")


def test_missing_saturday_rows_are_recovered_with_native_identity_and_real_clock():
    calls = []
    logs = []
    def live(season):
        calls.append(season)
        return [CIN_NATIVE, WAS_NATIVE]
    games = resolve_date_schedule(DAY, [], live, get=get_for(CIN, WAS),
                                  on_event=lambda event, **details: logs.append((event, details)))
    assert calls == [2026]
    assert [(g["Game ID"], g["ESPN Game ID"]) for g in games] == [
        ("2026_16_CIN_IND", "401873145"), ("2026_16_WAS_MIN", "401873147")]
    assert [phase_for_game(g, NOW, {}) for g in games] == ["pregame", "early"]
    assert [g["Stadium"] for g in games] == ["Lucas Oil Stadium", "U.S. Bank Stadium"]
    assert len([l for l in logs if l[0] == "schedule_fixture_recovered"]) == 2


def test_saved_schedule_is_used_without_extra_native_fetch():
    def unexpected(_):
        raise AssertionError("Native refresh unnecessary")
    games = resolve_date_schedule(DAY, [CIN_NATIVE, WAS_NATIVE], unexpected, get=get_for(CIN, WAS))
    assert len(games) == 2
    assert all(g["ESPN Game ID"] for g in games)


def test_stale_saved_date_or_time_is_not_used_when_sources_disagree():
    stale = native("CIN", "IND", "13:00")
    assert not resolve_date_schedule(DAY, [stale], lambda _: [stale], get=get_for(CIN))
    recovered = resolve_date_schedule(DAY, [stale], lambda _: [CIN_NATIVE], get=get_for(CIN))
    assert recovered[0]["Game Time"].endswith("16:30:00-05:00")


@pytest.mark.parametrize("row", [
    native("IND", "CIN", "16:30"),
    native("CIN", "IND", "16:30", week=15),
    native("CIN", "IND", "16:30", day="2026-12-27"),
    native("CIN", "IND", "16:30", **{"Game ID": "401873145"}),
    native("CIN", "IND", "16:30", **{"Away Score": "24", "Home Score": "17"}),
])
def test_no_inferred_or_unverified_native_fixture(row):
    assert resolve_date_schedule(DAY, [], lambda _: [row], get=get_for(CIN)) == []


def test_started_or_cancelled_games_not_recovered_and_clock_checked_before_save():
    original, = resolve_date_schedule(DAY, [], lambda _: [CIN_NATIVE], get=get_for(CIN))
    started = {**CIN, "status": {"type": {"state": "in", "completed": False}}}
    assert not resolve_date_schedule(DAY, [CIN_NATIVE], lambda _: [], get=get_for(started))
    assert not same_scheduled_game(original, None)
    assert not same_scheduled_game(original, normalize_game(CIN_NATIVE))  # no fresh ESPN receipt
    assert same_scheduled_game(original, dict(original))
    assert same_scheduled_game(original, {**original, "Game Time": "2026-12-26T21:30:00Z"})
    assert not preview_matches_flex_clock(original, [{"Game Time": "2026-12-26T18:00:00Z"}])
    assert preview_matches_flex_clock(original, [{"Game Time": "2026-12-26T21:30:00Z"}])
    assert not same_scheduled_game(original, {**original, "Game Time": "2026-12-26T17:00:00-05:00"})


def test_source_outage_never_admits_new_game_and_retains_existing_saved_schedule():
    def unavailable(*a, **kw):
        raise requests.Timeout("source timeout")
    assert not resolve_date_schedule(DAY, [], lambda _: [CIN_NATIVE], get=unavailable)
    fallback, = resolve_date_schedule(DAY, [CIN_NATIVE], lambda _: [], get=unavailable)
    assert fallback["Game ID"] == CIN_NATIVE["Game ID"]
    assert "ESPN Game ID" not in fallback


def test_off_date_utc_midnight_and_duplicate_fixtures_are_guarded():
    assert len(espn_pregame_fixtures(DAY, get=get_for(WAS))) == 1
    # Empty authoritative schedule does not resurrect a stale stored fixture.
    assert resolve_date_schedule(DAY, [CIN_NATIVE], lambda _: [], get=get_for()) == []
    assert resolve_date_schedule(DAY, [], lambda _: [CIN_NATIVE], get=get_for(CIN, CIN)) == []

def test_malformed_duplicate_keeps_other_exact_fixture_and_does_not_fallback_saved():
    logs = []
    malformed = {"id": CIN["id"], "date": CIN["date"], "status": None}
    result = resolve_date_schedule(DAY, [CIN_NATIVE, WAS_NATIVE], lambda _: [CIN_NATIVE, WAS_NATIVE],
        get=get_for(CIN, malformed, None, WAS), on_event=lambda event, **details: logs.append((event, details)))
    assert [(g["Game ID"], g["ESPN Game ID"]) for g in result] == [("2026_16_WAS_MIN", "401873147")]
    assert any(event=="schedule_fixture_rejected" and details["event_id"]==CIN["id"] for event,details in logs)
    assert not any(event=="schedule_discovery_unavailable" for event,_ in logs)
    # A duplicate with another ID but the same verified ordered pair is also excluded.
    assert [g["event_id"] for g in espn_pregame_fixtures(DAY, get=get_for(
        CIN, {**CIN, "id":"401999999"}, WAS))] == [WAS["id"]]
    assert [g["event_id"] for g in espn_pregame_fixtures(DAY, get=get_for(
        CIN, {**CIN, "id":"401999999", "date":None}, WAS))] == [WAS["id"]]
