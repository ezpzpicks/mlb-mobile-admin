"""Research must be pregame, market-specific, honest about missing charting."""
import json
from types import SimpleNamespace

import pandas as pd
import pytest

from builders import nfl_prop_matchup_research as research


@pytest.fixture
def inputs():
    stats, pbp = [], []
    for defense in range(24):
        for week in range(1, 5):
            for position, player, pid in [("RB", f"Runner {defense}", f"rb{defense}"), ("WR", f"Receiver {defense}", f"wr{defense}")]:
                stats.append({"season": 2026, "season_type": "REG", "week": week, "player_id": pid,
                    "player_display_name": player, "position": position, "team": f"O{defense:02}", "opponent_team": f"D{defense:02}",
                    "carries": 10 if position == "RB" else 0, "rushing_yards": 70 if defense == 0 and position == "RB" else 30 if position == "RB" else 0,
                    "targets": 2 if position == "RB" else 8, "receptions": 1 if position == "RB" else 6,
                    "receiving_yards": 8 if position == "RB" else 60, "rushing_tds": 0, "receiving_tds": 0,
                    "fantasy_points_ppr": 9 if position == "RB" else 12})
            for i in range(10):
                pbp.append({"season_type": "REG", "week": week, "game_id": f"{week}_O{defense:02}_D{defense:02}", "play_id": i,
                    "posteam": f"O{defense:02}", "defteam": f"D{defense:02}", "rush_attempt": 1, "pass_attempt": 0,
                    "rusher_player_id": f"rb{defense}", "yards_gained": 7 if defense == 0 else 3,
                    "run_location": "middle" if i < 7 else "left", "run_gap": None if i < 7 else "end", "no_play": 0, "qb_kneel": 0})
            for i in range(8):
                pbp.append({"season_type": "REG", "week": week, "game_id": f"{week}_O{defense:02}_D{defense:02}", "play_id": 100 + i,
                    "posteam": f"O{defense:02}", "defteam": f"D{defense:02}", "rush_attempt": 0, "pass_attempt": 1,
                    "receiver_player_id": f"wr{defense}", "passer_player_id": f"qb{defense}", "yards_gained": 10,
                    "complete_pass": 1, "air_yards": 5 if i < 5 else 25 if i < 7 else None,
                    "no_play": 0, "is_screen_pass": None})
    return pd.DataFrame(stats), pd.DataFrame(pbp)


def row(**changes):
    return {"Player": "Runner 0", "Team": "O00", "Opponent": "D00", "Position": "RB", "Slot": "RB1",
        "Market": "Rushing Yards", "Projection": 75, "Market Line": 55.5, "Pick": "Over 55.5", "Pick Odds": -110,
        "Projected Player Attempts": 15, "Role Confidence": 80, **changes}


def test_excludes_current_future_postseason_penalties_and_kneels(inputs):
    stats, pbp = inputs
    future = stats.iloc[[0]].assign(week=5, rushing_yards=5000)
    postseason = stats.iloc[[0]].assign(season_type="POST", rushing_yards=5000)
    invalid = pd.concat([pbp.iloc[[0]].assign(no_play=1, yards_gained=999), pbp.iloc[[0]].assign(qb_kneel=1, yards_gained=-1),
                         pbp.iloc[[0]].assign(week=5, yards_gained=999)], ignore_index=True)
    context = research.build_context(pd.concat([stats, future, postseason]), pd.concat([pbp, invalid]), 2026, 5)
    assert context["throughWeek"] == 4
    assert context["players"]["O00|runner 0"]["season"]["rushing_yards"] == 70
    split = context["playerSplits"]["rb0"]["rush:run_gap"]
    assert split["known"] == split["total"] == 40
    assert split["categories"]["Interior (middle/guard)"]["share"] == .7
    assert context["positionDefense"]["D00|RB|rushing_yards"]["rank"] == 24


def test_unclassified_targets_are_not_short_and_rank_denominators_are_explicit(inputs):
    context = research.build_context(*inputs, 2026, 5)
    split = context["playerSplits"]["wr0"]["receive:target_depth"]
    assert split["known"] == 28 and split["total"] == 32
    assert split["categories"]["Short (0–9 air yards)"]["share"] == pytest.approx(20 / 28, abs=.0001)
    assert "receive:coverage" not in context["playerSplits"]["wr0"]
    report = research.analyse(row(Player="Receiver 0", Position="WR", Slot="WR3", Market="Receptions", Pick="Over 4.5"), context)
    assert any("Slot/outside alignment requires" in s for s in report["missing"])
    assert any("Man/zone".lower() in s for s in report["missing"])
    assert not any(m["label"].startswith("Receiver alignment") for m in report["matchups"])
    assert all(m.get("teams", 24) == 24 for m in report["matchups"])


def test_run_direction_is_never_claimed_to_be_blocking_scheme(inputs):
    report = research.analyse(row(), research.build_context(*inputs, 2026, 5))
    assert report["verdict"] == "supports"
    assert any("run direction is not blocking scheme" in item for item in report["missing"])
    assert any("Interior (middle/guard)" in m["label"] for m in report["matchups"])
    assert not any(m["label"].startswith("Blocking scheme") for m in report["matchups"])
    assert "3.70 yards per projected carry" in report["lineCase"]
    assert report["coverage"] == "partial"


def test_under_reverses_matchup_case_and_does_not_borrow_a_favorable_over_case(inputs):
    context = research.build_context(*inputs, 2026, 5)
    assert research.analyse(row(Pick="Under 85.5", **{"Market Line": 85.5}), context)["verdict"] == "opposes"
    unpriced = research.analyse(row(Pick="Projection only", **{"Market Line": None}), context)
    assert unpriced["verdict"] == "unpriced"
    assert "current line and price" in unpriced["lineCase"]


def test_zero_position_output_uses_all_defense_games_not_only_scoring_weeks(inputs):
    stats, pbp = inputs
    # Removing a position's zero-output row cannot make its defense allowance
    # use only 3 games when the other position records prove 4 games occurred.
    stats = stats[~(stats.team.eq("O00") & stats.position.eq("WR") & stats.week.eq(4))]
    context = research.build_context(stats, pbp, 2026, 5)
    assert context["positionDefense"]["D00|WR|receiving_yards"]["value"] == 45
    assert context["positionDefense"]["D00|WR|receiving_yards"]["games"] == 4


def test_report_is_saved_without_repricing_or_promoting_plays(inputs):
    research.CACHE[(2026, 5)] = research.build_context(*inputs, 2026, 5)
    rows = [row(Grade="Injury hold", _play_probability=.8), row(Market="Anytime TD", Pick="Anytime TD", **{"Market Line": .5})]
    original = [(r["Projection"], r["Market Line"], r["Pick"]) for r in rows]
    try:
        research.attach_rows(SimpleNamespace(), rows, 2026, 5)
    finally:
        research.CACHE.clear()
    assert original == [(r["Projection"], r["Market Line"], r["Pick"]) for r in rows]
    assert rows[0]["Grade"] == "Injury hold"
    report = json.loads(rows[0]["Matchup Research"])
    assert any("80%" in item for item in report["risks"])
    assert any("High event dependence" in item for item in json.loads(rows[1]["Matchup Research"])["risks"])


def test_source_failure_produces_limited_research_not_invented_rates():
    builder = SimpleNamespace(_load_player_stats_season=lambda year: (_ for _ in ()).throw(RuntimeError("offline")))
    rows = research.attach_rows(builder, [row()], 2026, 6)
    report = json.loads(rows[0]["Matchup Research"])
    assert report["verdict"] == "limited" and report["matchups"] == []
    assert any("could not be loaded" in item for item in report["missing"])


def test_game_context_preserves_build_personnel_weather_and_script(inputs):
    lineup = pd.DataFrame([{"Player": "Test QB", "Position": "QB", "Injury Status": "Questionable", "Effective Play Probability": .7}])
    context = research.game_context("O00", "D00", "Home", lineup, pd.DataFrame(),
        {"home_score": 31, "away_score": 17}, 45, -7.5)
    context["weather"] = {"status": "available", "roof": "outdoors", "wind": 20, "temperature": 48}
    report = research.analyse(row(Player="Receiver 0", Position="WR", Market="Receiving Yards", _matchup_game_context=context),
        research.build_context(*inputs, 2026, 5))
    assert any("O00 -7.5" in s for s in report["gameContext"])
    assert any("Test QB" in s and "70%" in s for s in report["gameContext"])
    assert any("20 mph" in s for s in report["gameContext"])
    assert any("reduce late passing volume" in s for s in report["risks"])
    assert any("Wind could" in s for s in report["risks"])



def test_one_broken_report_does_not_stop_other_rows(inputs, monkeypatch):
    real_analyse = research.analyse
    context = research.build_context(*inputs, 2026, 5)
    monkeypatch.setattr(research, "load_context", lambda *_: context)

    def broken_on_one(row, context):
        if row["Player"] == "Broken":
            raise ValueError("bad optional report context")
        return real_analyse(row, context)

    monkeypatch.setattr(research, "analyse", broken_on_one)
    failed = row(Player="Broken", Grade="B Prop", **{"Game ID": "2026_05_ABC_XYZ"})
    good = row(**{"Game ID": "2026_05_ABC_XYZ"})
    research.attach_rows(SimpleNamespace(), [failed, good], 2026, 5)
    fail_report = json.loads(failed["Matchup Research"])
    good_report = json.loads(good["Matchup Research"])
    assert failed["Projection"] == 75 and failed["Grade"] == "B Prop" and failed["Pick"] == "Over 55.5"
    assert fail_report["verdict"] == "limited" and "unavailable" in fail_report["summary"]
    assert fail_report["decision"] == research.decision_identity(failed)
    assert good_report["matchups"]
    assert good_report["decision"] == research.decision_identity(good)
    assert good_report["decision"]["Quote Observed At"] is None
