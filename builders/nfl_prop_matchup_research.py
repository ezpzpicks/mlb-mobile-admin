"""Auditable, market-specific matchup research saved with every new NFL prop.

Observed current-season samples are separate from the model's blended estimates.
All observations stop BEFORE the projection week. Depth-chart WR1/WR2/WR3 is
never treated as receiver alignment, and run gap is never called zone/gap scheme.
This layer explains/reviews the existing model; it does not fit new coefficients
or turn descriptive allowance rankings into calibrated win probabilities.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import re
from typing import Any

import numpy as np
import pandas as pd

VERSION = "nfl-prop-matchup-research-v2"
DECISION_FIELDS = (
    "Game ID", "Game Time", "Market Line", "Pick", "Pick Odds", "Projection",
    "Build Phase", "Build At", "Quote Observed At",
)
DECISION_NUMBERS = {"Market Line", "Pick Odds", "Projection"}
DECISION_STAMPS = {"Game Time", "Build Phase", "Build At", "Quote Observed At"}
UNAVAILABLE = "Verified matchup research inputs could not be loaded for this build."
STORAGE_COLUMNS = ["Matchup Research", "Matchup Research Version", "Matchup Summary", "Matchup Verdict"]
CACHE: dict[tuple[int, int], dict] = {}
PBP_SOURCE = "https://github.com/nflverse/nflverse-data/releases/tag/pbp"
STATS_SOURCE = "https://github.com/nflverse/nflverse-data/releases/tag/player_stats"
PART_SOURCE = "https://nflreadr.nflverse.com/articles/dictionary_participation.html"
FTN_SOURCE = "https://nflreadr.nflverse.com/articles/dictionary_ftn_charting.html"

MARKET_METRICS = {
    "Passing Attempts": ("attempts", "pass attempts/game"),
    "Passing Completions": ("completions", "completions/game"),
    "Passing Yards": ("passing_yards", "passing yards/game"),
    "Passing TDs": ("passing_tds", "passing TDs/game"),
    "Interceptions": ("interceptions", "interceptions/game"),
    "Rushing Attempts": ("carries", "carries/game"),
    "Rushing Yards": ("rushing_yards", "rushing yards/game"),
    "Targets": ("targets", "targets/game"),
    "Receptions": ("receptions", "receptions/game"),
    "Receiving Yards": ("receiving_yards", "receiving yards/game"),
    "Anytime TD": ("skill_tds", "rushing + receiving TDs/game"),
}
STAT_METRICS = list(dict.fromkeys([m[0] for m in MARKET_METRICS.values()] + ["fantasy_points_ppr"]))


def num(value: Any) -> float | None:
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError, OverflowError):
        return None


def text(value: Any) -> str:
    return "" if value is None or (not isinstance(value, str) and pd.isna(value)) else str(value).strip()


def name(value: Any) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", "", text(value).lower())).strip()


def decision_identity(row: dict) -> dict:
    """Represent the exact persisted market and forecast; blanks remain null."""
    return {field: (num(row.get(field)) if field in DECISION_NUMBERS else (text(row.get(field)) or None))
            for field in DECISION_FIELDS}


def bind_saved_decision(row: dict, *, initial_save: bool = False) -> None:
    """Fill save-owned stamps without reattaching research to a different prop."""
    raw = row.get("Matchup Research")
    if not raw:
        return
    try:
        report = json.loads(raw)
        if report.get("version") != VERSION:
            return  # A v1 report has no proof and must not be upgraded.
        frozen, current = report["decision"], decision_identity(row)
        if set(frozen) != set(current) or any(
            frozen[k] != current[k]
            and not (initial_save and k in DECISION_STAMPS and frozen[k] is None)
            for k in DECISION_FIELDS
        ):
            raise ValueError("Matchup research belongs to a different decision.")
        report["decision"] = current
        row["Matchup Research"] = json.dumps(report, separators=(",", ":"), allow_nan=False)
    except (KeyError, TypeError, ValueError, AttributeError):
        # Keep the projection, price and grade even if optional research is
        # malformed or belongs to a different quote.
        for column in STORAGE_COLUMNS:
            row[column] = ""


def unavailable_context(season: int, week: int) -> dict:
    return {"season": int(season), "throughWeek": max(0, int(week) - 1),
            "missing": [UNAVAILABLE], "unavailable": True}


def team_key(value: Any) -> str:
    key = text(value).upper()
    return {"ARZ": "ARI", "BLT": "BAL", "CLV": "CLE", "HST": "HOU", "OAK": "LV",
            "SD": "LAC", "STL": "LAR", "LA": "LAR", "WSH": "WAS", "JAC": "JAX"}.get(key, key)


def col(frame: pd.DataFrame, *names: str, default=None) -> pd.Series:
    out = pd.Series(default, index=frame.index, dtype=object)
    for key in reversed(names):
        if key in frame:
            values = frame[key].replace("", np.nan)
            out = values.astype(object).where(values.notna(), out)
    return out


def before_week(frame: pd.DataFrame, season: int, week: int) -> pd.DataFrame:
    if frame is None or frame.empty or "week" not in frame:
        return pd.DataFrame()
    mask = pd.to_numeric(frame.week, errors="coerce").between(1, int(week) - 1)
    if "season" in frame:
        mask &= pd.to_numeric(frame.season, errors="coerce").eq(int(season))
    if "season_type" in frame:
        mask &= frame.season_type.astype(str).str.upper().eq("REG")
    return frame.loc[mask].copy().reset_index(drop=True)


def _benchmarks(frame: pd.DataFrame, group: list[str], value: str, denominator: str,
                games: dict[str, int]) -> dict[str, dict]:
    """Rank allowance ascending: 1 = fewest allowed. Keep the actual pool size."""
    output = {}
    if frame.empty:
        return output
    for keys, sample in frame.groupby(group, dropna=False):
        keys = keys if isinstance(keys, tuple) else (keys,)
        valid = sample[value].notna() & sample[denominator].notna()
        sample = sample.loc[valid]
        if sample.empty:
            continue
        sums = sample.groupby("defense")[[value, denominator]].sum(min_count=1)
        charted_games = sample.groupby("defense").week.nunique()
        rates = sums[value] / sums[denominator].replace(0, np.nan)
        rates = rates.dropna()
        ranks = rates.rank(method="min", ascending=True)
        league = sample[value].sum() / max(sample[denominator].sum(), 1)
        for defense, rate in rates.items():
            output["|".join([defense, *map(str, keys)])] = {
                "value": round(float(rate), 4), "league": round(float(league), 4),
                "rank": int(ranks[defense]), "teams": len(rates),
                "games": int(charted_games.get(defense, 0)), "sample": int(sums.loc[defense, denominator]),
            }
    return output


def build_context(stats: pd.DataFrame, pbp: pd.DataFrame, season: int, week: int) -> dict:
    """Reduce season data to compact, JSON-safe observed usage and matchups."""
    out = {"version": VERSION, "season": int(season), "throughWeek": max(0, int(week) - 1),
           "observedAt": datetime.now(timezone.utc).isoformat(), "players": {},
           "positionDefense": {}, "playerSplits": {}, "splitDefense": {}, "missing": []}
    stats = before_week(stats, season, week)
    if stats.empty:
        out["missing"].append("Current-season player statistics are unavailable before this game week.")
        return out
    stats["pid"] = col(stats, "player_id", "gsis_id", default="").map(text)
    stats["player"] = col(stats, "player_display_name", "full_name", "player_name", default="").map(name)
    stats["team"] = col(stats, "recent_team", "team", default="").map(team_key)
    stats["defense"] = col(stats, "opponent_team", default="").map(team_key)
    stats["position"] = col(stats, "position", "position_group", default="").map(text).replace({"FB": "RB"})
    stats = stats[stats.team.ne("") & stats.defense.ne("") & stats.player.ne("")].copy()
    if stats.empty:
        out["missing"].append("Player/team/opponent identities are unavailable.")
        return out
    for metric in STAT_METRICS + ["rushing_tds", "receiving_tds"]:
        stats[metric] = pd.to_numeric(col(stats, metric), errors="coerce")
    stats["skill_tds"] = stats.rushing_tds + stats.receiving_tds
    # One NFL defense plays at most once in a regular-season week. Use all
    # opponents' player rows, including weeks with zero production at a position.
    games = stats.groupby("defense").week.nunique().astype(int).to_dict()
    position_totals = stats.groupby(["defense", "position"])[STAT_METRICS].sum(min_count=1)
    for position in ("QB", "RB", "WR", "TE"):
        for metric in STAT_METRICS:
            if stats[metric].notna().sum() == 0:
                continue
            values = {}
            for defense, count in games.items():
                key = (defense, position)
                value = position_totals.loc[key, metric] if key in position_totals.index else 0.0
                if num(value) is not None:
                    values[defense] = float(value) / count
            rates = pd.Series(values, dtype=float)
            ranks = rates.rank(method="min", ascending=True)
            league = sum(values[d] * games[d] for d in values) / max(sum(games[d] for d in values), 1)
            for defense, value in values.items():
                out["positionDefense"][f"{defense}|{position}|{metric}"] = {
                    "value": round(value, 4), "league": round(league, 4),
                    "rank": int(ranks[defense]), "teams": len(values), "games": games[defense],
                }
    for (team, player), rows in stats.groupby(["team", "player"]):
        rows = rows.sort_values("week")
        weekly = rows.groupby("week")[STAT_METRICS].sum(min_count=1)
        recent = weekly.tail(4)
        entry = {"id": text(rows.pid.iloc[-1]), "games": len(weekly), "recentGames": len(recent),
                 "position": text(rows.position.iloc[-1]), "season": {}, "recent": {}, "shares": {}}
        for metric in STAT_METRICS:
            if weekly[metric].notna().any():
                entry["season"][metric] = round(float(weekly[metric].mean()), 3)
                entry["recent"][metric] = round(float(recent[metric].mean()), 3)
        teammates = stats[stats.team.eq(team) & stats.week.isin(weekly.index)]
        for metric in ("attempts", "carries", "targets"):
            total = teammates[metric].sum(min_count=1)
            player_total = rows[metric].sum(min_count=1)
            if num(total) and num(player_total) is not None:
                entry["shares"][metric] = round(float(player_total / total), 4)
        out["players"][f"{team}|{player}"] = entry

    pbp = before_week(pbp, season, week)
    if pbp.empty:
        out["missing"].append("Current-season play-type charting is unavailable before this game week.")
        return out
    if "no_play" in pbp:
        pbp = pbp[pd.to_numeric(pbp.no_play, errors="coerce").fillna(0).ne(1)].copy()
    if "play_type" in pbp:
        pbp = pbp[~pbp.play_type.astype(str).eq("no_play")].copy()
    if {"game_id", "play_id"}.issubset(pbp.columns):
        pbp = pbp.drop_duplicates(["game_id", "play_id"]).copy()
    pbp["defense"] = col(pbp, "defteam", default="").map(team_key)
    pbp["yards"] = pd.to_numeric(col(pbp, "yards_gained"), errors="coerce")
    pbp["caught"] = pd.to_numeric(col(pbp, "complete_pass"), errors="coerce")
    ids = stats[stats.pid.ne("")].sort_values("week").drop_duplicates("pid", keep="last").set_index("pid").position.to_dict()
    rush = pbp[pd.to_numeric(col(pbp, "rush_attempt"), errors="coerce").eq(1)
               & ~pd.to_numeric(col(pbp, "qb_kneel"), errors="coerce").eq(1)].copy()
    rush["pid"] = col(rush, "rusher_player_id", default="").map(text)
    rush["position"] = rush.pid.map(ids)
    gap = col(rush, "run_gap", default="").map(text).str.lower()
    location = col(rush, "run_location", default="").map(text).str.lower()
    rush["run_gap_group"] = np.select([location.eq("middle") | gap.eq("guard"), gap.eq("tackle"), gap.eq("end")],
                                       ["Interior (middle/guard)", "Off tackle", "Around end"], default="")
    rec = pbp[pd.to_numeric(col(pbp, "pass_attempt"), errors="coerce").eq(1)
              & ~pd.to_numeric(col(pbp, "sack"), errors="coerce").eq(1)].copy()
    rec["pid"] = col(rec, "receiver_player_id", default="").map(text)
    rec["position"] = rec.pid.map(ids)
    qb = rec.copy()
    qb["pid"] = col(qb, "passer_player_id", default="").map(text)
    qb["position"] = "QB"
    # Include interceptions/throwaways in passing splits, but not in targeted
    # receiver splits. Missing target depth remains unknown, never short.
    rec = rec[rec.pid.ne("")].copy()
    for frame, prefix in ((rush, "rush"), (rec, "receive"), (qb, "pass")):
        frame = frame[frame.pid.ne("") & frame.defense.ne("") & frame.position.notna()].copy()
        if frame.empty:
            continue
        facets = {"run_gap": "run_gap_group"} if prefix == "rush" else {}
        if prefix != "rush":
            air = pd.to_numeric(col(frame, "air_yards"), errors="coerce")
            frame["depth"] = np.select([air.lt(0), air.between(0, 9.999), air.between(10, 19.999), air.ge(20)],
                                        ["Behind line of scrimmage", "Short (0–9 air yards)", "Intermediate (10–19 air yards)", "Deep (20+ air yards)"], default="")
            facets["target_depth"] = "depth"
            coverage = col(frame, "defense_man_zone_type", default="").map(text).str.upper()
            frame["coverage"] = coverage.where(coverage.isin(["MAN", "ZONE"]), "")
            facets["coverage"] = "coverage"
            route = col(frame, "route", default="").map(text).str.upper()
            frame["charted_route"] = route.where(route.isin(["CORNER", "DEEP OUT", "GO", "HITCH/CURL", "IN/DIG", "POST", "QUICK OUT", "SCREEN", "SHALLOW CROSS/DRAG", "SLANT", "SWING", "TEXAS/ANGLE", "WHEEL"]), "")
            facets["route"] = "charted_route"
            for facet, source_column in (("screen", "is_screen_pass"), ("play_action", "is_play_action"), ("pressure", "was_pressure")):
                values = col(frame, source_column, default="").map(text).str.lower()
                frame[facet] = values.map({"true": "Yes", "false": "No", "1": "Yes", "0": "No", "1.0": "Yes", "0.0": "No"}).fillna("")
                facets[facet] = facet
        # These columns are consumed only if supplied by actual play charting.
        # They are deliberately not derived from WR depth-chart order/run gap.
        alignment = col(frame, "receiver_alignment", default="").map(text).str.lower()
        frame["alignment"] = alignment.where(alignment.isin(["slot", "outside", "inline", "backfield"]), "")
        concept = col(frame, "run_concept", default="").map(text).str.lower()
        frame["concept"] = concept.where(concept.isin(["inside zone", "outside zone", "duo", "power", "counter", "draw", "other gap"]), "")
        facets.update({"run_scheme": "concept"} if prefix == "rush" else {"alignment": "alignment"})
        frame["one"] = 1.0
        frame["explosive"] = (frame.yards >= (10 if prefix == "rush" else 20)).astype(float)
        for facet, column in facets.items():
            known = frame[frame[column].ne("")].copy()
            if known.empty:
                continue
            facet_key = f"{prefix}:{facet}"
            for pid, plays in known.groupby("pid"):
                total = int(frame.pid.eq(pid).sum())
                counts = plays[column].value_counts()
                out["playerSplits"].setdefault(pid, {})[facet_key] = {
                    "known": len(plays), "total": total,
                    "categories": {str(category): {"share": round(int(count) / len(plays), 4), "sample": int(count)}
                                   for category, count in counts.items()},
                }
            known["category"] = known[column]
            for metric, value in (("efficiency", "yards"), ("catch_rate", "caught"), ("explosive_rate", "explosive")):
                if metric == "catch_rate" and prefix == "rush":
                    continue
                for k, benchmark in _benchmarks(known, ["position", "category"], value, "one", games).items():
                    defense, position, category = k.split("|", 2)
                    out["splitDefense"][f"{defense}|{position}|{facet_key}|{category}|{metric}"] = benchmark
    return out


def load_context(builder: Any, season: int, week: int) -> dict:
    key = (int(season), int(week))
    if key in CACHE:
        return CACHE[key]
    # Reuse existing, narrowly projected loaders. Merge charting on exact play
    # identity and only retain columns relevant to this research report.
    stats = builder._load_player_stats_season(int(season))
    pbp = before_week(builder._load_pbp_season(int(season)), season, week)
    for loader, game_column, play_column, wanted in [
        ("_load_participation_season", "nflverse_game_id", "play_id", ["route", "defense_man_zone_type", "was_pressure"]),
        ("_load_ftn_charting_season", "nflverse_game_id", "nflverse_play_id", ["is_screen_pass", "is_play_action"]),
    ]:
        if pbp.empty:
            break
        try:
            charted = getattr(builder, loader)(int(season))
        except Exception:
            # Missing optional charting is an explicit missing-data item in
            # the report, not a reason to erase verified stats/run/depth data.
            continue
        if charted is None or charted.empty or game_column not in charted or play_column not in charted:
            continue
        columns = [c for c in wanted if c in charted and c not in pbp]
        if not columns:
            continue
        charted = charted[[game_column, play_column, *columns]].copy()
        charted = charted.rename(columns={game_column: "game_id", play_column: "play_id"})
        charted["play_id"] = pd.to_numeric(charted.play_id, errors="coerce")
        pbp = pbp.merge(charted.drop_duplicates(["game_id", "play_id"]), on=["game_id", "play_id"], how="left", validate="many_to_one")
    context = build_context(stats, pbp, season, week)
    CACHE[key] = context
    return context


def _matchup(label: str, benchmark: dict, unit: str) -> dict:
    return {"label": label, "detail": f"{benchmark['value']:.2f} {unit}; league {benchmark['league']:.2f}", **benchmark}


def game_context(team: str, opponent: str, home_away: str, lineup: pd.DataFrame,
                 opponent_lineup: pd.DataFrame, projection: dict,
                 market_total: float | None, home_spread: float | None) -> dict:
    """Save the actual lineup/game assumptions used by this build, not hindsight."""
    own = num(projection.get("home_score" if home_away == "Home" else "away_score"))
    other = num(projection.get("away_score" if home_away == "Home" else "home_score"))
    personnel = []
    for label, frame in ((team, lineup), (opponent, opponent_lineup)):
        if frame is None or frame.empty:
            continue
        for row in frame.to_dict("records"):
            player = text(row.get("Player"))
            probability = num(row.get("Effective Play Probability"))
            status = text(row.get("Injury Status"))
            if player and player.upper() not in ("TBD", "UNKNOWN") and (probability is not None and probability < .9):
                personnel.append({"team": label, "player": player, "position": text(row.get("Position")),
                                  "status": status, "probability": probability})
    return {"projectedMargin": own - other if own is not None and other is not None else None,
            "marketTotal": num(market_total), "marketSpread": num(home_spread) if home_away == "Home" else -float(home_spread) if num(home_spread) is not None else None,
            "personnel": personnel}


def analyse(row: dict, context: dict) -> dict:
    market, position = text(row.get("Market")), text(row.get("Position")).upper()
    player, team, opponent = text(row.get("Player")), text(row.get("Team")), text(row.get("Opponent"))
    usage, matchups, risks, missing, signs = [], [], [], list(context.get("missing", [])), []
    game_notes = []
    game = row.get("_matchup_game_context")
    game = game if isinstance(game, dict) else {}
    if game.get("unavailable"):
        missing.append("Saved personnel and game conditions could not be added to this report.")
    spread, total, margin = num(game.get("marketSpread")), num(game.get("marketTotal")), num(game.get("projectedMargin"))
    if spread is not None and total is not None:
        game_notes.append(f"Saved game market: {team} {spread:+.1f}; total {total:.1f}.")
    if margin is not None:
        game_notes.append(f"Model game script: {team} projected {'ahead' if margin >= 0 else 'behind'} by {abs(margin):.1f} points; this is an estimate.")
        if margin >= 10 and (market.startswith("Passing") or market in ("Receptions", "Receiving Yards", "Targets")):
            risks.append("A sizeable projected lead could reduce late passing volume.")
        elif margin <= -10 and market.startswith("Rushing") and position == "RB":
            risks.append("A sizeable projected deficit could reduce late rushing volume.")
    for person in game.get("personnel", []):
        own = person.get("team") == team
        relevant = (own and person.get("position") in ("QB", "C", "G", "T", "OT", "OG", "LT", "LG", "RG", "RT")) or (not own)
        if relevant:
            game_notes.append(f"Lineup watch: {person['team']} {person['player']} ({person['position']}), {person['status'] or 'availability uncertain'}; model availability {person['probability']:.0%}.")
    weather = game.get("weather") or {}
    if weather and weather.get("status") == "unavailable":
        missing.append("Current weather was unavailable at this build.")
    elif weather:
        roof, wind, temperature = text(weather.get("roof")), num(weather.get("wind")), num(weather.get("temperature"))
        details = [f"roof {roof}"] if roof else []
        if wind is not None:
            details.append(f"wind {wind:.0f} mph")
        if temperature is not None:
            details.append(f"temperature {temperature:.0f}°F")
        if details:
            game_notes.append("Weather used by the build: " + ", ".join(details) + ".")
        if wind is not None and wind >= 15 and (market.startswith("Passing") or market == "Receiving Yards"):
            risks.append("Wind could affect downfield passing efficiency.")
    observed = context.get("players", {}).get(f"{team}|{name(player)}", {})
    metric, unit = MARKET_METRICS.get(market, ("", ""))
    count = observed.get("games", 0)
    if count:
        historical = observed.get("season", {}).get(metric)
        recent = observed.get("recent", {}).get(metric)
        if historical is not None:
            usage.append(f"Season: {historical:.1f} {unit} across {count} recorded games; last {observed['recentGames']}: {recent:.1f}.")
        opportunity = "attempts" if market.startswith("Passing") or market == "Interceptions" else "carries" if market.startswith("Rushing") else "targets"
        share = observed.get("shares", {}).get(opportunity)
        if share is not None:
            usage.append(f"Observed share of team {opportunity}: {share:.0%} in the player's recorded games.")
    else:
        missing.append("No unambiguous current-season player usage sample for this team.")
    if count < 3:
        risks.append("Limited current-season usage sample (fewer than 3 recorded games).")
    if market.startswith("Passing") or market == "Interceptions":
        workload, workload_label = num(row.get("Projected Player Attempts")), "pass attempts"
    elif market.startswith("Rushing"):
        workload, workload_label = num(row.get("Projected Player Attempts")), "carries"
    else:
        workload, workload_label = num(row.get("Projected Targets")), "targets"
    if workload is not None and workload > 0:
        usage.insert(0, f"Projected workload: {workload:.1f} {workload_label}.")
        opportunity_metric = "attempts" if workload_label == "pass attempts" else "carries" if workload_label == "carries" else "targets"
        recent_workload = observed.get("recent", {}).get(opportunity_metric)
        if recent_workload and abs(workload / recent_workload - 1) >= .25:
            risks.append(f"Projected {workload_label} ({workload:.1f}) differ by {workload / recent_workload - 1:+.0%} from the last {observed['recentGames']} recorded games ({recent_workload:.1f}); the workload assumption matters.")
    if position in ("RB", "WR", "TE") and not market.startswith("Rushing"):
        routes, participation = num(row.get("Projected Routes")), num(row.get("Route Participation"))
        if routes is not None and routes > 0 and participation is not None:
            usage.append(f"Model estimate: {routes:.1f} routes; {participation:.0%} route participation (not tracked alignment).")
    pick, line, projection = text(row.get("Pick")), num(row.get("Market Line")), num(row.get("Projection"))
    direction = -1 if pick.lower().startswith("under") else 1 if pick.lower().startswith("over") or market == "Anytime TD" else 0
    broad = context.get("positionDefense", {}).get(f"{opponent}|{position}|{metric}")
    if broad:
        matchups.append(_matchup(f"{opponent} vs {position}: {unit}", broad, unit))
        if broad["games"] >= 3 and broad["teams"] >= 24 and broad["league"] > 0:
            signs.append(direction * (broad["value"] / broad["league"] - 1))
    else:
        missing.append("A current-season defensive allowance benchmark for this position/market is unavailable.")
    ppr = context.get("positionDefense", {}).get(f"{opponent}|{position}|fantasy_points_ppr")
    if ppr:
        matchups.append(_matchup(f"{opponent} vs {position}: PPR points", ppr, "PPR points/game"))
    else:
        missing.append("Published PPR points allowed for this position are unavailable in the connected statistics.")
    prefix = "pass" if market.startswith("Passing") or market == "Interceptions" else "rush" if market.startswith("Rushing") else "receive"
    facets = ["run_gap", "run_scheme"] if prefix == "rush" else ["target_depth", "coverage", "route", "alignment", "screen", "play_action", "pressure"]
    player_splits = context.get("playerSplits", {}).get(observed.get("id", ""), {})
    facet_labels = {"run_gap": "Run direction/gap", "run_scheme": "Blocking scheme", "target_depth": "Target depth", "coverage": "Man/zone coverage", "route": "Charted route", "alignment": "Receiver alignment", "screen": "Screen pass", "play_action": "Play-action pass", "pressure": "Pressured pass attempt"}
    for facet in facets:
        facet_key = f"{prefix}:{facet}"
        split = player_splits.get(facet_key)
        if not split:
            if facet == "alignment":
                missing.append("Slot/outside alignment requires a verified charting feed; WR1/WR2/WR3 is depth order.")
            elif facet == "run_scheme":
                missing.append("Inside-zone/outside-zone and gap schemes require a verified charting feed; run direction is not blocking scheme.")
            elif facet in ("coverage", "route"):
                missing.append(f"Current-season {facet_labels[facet].lower()} charting is unavailable.")
            continue
        weighted, league_weighted, covered = 0.0, 0.0, 0.0
        weighted_metric = "catch_rate" if market in ("Receptions", "Passing Completions") else "efficiency"
        for category, detail in sorted(split["categories"].items(), key=lambda x: -x[1]["share"]):
            bench = context.get("splitDefense", {}).get(f"{opponent}|{position}|{facet_key}|{category}|{weighted_metric}")
            share = detail["share"]
            label = f"{facet_labels[facet]} · {category}"
            entry = {"label": label, "playerShare": share, "playerSample": detail["sample"],
                     "knownSample": split["known"], "totalSample": split["total"],
                     "detail": f"{share:.0%} of {split['known']} classified opportunities ({split['total']} total)."}
            if bench:
                measure = "catch/completion rate" if weighted_metric == "catch_rate" else "yards/carry" if prefix == "rush" else "yards/target" if prefix == "receive" else "yards/attempt"
                entry.update({**bench, "detail": entry["detail"] + f" {opponent} allows {bench['value']:.2f} {measure}; league {bench['league']:.2f}."})
                if bench["sample"] >= 20 and bench["games"] >= 3 and bench["teams"] >= 24:
                    weighted += share * bench["value"]
                    league_weighted += share * bench["league"]
                    covered += share
            matchups.append(entry)
        coverage = split["known"] / max(split["total"], 1)
        if coverage < 0.8:
            risks.append(f"{facet_labels[facet]} covers {coverage:.0%} of this player's opportunities.")
        # This is descriptive evidence, not a new multiplier applied on top of
        # an existing matchup-adjusted projection. Count/TD props do not borrow
        # yardage efficiency as an independent volume/scoring signal.
        if market in ("Passing Yards", "Rushing Yards", "Receiving Yards", "Receptions", "Passing Completions") and covered >= 0.8 and coverage >= 0.8 and split["known"] >= 20 and league_weighted > 0:
            ratio = weighted / league_weighted
            signs.append(direction * (ratio - 1))
            usage.append(f"{facet_labels[facet]} weighted to this player's observed mix: opponent allowance {ratio:.2f}× league ({covered:.0%} of the classified mix has sufficient defensive samples).")
    line_case = "A current line and price are needed to evaluate a bet."
    if direction and line is not None and projection is not None:
        if market == "Anytime TD":
            probability = num(row.get("Model Probability"))
            line_case = f"Anytime TD probability: {probability:.1%}." if probability is not None else "Anytime TD requires a scoring event."
        else:
            line_case = f"Projection {projection:.1f} vs saved line {line:.1f} ({projection - line:+.1f}); model pick {pick}."
            if market in ("Passing Yards", "Rushing Yards", "Receiving Yards") and workload and workload > 0:
                line_case += f" The line equals {line / workload:.2f} yards per projected {workload_label[:-1] if workload_label != 'carries' else 'carry'}."
    if market == "Anytime TD" or "longest" in market.lower():
        risks.append("High event dependence: one touchdown or longest play decides the market.")
    availability = num(row.get("_play_probability"))
    if availability is not None and availability < .995:
        risks.append(f"Player availability is {availability:.0%}; workload projections assume the player is active.")
    role_confidence = num(row.get("Role Confidence"))
    if role_confidence is not None and role_confidence < 65:
        risks.append("Current role/workload is uncertain.")
    if broad and broad["games"] < 3:
        risks.append("Defensive ranking is based on fewer than 3 games.")
    if context.get("unavailable"):
        verdict = "limited"
    elif not direction or line is None or not pick or pick in ("Projection only", "Enter both odds", "Enter odds"):
        verdict = "unpriced"
    elif not signs or count < 3:
        verdict = "limited"
    else:
        positive, negative = any(s >= .05 for s in signs), any(s <= -.05 for s in signs)
        verdict = "mixed" if positive and negative else "supports" if positive else "opposes" if negative else "neutral"
    headline = {"supports": "Observed matchup supports the model's direction.", "mixed": "The matchup has evidence on both sides.", "opposes": "Observed matchup runs against the model's direction.", "neutral": "Observed matchup is close to league average.", "limited": "The matchup case has limited verified evidence.", "unpriced": "Matchup preview; a priced play is not available."}[verdict]
    summary = headline + (f" {opponent} allows {broad['value']:.1f} {unit} to {position} (#{broad['rank']} of {broad['teams']}; 1 = fewest allowed)." if broad else "")
    return {"version": VERSION, "season": context.get("season"), "throughWeek": context.get("throughWeek"),
            "observedAt": context.get("observedAt", ""), "player": player, "team": team, "opponent": opponent, "market": market,
            "verdict": verdict, "coverage": "partial" if missing else "available", "summary": summary,
            "lineCase": line_case, "usage": usage, "gameContext": game_notes, "matchups": matchups, "risks": list(dict.fromkeys(risks)),
            "missing": list(dict.fromkeys(missing)),
            "method": "Current-season observations before this game week. Rank 1 means fewest allowed; the pool size is shown. Allowance rankings are descriptive, not adjusted for opponent strength. Classified shares exclude unknown charting; coverage is shown. PPR points use nflverse's published scoring. Estimated routes are model estimates. Matchup verdicts review the model direction and are not win probabilities or a second projection adjustment.",
            "sources": [{"label": "nflverse player statistics", "url": STATS_SOURCE}, {"label": "nflverse play-by-play", "url": PBP_SOURCE},
                        {"label": "Coverage/route field definitions", "url": PART_SOURCE}, {"label": "FTN charting field definitions", "url": FTN_SOURCE}]}


def attach_rows(builder: Any, rows: list[dict], season: int, week: int) -> list[dict]:
    if not rows:
        return rows
    try:
        context = load_context(builder, season, week)
    except Exception:
        context = unavailable_context(season, week)
    for row in rows:
        try:
            report = analyse(row, context)
            report["decision"] = decision_identity(row)
            encoded = json.dumps(report, separators=(",", ":"), allow_nan=False)
        except Exception:
            # A bad report for one prop cannot stop publication of that prop
            # or any other row. Do not fabricate a case against the line.
            try:
                report = {
                    "version": VERSION, "season": int(season), "throughWeek": max(0, int(week) - 1),
                    "player": text(row.get("Player")), "team": text(row.get("Team")),
                    "opponent": text(row.get("Opponent")), "market": text(row.get("Market")),
                    "verdict": "limited", "coverage": "partial",
                    "summary": "Matchup research was unavailable for this saved prop.",
                    "missing": [UNAVAILABLE], "decision": decision_identity(row),
                }
                encoded = json.dumps(report, separators=(",", ":"), allow_nan=False)
            except Exception:
                # Do not serialize an unbound report on a malformed core row.
                row.update(dict.fromkeys(STORAGE_COLUMNS, ""))
                continue
        row.update({"Matchup Research": encoded, "Matchup Research Version": VERSION,
                    "Matchup Summary": report["summary"], "Matchup Verdict": report["verdict"]})
    return rows
