"""Keep unrelated malformed RotoWire inactive cards from blocking valid games."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from unittest.mock import Mock

import pandas as pd
import pytest

from builders import nfl_rotowire_props as rotowire
from builders.nfl_automation import checked_depth, normalize_game
from scripts import run_nfl_builder as runner
from shared import turso_storage as turso


NOW = datetime(2026, 12, 29, 0, 7, tzinfo=timezone.utc)


def card(team, count=7, names=None):
    names = names if names is not None else [f"{team} Player {n}" for n in range(count)]
    players = "".join(f'<li><a href="/football/player/player-{n}">{name}</a></li>'
                      for n, name in enumerate(names))
    return f'<div class="col"><a href="/football/nfl-depth-charts/{team}">{team}</a><ul>{players}</ul></div>'


def page(*cards, year=2026):
    return f'<h1 class="page-title">{year} NFL Inactives</h1><main>{"".join(cards)}</main>'


def game(away="NYG", home="DET"):
    return normalize_game({"Season": 2026, "Week": 16, "Game ID": f"2026_16_{away}_{home}",
                           "Away Team": away, "Home Team": home,
                           "Game Time": (NOW + timedelta(minutes=68)).isoformat(),
                           "Away Score": "", "Home Score": ""})


def depth(*teams):
    return pd.DataFrame([{"team_norm": team, "player_name_display": f"{team} Player 0",
                          "espn_injury_status": "QUESTIONABLE", "espn_auto_probability": .5}
                         for team in teams])


def test_unrelated_partial_card_preserves_valid_matchup_and_receipt(monkeypatch):
    html = page(card("ATL", 1), card("DET"), card("NYG"))
    monkeypatch.setattr(rotowire, "read_public_html", lambda _: (html, 200))
    events = Mock()
    report = rotowire.fetch_inactives(on_event=events)
    assert set(report["teams"]) == {"DET", "NYG"}
    assert report["rejected_teams"] == {"ATL": "incomplete or invalid player count (1)"}
    assert report["season"] == 2026
    assert report["source_sha256"] == hashlib.sha256(html.encode()).hexdigest()
    events.assert_called_once_with("rotowire_inactives_read", http_status=200, teams=["DET", "NYG"],
                                   rejected_teams=report["rejected_teams"], source_sha256=report["source_sha256"])
    result = checked_depth(depth("NYG", "DET"), game(), report, datetime.now(timezone.utc))
    assert list(result["espn_auto_probability"]) == [0, 0]


@pytest.mark.parametrize("bad,reason", [
    (card("NYG", 1), "player count"),
    (card("NYG", 11), "player count"),
    (card("NYG", names=["Test Player Jr.", "Test Player", "Other Player"]), "duplicate player"),
    (card("NYG") + card("NYG"), "duplicate team"),
    (card("NYG", 1) + card("NYG"), "duplicate team"),
    (card("NYG") + card("NYG", 1) + card("NYG"), "duplicate team"),
    (card("NYG") + card("New York Giants"), "duplicate team"),
])
def test_exact_invalid_or_duplicate_team_never_used(bad, reason):
    report = rotowire.parse_inactives_html(page(card("ATL"), card("DET"), bad), observed_at=NOW)
    assert "NYG" not in report["teams"]
    assert reason in report["rejected_teams"]["NYG"]
    with pytest.raises(rotowire.SourceError, match=f"for NYG: .*{reason}"):
        checked_depth(depth("NYG", "DET"), game(), report, NOW)


def test_season_freshness_and_exact_team_gates_unchanged():
    for report, match in [
        (rotowire.parse_inactives_html(page(card("NYG"), card("DET"), year=2025), observed_at=NOW), "different season"),
        (rotowire.parse_inactives_html(page(card("NYG"), card("DET")), observed_at=NOW - timedelta(minutes=16)), "Refresh game-day"),
        (rotowire.parse_inactives_html(page(card("NYG"), card("DET")), observed_at=NOW + timedelta(seconds=1)), "Refresh game-day"),
        (rotowire.parse_inactives_html(page(card("NYG"), card("ATL")), observed_at=NOW), "Waiting for DET"),
    ]:
        with pytest.raises(rotowire.SourceError, match=match):
            checked_depth(depth("NYG", "DET"), game(), report, NOW)
    with pytest.raises(rotowire.SourceError, match="layout or season"):
        rotowire.parse_inactives_html("<main></main>", observed_at=NOW)
    with pytest.raises(rotowire.SourceError, match="Unrecognized or ambiguous"):
        rotowire.parse_inactives_html(page(card("Unknown Club"), card("NYG"), card("DET")), observed_at=NOW)


@pytest.mark.parametrize("include_failed_matchup", [False, True])
def test_actual_runner_isolates_bad_card_without_rewriting_data(monkeypatch, capsys, include_failed_matchup):
    games = [game()] + ([game("ATL", "CAR")] if include_failed_matchup else [])
    html = page(card("ATL", 1), card("CAR"), card("NYG"), card("DET"))
    db = Mock()
    db.original_pipeline = turso._pipeline
    db.schedule.return_value = games
    db.runs.return_value = {}
    db.rows.return_value = []
    db.usage.return_value = {}
    monkeypatch.setenv("NFL_AUTO_DIAGNOSTIC_UNTIL", "")
    monkeypatch.setattr(runner, "clock", lambda: NOW)
    monkeypatch.setattr(turso, "is_turso_ready", lambda: True)
    monkeypatch.setattr(runner, "NflDatabase", lambda _: db)
    monkeypatch.setattr(runner, "resolve_date_schedule", lambda *a, **kw: games)
    monkeypatch.setattr(runner, "prepare_builder", lambda _: Mock(MODEL_VERSION="test"))
    monkeypatch.setattr(runner, "game_market", lambda *a: object())
    monkeypatch.setattr(runner, "fetch_props", lambda **kw: {})
    monkeypatch.setattr(rotowire, "read_public_html", lambda _: (html, 200))
    monkeypatch.setattr(runner, "fetch_inactives", lambda **kw: rotowire.parse_inactives_html(html, observed_at=NOW))
    monkeypatch.setattr(runner, "fetch_depth", lambda *a, **kw: (depth("NYG", "DET", "ATL", "CAR"), NOW.isoformat()))
    monkeypatch.setattr(runner, "weekly_inputs", lambda *a, **kw: {})
    saves = Mock(side_effect=AssertionError("read-only evaluation must not save"))
    monkeypatch.setattr(runner, "save_run", saves)

    def compute(builder, fixture, market, weekly, all_depth, props, *, now, phase, depth_at, inactives):
        assert phase == "pregame"
        checked_depth(all_depth, fixture, inactives, now)
        return {"input_hash": "fixture"}

    monkeypatch.setattr(runner, "compute", compute)
    assert runner.main(["--evaluate"]) == int(include_failed_matchup)
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [e["game_id"] for e in events if e["event"] == "evaluated"] == ["2026_16_NYG_DET"]
    failures = [e for e in events if e["event"] == "game_failed"]
    if include_failed_matchup:
        assert len(failures) == 1 and failures[0]["game_id"] == "2026_16_ATL_CAR"
        assert "Invalid RotoWire inactive list for ATL" in failures[0]["error"]
    else:
        assert failures == []
    assert not any(e["event"] == "failed" for e in events)
    saves.assert_not_called()

def test_runner_does_not_revert_to_saved_slate_after_one_malformed_duplicate(monkeypatch, capsys):
    from builders import nfl_automation as auto
    from types import SimpleNamespace
    games = [game("NYG", "DET"), game("ATL", "CAR")]
    scheduled = []
    for index, fixture in enumerate(games, start=1):
        scheduled.append({"id":str(index), "date":fixture["Game Time"],
            "season":{"year":fixture["Season"],"type":2},"week":{"number":fixture["Week"]},
            "status":{"type":{"state":"pre","completed":False}},
            "competitions":[{"competitors":[{"homeAway":"away","team":{"abbreviation":fixture["Away Team"]}},
                                             {"homeAway":"home","team":{"abbreviation":fixture["Home Team"]}}]}]})
    scheduled.extend([{"id":"2","status":None}, None])
    get = lambda *a, **kw: SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"events":scheduled})
    db = Mock()
    db.original_pipeline = turso._pipeline
    db.schedule.return_value = games
    db.runs.return_value = {}
    db.rows.return_value = []
    db.usage.return_value = {}
    monkeypatch.setenv("NFL_AUTO_DIAGNOSTIC_UNTIL", "")
    monkeypatch.setattr(runner, "clock", lambda: NOW)
    monkeypatch.setattr(turso, "is_turso_ready", lambda: True)
    monkeypatch.setattr(runner, "NflDatabase", lambda _: db)
    monkeypatch.setattr(runner, "resolve_date_schedule", lambda day, saved, live, **kw:
        auto.resolve_date_schedule(day, saved, live, get=get, **kw))
    monkeypatch.setattr(runner, "prepare_builder", lambda _: Mock(MODEL_VERSION="test"))
    monkeypatch.setattr(runner, "game_market", lambda *a: object())
    monkeypatch.setattr(runner, "fetch_props", lambda **kw: {})
    report=rotowire.parse_inactives_html(page(card("NYG"),card("DET")),observed_at=NOW)
    monkeypatch.setattr(runner, "fetch_inactives", lambda **kw: report)
    monkeypatch.setattr(runner, "fetch_depth", lambda *a, **kw: (depth("NYG","DET"),NOW.isoformat()))
    monkeypatch.setattr(runner, "weekly_inputs", lambda *a, **kw: {})
    def compute(builder, fixture, market, weekly, all_depth, props, *, now, phase, depth_at, inactives):
        assert fixture["ESPN Game ID"]=="1"
        checked_depth(all_depth,fixture,inactives,now)
        return {"input_hash":"fixture"}
    monkeypatch.setattr(runner,"compute",compute)
    assert runner.main(["--evaluate"])==0
    events=[json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [e["game_id"] for e in events if e["event"]=="evaluated"]==["2026_16_NYG_DET"]
    assert any(e["event"]=="schedule_fixture_rejected" and e["event_id"]=="2" for e in events)
    assert not any(e["event"]=="schedule_discovery_unavailable" for e in events)
