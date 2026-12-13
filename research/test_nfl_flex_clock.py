from datetime import datetime, timedelta
import pytest

from builders.nfl_automation import normalize_game, phase_for_game, preview_matches_flex_clock
from builders.nfl_rotowire_props import SourceError

CASES = [
    ("TEN", "JAX", "2026-11-29T21:05:00+00:00", "2026-11-29T13:00:00-05:00"),
    ("NE", "LAC", "2026-11-30T01:20:00+00:00", "2026-11-29T16:05:00-05:00"),
    ("LV", "CLE", "2026-11-29T18:00:00+00:00", "2026-11-29T20:20:00-05:00"),
]


def row(away, home, stamp):
    return {"Season": 2026, "Week": 12, "Game ID": f"2026_12_{away}_{home}",
            "Away Team": away, "Home Team": home, "Game Time": stamp}


@pytest.mark.parametrize("away,home,stale,actual", CASES)
def test_verified_flex_is_used_by_planning_and_save_recheck(away, home, stale, actual):
    stored = row(away, home, stale)
    corrected = normalize_game(stored)
    assert corrected["Game Time"] == actual
    assert normalize_game(row(away, home, actual)) == corrected
    assert stored["Game Time"] == stale
    old_preview = [{"Game Time": stale}]
    new_preview = [{"Game Time": actual}]
    assert not preview_matches_flex_clock(corrected, old_preview)
    assert preview_matches_flex_clock(corrected, new_preview)
    seen = {(corrected["Game ID"], "early"): {}}
    start = datetime.fromisoformat(actual)
    assert phase_for_game(corrected, start - timedelta(minutes=100), seen,
                          game_preview_ready=preview_matches_flex_clock(corrected, old_preview)) == "early_models"
    assert phase_for_game(corrected, start - timedelta(minutes=90), seen) == "pregame"
    assert phase_for_game(corrected, start - timedelta(minutes=9), seen) is None


def test_unverified_clock_and_identity_fail_closed():
    away, home, stale, _ = CASES[0]
    stored = row(away, home, stale)
    for changed in ({"Away Team": "CLE"}, {"Week": 13}, {"Season": 2027},
                    {"Game Time": "2026-11-29T22:00:00+00:00"}):
        with pytest.raises(SourceError, match="flex kickoff"):
            normalize_game({**stored, **changed})
    unrelated = normalize_game(row("NYJ", "MIA", stale))
    assert unrelated["Game Time"] == stale
    assert preview_matches_flex_clock(unrelated, [{}])


def test_week_14_chiefs_bengals_uses_eastern_one_pm_for_fresh_inputs_only():
    stale = "2026-12-13T21:25:00+00:00"
    actual = "2026-12-13T13:00:00-05:00"
    game = {**row("KC", "CIN", stale), "Game ID": "2026_14_KC_CIN", "Week": 14}
    corrected = normalize_game(game)
    assert corrected["Game Time"] == actual
    assert normalize_game({**game, "Game Time": actual}) == corrected
    assert game["Game Time"] == stale
    assert not preview_matches_flex_clock(corrected, [game])
    assert phase_for_game(corrected, datetime.fromisoformat("2026-12-13T11:30:00-05:00"), {}) == "pregame"
    assert phase_for_game(corrected, datetime.fromisoformat(actual), {}) is None
    for patch in ({"Week": 13}, {"Away Team": "CIN", "Home Team": "KC"},
                  {"Game Time": "2026-12-13T21:05:00Z"}, {"Game Time": "2026-12-14T18:00:00Z"}):
        with pytest.raises(SourceError, match="flex kickoff"):
            normalize_game({**game, **patch})
    assert normalize_game({**game, "Game ID": "unrelated"})["Game Time"] == stale
