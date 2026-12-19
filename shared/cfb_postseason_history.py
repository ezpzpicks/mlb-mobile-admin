"""Exact regular-season history for a postseason projection.

ESPN restarts fixture week numbers in the postseason. Keep those numbers on
the fixture and use a separate, date-bounded season context for model inputs.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
import math


@dataclass(frozen=True)
class PostseasonHistory:
    season: int
    cutoff: datetime
    model_week: int
    game_ids: frozenset[str]
    required_teams: frozenset[str]


_ACTIVE = ContextVar("cfb_postseason_history", default=None)


def game_clock(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed if parsed.utcoffset() is not None else None
    except ValueError:
        return None


def season_type(value):
    if isinstance(value, dict):
        value = value.get("type", value.get("id"))
    token = str(value).strip().lower()
    return {"2": 2, "2.0": 2, "regular": 2, "regular season": 2,
            "3": 3, "3.0": 3, "postseason": 3, "post season": 3}.get(token)


def numeric_game_id(value):
    # Parquet can represent the native integer identifier as an integer string
    # or a float after null coercion. Do not admit an unknown/noninteger ID.
    token = str(value).strip().removesuffix(".0")
    return token if token.isascii() and token.isdecimal() else ""


def final_score(value):
    try:
        n = float(value)
        return int(n) if math.isfinite(n) and n >= 0 and n.is_integer() else None
    except (TypeError, ValueError, OverflowError):
        return None


def prepare_history(payload, *, season, cutoff, teams, canonicalize):
    if cutoff.utcoffset() is None:
        raise ValueError("Postseason model history requires a timezone-aware kickoff")
    required = frozenset(canonicalize(team) for team in teams)
    if len(required) != 2 or "" in required:
        raise ValueError("Postseason model history requires two distinct canonical teams")
    accepted = {}
    seen = set()
    for row in payload:
        if str(row.get("season")) != str(season) or season_type(row.get("historySeasonType", row.get("seasonType"))) != 2:
            continue
        game_id = numeric_game_id(row.get("id"))
        if not game_id:
            continue
        if game_id in seen:
            raise ValueError("Duplicate regular-season game ID in postseason history")
        seen.add(game_id)
        clock = game_clock(row.get("startDate"))
        away_score, home_score = final_score(row.get("awayPoints")), final_score(row.get("homePoints"))
        away, home = canonicalize(row.get("awayTeam")), canonicalize(row.get("homeTeam"))
        week = final_score(row.get("week"))
        if (clock is None or clock >= cutoff or away_score is None or home_score is None
                or not away or not home or away == home or week is None):
            continue
        accepted[game_id] = (week, away, home)
    if any(sum(team in row[1:] for row in accepted.values()) < 6 for team in required):
        raise ValueError("Postseason model requires at least six completed regular-season games for both teams")
    return PostseasonHistory(int(season), cutoff, max(row[0] for row in accepted.values()) + 1,
                             frozenset(accepted), required)


@contextmanager
def use_history(history):
    token = _ACTIVE.set(history)
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def current_history(season):
    history = _ACTIVE.get()
    return history if history is not None and history.season == int(season) else None


def input_week(season, fixture_week):
    history = current_history(season)
    return history.model_week if history else fixture_week


def subset(frame, identifier, history):
    if history is None or frame.empty:
        return frame
    if identifier not in frame:
        return frame.iloc[0:0].copy()
    return frame[frame[identifier].map(numeric_game_id).isin(history.game_ids)].copy()
