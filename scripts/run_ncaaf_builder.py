#!/usr/bin/env python3
"""Run today's unsaved NCAAF games with ScoresAndOdds or fallback Covers lines.

From 7–9 AM Eastern, save an ungraded preview; normal saves retain their
existing 9 AM start. Default: read-only plan. --evaluate computes without saving. --commit explicitly
enables atomic saves, and additionally requires NCAAF_AUTO_BUILDER_ENABLED=1.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import resource
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from shared.ncaaf_auto_builder import (
    ASSUMED_ODDS, AUTO_TAB, Database, ET, eligible_markets, match_schedule,
    pair_key, protected_matchup, save_once, automatic_clock_revision, timestamp,
)
from shared.ncaaf_schedule_clock import candidate, fetch_scoreboard
from shared.ncaaf_fixture_weather import fixture_forecast
from shared.cfb_postseason_history import (
    current_history, prepare_history, season_type, use_history,
)
from shared.ncaaf_new_fixture import resolve_builder_schedule
from shared.college_market_lines import fetch_covers_markets, missing_schedule_games


from shared import game_recovery as recovery


def emit(event, **details):
    recovery.capture("NCAAF", event, details)
    print(json.dumps({"event": event, **details}, default=str), flush=True)


def prepare_builder(db):
    # Scheduled jobs may synchronously prepare required assets. The admin keeps
    # its normal asynchronous behavior because it is a different process.
    os.environ["EZPZ_CFB_ALLOW_BLOCKING_OPEN_DATA"] = "1"
    import streamlit
    for name in list(logging.Logger.manager.loggerDict):
        if name.startswith("streamlit"):
            logging.getLogger(name).setLevel(logging.ERROR)
    from shared.storage import set_storage_sport
    set_storage_sport("CFB")
    from builders.cfb_production import load_production_builder
    builder = load_production_builder()
    builder.st.session_state["selected_sport"] = "CFB"
    # Covers normally persists its history during evaluation. Buffer those rows
    # until the explicit atomic save, including during --evaluate trials.
    from builders import cfb_covers
    cfb_covers._flush_history = lambda *_args, **_kwargs: None
    return builder


def ratings_for_week(builder, season, week, db, commit):
    import pandas as pd
    history = current_history(season)
    existing = pd.DataFrame() if history else builder._get_cached_ratings(season, week)
    deadline = time.monotonic() + 600
    while True:
        ratings = builder._ensure_automatic_ratings(season, week)
        if ratings is not None and not ratings.empty:
            break
        warning = str(builder.st.session_state.get("cfb_auto_ratings_warning", ""))
        if warning.startswith("Verified CFB ratings rebuild failed:") or time.monotonic() >= deadline:
            raise RuntimeError(f"Complete model data is not ready: {warning}")
        emit("waiting_for_model_data", season=season, week=week, detail=warning)
        time.sleep(5)
    # All gates above are the production admin's gates. A newly built, verified
    # weekly snapshot is persisted once, rather than rebuilt for each matchup.
    saved_verified = not existing.empty and "Source" in existing and existing["Source"].astype(str).str.contains("full-input-verified", regex=False).all()
    if commit and not history and not saved_verified:
        all_ratings = builder._sheet(builder.RATINGS_TAB, builder.RATING_COLUMNS)
        if not all_ratings.empty:
            keep = ~((all_ratings["Season"].astype(str) == str(season)) &
                     (all_ratings["Projection Week"].astype(str) == str(week)))
            all_ratings = all_ratings.loc[keep]
        combined = pd.concat([all_ratings, ratings], ignore_index=True)
        with db.writes():
            builder._write(builder.RATINGS_TAB, combined, builder.RATING_COLUMNS)
    return ratings


def compute(builder, schedule, market, ratings):
    import pandas as pd
    from builders import cfb_covers
    for kind in ("starters", "injuries"):
        cfb_covers._pending(builder, kind).clear()
    game = dict(schedule)
    game.update({"Game Date": market.date, "Game Time": market.kickoff.isoformat(),
                 "Home Spread": market.home_spread, "Total": market.total,
                 "Opening Home Spread": market.opening_home_spread,
                 "Opening Total": market.opening_total, "Away ML": 0, "Home ML": 0,
                 "Line Provider": f"{market.source}; assumed -110 prices"})
    for column in ("Home Spread Odds", "Away Spread Odds", "Total Over Odds", "Total Under Odds"):
        game[column] = ASSUMED_ODDS
    game = pd.Series(game, dtype=object)
    season, week = int(float(game["Season"])), int(float(game["Week"]))
    recovered = schedule.get("New Verified Fixture") is True
    personnel = {}
    for side in ("away", "home"):
        team = game[f"{side.title()} Team"]
        if recovered and sum(ratings["Team"].map(builder._canonical_team_name) == builder._canonical_team_name(team)) != 1:
            raise ValueError(f"New fixture requires a unique weekly rating for {team}")
        rating = builder._rating_row_for_game(ratings, team, game.get(f"{side.title()} Classification"))
        personnel[side] = builder.default_personnel(team, rating, season, week, str(game["Game ID"]), live_candidate=True)
        if recovered and getattr(personnel[side], "_covers_personnel_ready", False) is not True:
            raise ValueError(f"New fixture requires verified starters/injuries for {team}")
    if recovered and schedule.get("Roof") != "Indoor/Dome":
        forecast = fixture_forecast(schedule)
        environment = builder.build_fixture_environment(game, season, forecast)
        emit("new_fixture_weather", **forecast)
    else:
        environment = builder.build_environment(game, season)
    result = builder.evaluate_game(
        game, ratings, personnel["away"], personnel["home"], environment,
        market.home_spread, market.total, 0, 0,
        {"spread": True, "total": True, "moneyline": False},
        home_spread_odds=ASSUMED_ODDS, away_spread_odds=ASSUMED_ODDS,
        total_over_odds=ASSUMED_ODDS, total_under_odds=ASSUMED_ODDS,
    )
    if recovered and result["projection"].get("matchup_projection_applied") is not True:
        raise ValueError("New fixture requires the current native matchup projection")
    return result


def run(args):
    now = datetime.now(timezone.utc)
    local = now.astimezone(ET)
    # NCAAM has no time gate. NCAAF deliberately starts at 7 AM Eastern
    # on the existing :07/:37 cadence, avoiding overnight model preparation.
    if local.hour < 7:
        emit("outside_build_window", local_time=local.isoformat(), start_hour_et=7)
        return 0
    preview = local.hour < 9
    if args.commit and os.getenv("NCAAF_AUTO_BUILDER_ENABLED", "").lower() not in {"1", "true", "yes"}:
        raise RuntimeError("Set NCAAF_AUTO_BUILDER_ENABLED=1 to enable scheduled saves.")
    from shared import turso_storage as turso
    if not turso.is_turso_ready():
        raise RuntimeError("Configure the existing Turso URL and auth token before running the builder.")
    db = Database(turso)
    started = time.monotonic()
    try:
        day = local.date().isoformat()
        markets, skipped = eligible_markets(db.rows("weekly_market_trends", day, compact=True), now)
        for item in skipped:
            emit("skipped", **item)
        stored = db.rows("schedule")
        try:
            official = fetch_scoreboard(day)
        except (OSError, ValueError, KeyError) as exc:
            emit("schedule_unavailable", category="official_date_unavailable", date=day, error=type(exc).__name__)
            return 1
        schedule, issues = resolve_builder_schedule(stored, official, day, now)
        schedule = [g for g in schedule if recovery.selected(args, g["Game ID"])]
        if getattr(args, "game_id", None):
            targets = {(pair_key(g), datetime.fromisoformat(g["Game Time"])) for g in schedule}
            markets = [m for m in markets if (m.pair, m.kickoff) in targets]
        posted_ids = {str(event.get("id", "")) for event in official if isinstance(event, dict)}
        for row in stored:
            if str(row.get("Game Date", "")) == day and str(row.get("Game ID", "")) not in posted_ids:
                emit("schedule_resolution", category="not_on_official_date", **candidate(row))
        for issue in issues:
            if issue["category"] != "not_scheduled_pregame":
                emit("schedule_resolution", date=day, **issue)
        protected = [row for tab in (AUTO_TAB, "builder_completed", "bet_tracker") for row in db.rows(tab, day)]
        baseline_rows=db.rows("daily_slate",day)
        adjacent_baselines=[row for delta in (-1,1) for row in db.rows("daily_slate",(local.date()+timedelta(days=delta)).isoformat())] if schedule else []
        adjacent_ids={str(r["Game ID"]) for r in adjacent_baselines if r.get("Game ID")}
        baseline_rows+=adjacent_baselines
        revisions={str(g["Game ID"]):prior for g in schedule if (prior:=automatic_clock_revision(g,baseline_rows,now)) is not None}
        missing = missing_schedule_games(markets, schedule, protected, now)
        for g in schedule:
            if str(g["Game ID"]) in revisions and g not in missing and not any(m.pair==pair_key(g) and m.kickoff==timestamp(g["Game Time"]) for m in markets):
                missing.append(g)
        # Legacy manual saves may have only personnel snapshots. Avoid fetching
        # fallback lines for those protected matchups on every half-hour tick.
        missing_unbuilt = []
        q = turso._sql_text
        for game in missing:
            existing = db.query("SELECT row_index FROM dataset_rows WHERE sport='NCAAF' "
                                f"AND dataset='personnel_snapshots' AND game_key={q(str(game['Game ID']))} LIMIT 1")
            if not existing or str(game["Game ID"]) in revisions:
                missing_unbuilt.append(game)
        if missing_unbuilt:
            try:
                fallback, rejected = fetch_covers_markets("NCAAF", now)
                wanted = {(pair_key(game), datetime.fromisoformat(game["Game Time"])) for game in missing_unbuilt}
                fallback = [market for market in fallback if (market.pair, market.kickoff) in wanted]
                markets.extend(fallback)
                emit("covers_fallback", requested=len(wanted), found=len(fallback),
                     games=[market.summary() for market in fallback], rejected=len(rejected),
                     unmatched_games=[f"{game['Away Team']} @ {game['Home Team']}"
                                      for game in missing_unbuilt
                                      if pair_key(game) not in {market.pair for market in fallback}])
            except Exception as exc:
                emit("covers_fallback_unavailable", error=f"{type(exc).__name__}: {exc}")
        for row in missing_unbuilt:
            if not any(m.pair == pair_key(row) and m.kickoff == datetime.fromisoformat(row["Game Time"]) for m in markets):
                emit("pending_market", category="missing_exact_pregame_market", **candidate(row))
        if not markets:
            emit("no_eligible_markets", date=day)
            return 0
        previews = db.rows("game_previews", day) if preview else []
        pending = []
        for market in markets:
            try:
                game = match_schedule(market, schedule)
                if any(str(game.get(f"{side} Classification", "")).strip().lower() != "fbs"
                       for side in ("Away", "Home")):
                    raise ValueError("requires explicit FBS-vs-FBS schedule classifications")
                revision=revisions.get(str(game["Game ID"]))
                if str(game["Game ID"]) in adjacent_ids and not revision:
                    emit("already_saved", game_id=str(game["Game ID"]), game=market.summary()["game"], reason="unresolved adjacent-date baseline identity")
                    continue
                if protected_matchup(market, game, protected + previews) and not revision:
                    emit("already_saved", game_id=str(game["Game ID"]), game=market.summary()["game"])
                    continue
                # Legacy manual saves may predate the completion marker. Match
                # personnel by indexed game ID even when its Date field is empty.
                q = turso._sql_text
                rows = db.query("SELECT row_index FROM dataset_rows WHERE sport='NCAAF' "
                                f"AND dataset='personnel_snapshots' AND game_key={q(str(game['Game ID']))} LIMIT 1")
                if rows and not revision:
                    emit("already_saved", game_id=str(game["Game ID"]), game=market.summary()["game"], reason="existing personnel snapshot")
                    continue
                pending.append((market, game, revision))
            except ValueError as exc:
                related = [row for row in schedule if pair_key(row) == market.pair]
                if not related:
                    related = [row for row in stored if pair_key(row) == market.pair and str(row.get("Season")) == str(local.year)]
                ids = {str(row.get("Game ID")) for row in related}
                category = ("ambiguous_event_ids" if len(ids) > 1 else "market_kickoff_conflict"
                            if any(row.get("Verified Schedule") for row in related) and "unique verified" in str(exc)
                            else "unverified_schedule_identity" if "unique verified" in str(exc) else "ineligible")
                emit("skipped", game=market.summary()["game"], category=category, date=day,
                     quote_utc=market.kickoff.astimezone(timezone.utc).isoformat(),
                     candidates=[candidate(row) for row in related], reason=str(exc))
        emit("plan", date=day, pending=len(pending), mode="commit" if args.commit else "evaluate" if args.evaluate else "plan",
             games=[{**market.summary(), "schedule":candidate(row)} for market, row, _revision in pending[:args.limit]])
        if not pending or not (args.evaluate or args.commit):
            return 0
        builder = prepare_builder(db)
        context = {}
        failures = 0
        for market, game, revision in pending[:args.limit]:
            try:
                season, week = int(float(game["Season"])), int(float(game["Week"]))
                history = None
                if season_type(game.get("Season Type")) == 3:
                    history = prepare_history(
                        builder._espn_games_payload(season), season=season,
                        cutoff=market.kickoff,
                        teams=(game["Away Team"], game["Home Team"]),
                        canonicalize=builder._canonical_team_name,
                    )
                    emit("postseason_rating_window", game_id=str(game["Game ID"]),
                         fixture_week=week, model_week=history.model_week,
                         completed_regular_games=len(history.game_ids), cutoff=history.cutoff.isoformat())
                model_week = history.model_week if history else week
                key = (season, model_week, history)
                with use_history(history):
                    if key not in context:
                        try:
                            context[key] = ratings_for_week(builder, season, model_week, db, args.commit)
                        except Exception as exc:
                            # A terminal failure cannot resolve by polling the
                            # same completed worker for each game in the batch.
                            context[key] = exc
                    if isinstance(context[key], Exception):
                        raise context[key]
                    if market.kickoff <= datetime.now(timezone.utc):
                        emit("skipped", game=market.summary()["game"], reason="game started while preparing model inputs")
                        continue
                    result = compute(builder, game, market, context[key])
                if revision:
                    # A cold build may take minutes; independently recheck the
                    # exact current kickoff before a revised baseline save.
                    fresh, _ = resolve_builder_schedule(stored,fetch_scoreboard(day),day,datetime.now(timezone.utc))
                    checked=[g for g in fresh if str(g["Game ID"])==str(game["Game ID"]) and pair_key(g)==pair_key(game)
                             and timestamp(g["Game Time"])==market.kickoff]
                    if len(checked)!=1 or not automatic_clock_revision(checked[0],[revision],datetime.now(timezone.utc)):
                        raise ValueError("Revised kickoff changed or elapsed during build")
                    from shared.cfb_auto_persistence import save_revised_baseline
                    saved=save_revised_baseline(db,builder,result,checked[0],market,revision) if args.commit else False
                else:
                    saved = save_once(db, builder, result, market, preview=preview) if args.commit else False
                slate = builder.slate_row(result).iloc[0]
                emit("built", phase="preview" if preview else "pregame", game=market.summary()["game"], game_id=str(game["Game ID"]), saved=saved,
                     spread=slate["Spread Pick"], spread_grade="Ungraded preview" if preview else slate["Spread Grade"],
                     total=slate["Total Pick"], total_grade="Ungraded preview" if preview else slate["Total Grade"],
                     projected_away=slate["Projected Away"], projected_home=slate["Projected Home"],
                     model_version=slate.get("Model Version") or builder.MODEL_VERSION, assumed_odds=ASSUMED_ODDS,
                     line_source=market.source)
            except Exception as exc:
                failures += 1
                emit("game_failed", game_id=str(game["Game ID"]), kickoff=game["Game Time"], game=market.summary()["game"], error=f"{type(exc).__name__}: {exc}")
        return 1 if failures else 0
    finally:
        emit("usage", **db.usage(), elapsed_seconds=round(time.monotonic() - started, 2),
             peak_memory_mb=round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--evaluate", action="store_true")
    mode.add_argument("--commit", action="store_true")
    parser.add_argument("--ignore-window", action="store_true", help="Legacy compatibility flag; early runs now produce previews automatically.")
    parser.add_argument("--limit", type=int, default=8)
    recovery.add_argument(parser)
    args = parser.parse_args()
    if not 1 <= args.limit <= 100:
        parser.error("--limit must be between 1 and 100")
    try:
        return run(args)
    except Exception as exc:
        emit("failed", error=f"{type(exc).__name__}: {exc}")
        return 1


if __name__ == "__main__":
    # Compatibility entry point for the already deployed Render cron command.
    # The explicit NBA enable flag opts that service into the shared dispatcher;
    # supervised plan/evaluate invocations and child runs retain their behavior.
    if (sys.argv[1:] == ["--commit"] and not os.getenv("EZPZ_SCHEDULED_BUILDER_CHILD") and
            (os.getenv("NBA_AUTO_BUILDER_ENABLED", "").lower() in {"1", "true", "yes"}
             or os.getenv("NFL_AUTO_BUILDER_ENABLED", "").lower() in {"1", "true", "yes"}
             or os.getenv("NFL_AUTO_DIAGNOSTIC_UNTIL", "").strip())):
        from scripts.run_scheduled_builders import main as scheduled_main
        raise SystemExit(scheduled_main())
    raise SystemExit(main())

