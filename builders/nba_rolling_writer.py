"""Persist new NBA projections from the existing scheduled builder."""
from datetime import timedelta
import json
from pathlib import Path

from builders.nba_live import ET, digest
from builders.nba_model import timestamp
from builders.nba_rolling import RollingRatings, VERSION, team_id
from builders.nba_rolling_availability import as_of_rotation_inputs, game_adjustment, game_report, month_impacts, official_report
from builders.nba_rolling_inputs import historical_inputs
from shared import nba_tracking_storage as store


def game_identity(g):
    return {"gameId":g["game_id"],"tipoff":g["tipoff"],"away":g["away"]["name"],"home":g["home"]["name"],
            "awayId":g["away"]["espn_team_id"],"homeId":g["home"]["espn_team_id"]}


def update_rolling(games, now, clock, persist, emit):
    day = now.astimezone(ET).date()
    date = day.isoformat()
    upcoming = [g for g in games if g["status"]=="STATUS_SCHEDULED" and g["state"]=="pre" and g["time_valid"]
                and not g["completed"] and timestamp(g["tipoff"],"tipoff").astimezone(ET).date() == day
                and timestamp(g["tipoff"],"tipoff") > now+timedelta(minutes=3)]
    if not upcoming:
        return
    season = upcoming[0]["season_year"]
    if season != day.year + (day.month >= 7) or any(g["season_year"] != season for g in upcoming):
        raise ValueError("NBA slate date and season disagree.")
    saved = store.read_rolling(date)
    games_by_id = {g["game_id"]:g for g in upcoming}
    latest = {}
    for row in saved:
        g = games_by_id.get(row["gameId"])
        if g and all(row.get(k)==v for k,v in game_identity(g).items()):
            latest[row["gameId"]] = row
    history = None
    daily = None
    quarantine = None
    # Retry the full history while any upcoming game's saved baseline was
    # quarantined, so a real source correction replaces it before the lock.
    if len(latest) < len(upcoming) or any(
        row["baseline"].get("quarantinedGame") for row in latest.values()
    ):
        history, opener = historical_inputs(season,date,allow_isolated_invalid_box=True)
        quarantine = history.attrs.get("quarantinedGame")
        daily = RollingRatings(history,date,season,opener)
        if quarantine:
            emit("rolling_nba_history_quarantined", **quarantine)

    report = impact = rotations = None
    listed_games = {}
    near = [g for g in upcoming if timestamp(g["tipoff"],"tipoff")-now <= timedelta(minutes=110)]
    if near:
        try:
            report = official_report(clock(), games)
            listed_games = {g["game_id"]: game_report(g, report) for g in upcoming}
            emit("rolling_nba_report_verified", report_at=report["at"].isoformat(), url=report["url"],
                 sha256=report["sha256"], matching_games=[game_id for game_id, teams in listed_games.items() if teams])
            if any(listed_games[g["game_id"]] for g in near):
                month = date[:7]+"-01"
                impact = store.read_rolling_impact(month)
                if impact is None:
                    if month == "2026-12-01":
                        impact = json.loads(Path(__file__).with_name("nba_rolling_impact_2026_12.json").read_text())
                    else:
                        if history is None:
                            history,_ = historical_inputs(season,date)
                        impact = month_impacts(history,season,month)
                    if persist:
                        store.save_rolling_impact(impact)
                rotations = as_of_rotation_inputs(season,date)
        except Exception as exc:
            emit("rolling_nba_report_unavailable", error=f"{type(exc).__name__}: {exc}")
    saved_count = 0
    for game in upcoming:
        old = latest.get(game["game_id"])
        if quarantine and {team_id(game["home"]["name"]), team_id(game["away"]["name"])} & {
            quarantine["homeTeamId"], quarantine["awayTeamId"]
        }:
            emit("rolling_nba_game_blocked_history", game_id=game["game_id"], source_game_id=quarantine["gameId"])
            continue
        # A recovered complete history replaces only quarantined baselines.
        # Preserve all normal previously stored forecasts and issued grades.
        rebuild = not old or (old["baseline"].get("quarantinedGame") is not None
                              and old["baseline"].get("quarantinedGame") != quarantine)
        baseline = daily.project(game) if rebuild else old["baseline"]
        if rebuild and quarantine:
            baseline["quarantinedGame"] = quarantine
        injury = old.get("injury") if old and not rebuild else None
        if rotations is not None and (listed := listed_games.get(game["game_id"])):
            fresh = game_adjustment(game,baseline,report,listed,impact,rotations)
            if fresh:
                old_at = timestamp(injury["reportAt"], "report") if injury else None
                fresh_at = timestamp(fresh["reportAt"], "report")
                if old_at is None or fresh_at > old_at:
                    injury = fresh
                elif fresh_at == old_at and fresh["sha256"] != injury["sha256"]:
                    emit("rolling_nba_report_conflict", game_id=game["game_id"], report_at=fresh["reportAt"])
        model = {**game_identity(game),"version":VERSION,"date":date,"baseline":baseline,"injury":injury}
        id = digest(model)
        if old and id == old["recordId"]:
            continue
        now_at_save = clock()
        if (now_at_save >= timestamp(game["tipoff"],"tipoff")-timedelta(minutes=3)
            or (injury and timestamp(injury["reportAt"], "report") > now_at_save)):
            continue
        record = {**model,"recordId":id,"lockedAt":now_at_save.isoformat(timespec="milliseconds")}
        inserted = store.save_rolling(record) if persist else False
        saved_count += int(inserted)
        emit("rolling_nba_forecast", game_id=game["game_id"], saved=inserted, record_id=id,
             baseline=baseline, injury_adjusted=injury is not None)
    emit("rolling_nba_complete", games=len(upcoming), saved=saved_count)
