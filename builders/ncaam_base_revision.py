"""Frozen pace fit and prior-slate opponent/tempo response for the NCAAM base."""
from datetime import date
from functools import lru_cache
import json
import math
from pathlib import Path

from builders.ncaam_matchup_grades import policy_digest
from builders.ncaam_overtime import overtime_allowance

MODEL_VERSION = "ncaam-v0.21-pace-opponent-response-2026-12-07"
ACTIVE_FROM = "2026-12-07"
SPREAD_VERSION = "ncaam-spread-opponent-pace-response-2026-12-07-v1"
TOTAL_VERSION = "ncaam-total-fitted-pace-overtime-2026-12-07-v1"
PACE_METHOD = "ncaam-paired-tempo-fit-2026-12-07-v1"
HALF_LIFE_DAYS = 25
RIDGE = 24.0
MIN_HISTORY = 3
MAX_MARGIN_DELTA = 3.0

# Count, weight, and weighted sums for the two predictors and signed error.
EMPTY_MOMENTS = [0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
SEED_PATH = Path(__file__).resolve().parents[1] / "shared/data/ncaam-base-response-seed-2026-12-07.json"


def fitted_pace(away, home, national, neutral):
    return (national - 0.5272897522402965
            + 0.9447688784819649 * (away + home - 2 * national)
            - 0.016221025744629195 * abs(away - home)
            - 0.4307789350915049 * neutral)


def context_point(own, opponent, pace):
    return (opponent["offense"] - opponent["defense"]) / 10, (pace - own["tempo"]) / 4


def decay(days):
    return 2.0 ** (-days / HALF_LIFE_DAYS)


def add_game(moments, weight, quality, pace_gap, error):
    terms = (1, weight, weight * quality, weight * pace_gap, weight * error,
             weight * quality**2, weight * quality * pace_gap, weight * pace_gap**2,
             weight * quality * error, weight * pace_gap * error)
    return [total + term for total, term in zip(moments, terms)]


def context_response(moments, point):
    if (not isinstance(moments, list) or len(moments) != len(EMPTY_MOMENTS)
        or any(type(value) not in (int, float) or not math.isfinite(value) for value in moments)):
        raise ValueError("Invalid NCAAM response statistics.")
    games, weight, x, y, error, xx, xy, yy, xe, ye = moments
    if (type(games) is not int or not 0 <= games or not 0 <= weight <= games + 1e-8
        or (games > 0 and weight <= 0) or (games == 0 and moments != EMPTY_MOMENTS)):
        raise ValueError("Invalid NCAAM response sample.")
    if games < MIN_HISTORY:
        return 0.0
    center_x, center_y = x / weight, y / weight
    xx, xy, yy = xx - x * center_x, xy - x * center_y, yy - y * center_y
    if min(xx, yy) < -1e-8 or xy * xy > xx * yy + 1e-6:
        raise ValueError("Invalid NCAAM response covariance.")
    xx, yy = xx + RIDGE, yy + RIDGE
    xe, ye = xe - center_x * error, ye - center_y * error
    det = xx * yy - xy * xy
    return ((yy * xe - xy * ye) * (point[0] - center_x)
            + (xx * ye - xy * xe) * (point[1] - center_y)) / det


@lru_cache(maxsize=1)
def response_seed():
    return json.loads(SEED_PATH.read_text())


def prior_team_moments(team_ids, slate_day, season, settled_games):
    """Combine the pre-cutover archive with eligible earlier-slate finals."""
    seed = response_seed()
    slate = date.fromisoformat(slate_day)
    anchor = date.fromisoformat(seed["as_of_date"])
    anchor_weight = decay((slate - anchor).days)
    seeded = seed["teams"] if seed["season"] == season and slate >= anchor else {}
    moments = {}
    for team_id in team_ids:
        count, *sums = seeded.get(team_id, EMPTY_MOMENTS)
        moments[team_id] = [count, *(value * anchor_weight for value in sums)]
    for game in settled_games:
        weight = decay((slate - date.fromisoformat(game["day"])).days)
        error = (game["actual_margin"] - game["reference_margin"]) / 2
        inputs = game["team_inputs"]
        for side, other, sign in (("away", "home", -1), ("home", "away", 1)):
            team_id = game[side + "_id"]
            if team_id in moments:
                quality, pace_gap = context_point(inputs[side], inputs[other], game["reference_pace"])
                moments[team_id] = add_game(moments[team_id], weight, quality, pace_gap, sign * error)
    return moments


def revise_projection(reference, history, court, neutral):
    """Apply the replayed base formulas to the validated v0.16 components."""
    away, home = (reference["team_inputs"][side] for side in ("away", "home"))
    national = reference["national_benchmark"]["metrics"]["tempo"]["mean"]
    ref_pace = reference["possessions"]
    pace = fitted_pace(away["tempo"], home["tempo"], national, neutral)
    response_away = context_response(history["away"], context_point(away, home, ref_pace))
    response_home = context_response(history["home"], context_point(home, away, ref_pace))
    delta = max(-MAX_MARGIN_DELTA, min(MAX_MARGIN_DELTA, response_home - response_away))
    margin = reference["margin"] + delta

    ref_total = reference["market_models"]["total"]
    ratio = pace / ref_pace
    regulation = ref_total["regulation_total"] * ratio
    core_margin = court + (ref_total["base_home_margin"] - court) * ratio
    overtime = overtime_allowance(regulation, core_margin, home_court=court, neutral_site=neutral)
    total = overtime["total_including_expected_overtime"]
    away_points, home_points = (total - margin) / 2, (total + margin) / 2
    if not (45 < pace < 95 and 0 < away_points < 200 and 0 < home_points < 200):
        raise ValueError("Revised base produced unsupported pace or scores.")

    spread = reference["market_models"]["spread"]
    payload = dict(reference, model_version=MODEL_VERSION, possessions=pace, total=total, margin=margin,
        away_points=away_points, home_points=home_points,
        tempo_model={**reference["tempo_model"], "method": PACE_METHOD},
        market_models={"policy": MODEL_VERSION,
            "spread": {"model_version": SPREAD_VERSION, "margin": margin,
                "away_points": spread["away_points"] - delta / 2,
                "home_points": spread["home_points"] + delta / 2},
            "total": {**ref_total, "model_version": TOTAL_VERSION, "regulation_total": regulation,
                "base_home_margin": core_margin, "overtime": overtime, "total": total}},
        base_revision={"reference": reference, "team_history": history})
    payload["sha256"] = policy_digest({key: value for key, value in payload.items() if key != "sha256"})
    return payload
