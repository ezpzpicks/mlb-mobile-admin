"""The frozen, market-independent NCAAF drive and matchup forecasts."""
from datetime import datetime, timezone
import json
from math import isfinite
from pathlib import Path
from zoneinfo import ZoneInfo

from builders.cfb_market_relative_matchups import fingerprint, instant


CONFIG = json.loads(
    (Path(__file__).resolve().parents[1] / "config" / "ncaaf_standalone_2026-12-07.json").read_text()
)
MODEL_VERSION = CONFIG["model_version"]
EASTERN = ZoneInfo("America/New_York")
PACE_MIN, PACE_MAX = 7.5, 16.0
MATCHUP_INPUTS = (
    "match_pass_yards", "match_rush_yards", "match_pass_explosive", "match_rush_explosive",
    "match_turnover", "drive_finish", "week_EPA", "week_FEI", "week_special",
    "expected_field", "rest",
)


def active_for(kickoff):
    try:
        date = instant(kickoff).astimezone(EASTERN).date().isoformat()
    except (TypeError, ValueError):
        return False
    return date >= CONFIG["effective_et"]


def _evaluate(kind, inputs):
    model = CONFIG["models"][kind]
    values = {name: float(inputs[name]) if isfinite(inputs[name]) else model["fill"][name]
              for name in model["weights"]}
    predicted = model["intercept"] + sum(model["weights"][name] * value for name, value in values.items())
    return predicted, values


def predict(features):
    def paired(name):
        return features[f"away_{name}"], features[f"home_{name}"]

    away, home = paired("pace")
    score_gap = abs(features["home_score_rating"] - features["away_score_rating"])
    venue = features["home_advantage"]
    pace, pace_inputs = _evaluate("pace", {
        "mean_prior_drives": (away + home) / 2,
        "prior_drive_gap": abs(home - away),
        "combined_seconds_per_drive": sum(paired("secs")),
        "combined_plays_per_drive": sum(paired("drive_plays")),
        "pass_share": sum(paired("pass_share")) / 2,
        "turnover_rate": sum(paired("turnover")) / 2,
        "abs_score_rating_gap": score_gap,
        "neutral": 1 - venue,
    })
    pace = min(PACE_MAX, max(PACE_MIN, pace))
    predictions, fitted = {}, {"pace": pace_inputs}
    for kind, sign in (("margin", -1), ("total", 1)):
        def combine(name):
            visitor, host = paired(name)
            return host + sign * visitor

        predictors = {
            "score_rating": combine("score_rating"),
            "fitted_drive_points": pace * combine("field_rate"),
            "venue": venue,
            **{name: combine(name) for name in MATCHUP_INPUTS},
        }
        if kind == "total":
            predictors.update(pace=pace, abs_margin=score_gap, blowout_tail=max(0., score_gap - 17.))
        predictions[kind], fitted[kind] = _evaluate(kind, predictors)
    margin, total = predictions["margin"], predictions["total"]
    return {
        **predictions, "expected_tempo": pace, "inputs": fitted,
        "home_points": (total + margin) / 2, "away_points": (total - margin) / 2,
    }


def project_live(game, as_of=None):
    from shared.cfb_standalone_inputs import features_for_fixture, verify_fixture

    now, kickoff = instant(as_of or datetime.now(timezone.utc)), instant(game["Game Time"])
    if now >= kickoff or not active_for(kickoff):
        raise ValueError("Standalone projections require a pregame capture in the active season window")
    fixture = verify_fixture(game)
    features = features_for_fixture(fixture, now)
    if not features["latest_history_tip"] < features["input_cutoff"] <= now.timestamp():
        raise ValueError("Standalone drive history must precede the feature cutoff")
    projection = predict(features)
    if not abs(projection["margin"]) < projection["total"] < 160:
        raise ValueError("Standalone points are outside the valid projection range")
    proof = {
        **projection, "model_version": MODEL_VERSION, "status": "provisional",
        "game_id": fixture["gid"], "data_as_of": now.isoformat(), "kickoff": kickoff.isoformat(),
        "feature_cutoff": datetime.fromtimestamp(features["input_cutoff"], timezone.utc).isoformat(),
        "latest_history_tip": datetime.fromtimestamp(features["latest_history_tip"], timezone.utc).isoformat(),
        "away_team": str(game["Away Team"]), "home_team": str(game["Home Team"]),
        "away_id": fixture["away_id"], "home_id": fixture["home_id"],
    }
    proof["sha256"] = fingerprint(proof)
    return proof
