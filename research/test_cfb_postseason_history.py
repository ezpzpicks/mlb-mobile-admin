from datetime import datetime, timezone

import pandas as pd
import pytest

from shared import cfb_postseason_history as history


KICKOFF = datetime(2026, 12, 19, 1, tzinfo=timezone.utc)


def regulars():
    return [
        dict(id=str(i), season=2026, week=8 + i, seasonType="regular",
             startDate=f"2026-11-{i:02d}T20:00:00Z",
             awayTeam="Indiana", homeTeam="BYU", awayPoints=30, homePoints=21)
        for i in range(1, 7)
    ]


def make_window(games):
    return history.prepare_history(games, season=2026, cutoff=KICKOFF,
                                   teams=("Indiana", "BYU"), canonicalize=lambda s: str(s or "").strip())


def test_original_postseason_week_and_regular_history_remain_separate():
    row = regulars()[0]
    misleading = [
        dict(row, id="101", week=1, seasonType="postseason"),
        dict(row, id="102", week=17, startDate=KICKOFF.isoformat()),
        dict(row, id="103", week=19, startDate="2026-12-20T01:00:00Z"),
        dict(row, id="104", week=18, startDate="2026-12-19T00:30:00"),
        dict(row, id="105", week=18, awayPoints=None),
        dict(row, id="106", week=18, season=2025),
        dict(row, id="107", week=18, historySeasonType=""),
        dict(row, id="108", week=18, awayPoints=float("nan")),
    ]
    window = make_window(regulars() + misleading)
    assert window.model_week == 15
    assert window.game_ids == frozenset(str(i) for i in range(1, 7))
    assert history.input_week(2026, 1) == 1
    with history.use_history(window):
        assert history.input_week(2026, 1) == 15
        assert history.input_week(2025, 1) == 1
        plays = pd.DataFrame({"game_id": [1, "1.0", 6, 101, 102, None], "week": [11, 11, 14, 1, 1, 13]})
        assert list(history.subset(plays, "game_id", window).index) == [0, 1, 2]
        assert history.subset(plays.drop(columns="game_id"), "game_id", window).empty
    assert history.input_week(2026, 1) == 1


def test_missing_team_history_fails_closed():
    games = regulars()
    games[-1]["awayTeam"] = "Other"
    with pytest.raises(ValueError, match="both teams"):
        make_window(games)
    with pytest.raises(ValueError, match="Duplicate"):
        make_window(regulars() + [regulars()[0]])


def test_scoped_result_strength_cannot_use_a_future_or_postseason_score(monkeypatch):
    from builders import cfb_builder, cfb_game_regression
    games = regulars()
    games += [dict(games[-1], id="22", week=1, seasonType="postseason", homePoints=100)]
    window = make_window(games)
    monkeypatch.setattr(cfb_builder, "_espn_games_payload", lambda _: games)
    with history.use_history(window):
        done = cfb_game_regression._completed_schedule(cfb_builder, 2026, window.model_week)
        assert len(done) == 6
        assert set(done["Home Score"]) == {21}


def test_scoped_pbp_and_roster_must_cover_both_teams(monkeypatch):
    from builders import cfb_builder
    games = regulars()
    window = make_window(games)
    monkeypatch.setattr(cfb_builder, "_open_roster_frame", lambda s: pd.DataFrame())
    monkeypatch.setattr(cfb_builder, "_espn_games_payload", lambda _: games)
    monkeypatch.setattr(cfb_builder, "_espn_team_index", lambda: {})
    monkeypatch.setattr(cfb_builder, "_pbp_team_metrics", lambda *_: pd.DataFrame([
        {"Team": "Indiana", "Advanced Plays": 300}, {"Team": "BYU", "Advanced Plays": 0},
        {"Team": "Unrelated", "Advanced Plays": 400}]))
    monkeypatch.setattr(cfb_builder, "_roster_priors", lambda *a, **k: pd.DataFrame([
        {"Team": "Indiana", "Returning Production": .6}, {"Team": "Unrelated", "Returning Production": .7}]))
    with history.use_history(window):
        bundle = cfb_builder._open_feature_bundle(2026, window.model_week)
    assert not bundle["pbp_available"]
    assert not bundle["roster_available"]
