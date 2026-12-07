"""Read-only sources for pregame FBS drive projections."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import lru_cache
from io import BytesIO
import json
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import pandas as pd

from builders.cfb_standalone_features import make_side_rows, rate_features

SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/football/college-football/scoreboard"
RELEASE = "https://github.com/sportsdataverse/sportsdataverse-data/releases/download"
ASSETS = {"drives": "espn_cfb_drives", "team_box": "espn_cfb_team_box",
          "adv_team": "espn_cfb_adv_team", "cfb_ratings_weekly": "cfb_ratings_weekly"}
FBS_CONFERENCES = {"1", "4", "5", "8", "9", "12", "15", "17", "18", "37", "151"}
EASTERN = ZoneInfo("America/New_York")


def clock(value):
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.utcoffset() is None:
        raise ValueError("NCAAF fixture clocks require a timezone")
    return parsed.astimezone(timezone.utc)


def download(url):
    # The ESPN and SportsDataverse requests are public and contain no game picks.
    request = Request(url, headers={"User-Agent": "Mozilla/5.0 EZPZPicks"})
    with urlopen(request, timeout=18) as response:
        return response.read()


def scoreboard(**params):
    params = {"groups": 80, "limit": 300, **params}
    body = json.loads(download(f"{SCOREBOARD}?{urlencode(params)}"))
    events = body.get("events")
    if not isinstance(events, list) or len(events) >= params["limit"]:
        raise ValueError("Incomplete official NCAAF schedule response")
    return events


@lru_cache(maxsize=8)
def day_events(day):
    return scoreboard(dates=day.replace("-", ""))


def parse_event(event):
    comps = event.get("competitions", [])
    if len(comps) != 1:
        return None
    comp = comps[0]
    teams = {item["homeAway"]: item for item in comp["competitors"]}
    status = comp.get("status", {}).get("type", {})
    complete = status.get("completed") is True and status.get("name", "").startswith("STATUS_FINAL")
    scheduled = status.get("name") == "STATUS_SCHEDULED"
    if (not (complete or scheduled) or set(teams) != {"home", "away"}
        or comp.get("timeValid") is False or comp.get("dateValid") is False
        or str(comp.get("id")) != str(event.get("id"))):
        return None
    neutral = comp.get("neutralSite")
    if type(neutral) is not bool:
        return None
    start = clock(comp.get("startDate") or comp["date"])
    kind = event["season"]["type"]
    row = {"gid": str(event["id"]), "season": int(event["season"]["year"]), "season_type": kind,
           "week": int(event["week"]["number"]), "tip": start.timestamp(),
           "day": start.astimezone(EASTERN).date().isoformat(), "neutral": neutral,
           "home_advantage": 0.0 if neutral else 1.0, "completed": complete}
    for side, club in teams.items():
        team = club["team"]
        row[f"{side}_id"] = str(team["id"])
        row[f"{side}_conf"] = str(team.get("conferenceId", ""))
        row[f"{side}_aliases"] = {team.get(key, "") for key in ("location", "shortDisplayName", "displayName", "abbreviation")}
        score = float(club["score"]) if complete else float("nan")
        linescores = club.get("linescores") or []
        period_points = [float(period["value"]) for period in linescores]
        regulation = (sum(points for i, (period, points) in enumerate(zip(linescores, period_points), 1)
                          if period.get("period", i) <= 4)
                      if len(linescores) >= 4 and sum(period_points) == score else float("nan"))
        row[f"{side}_score"] = score
        row[f"{side}_reg"] = regulation
    row["fbs"] = all(row[f"{side}_conf"] in FBS_CONFERENCES for side in teams)
    return row


def verify_fixture(game):
    from shared.ncaaf_auto_builder import team_key

    kickoff = clock(game["Game Time"])
    day = kickoff.astimezone(EASTERN).date().isoformat()
    events = [event for event in day_events(day) if str(event["id"]) == str(game["Game ID"])]
    fixture = parse_event(events[0]) if len(events) == 1 else None
    if (not fixture or fixture["completed"] or not fixture["fbs"]
        or fixture["tip"] != kickoff.timestamp() or fixture["season"] != int(float(game["Season"]))
        or fixture["season_type"] not in (2, 3)):
        raise ValueError("A verified upcoming FBS fixture is required")
    for side in ("away", "home"):
        aliases = {team_key(name) for name in fixture[f"{side}_aliases"] if name}
        if team_key(game[f"{side.title()} Team"]) not in aliases:
            raise ValueError("Standalone projection team identity differs from the verified schedule")
    return fixture


@lru_cache(maxsize=8)
def source_tables(season, day, week_limit):
    # The day refreshes published data in the long-running interactive builder.
    weeks = [(year, week) for year in (season - 1, season)
             for week in range(1, (16 if year < season else week_limit) + 1)]
    files = [(year, name, tag) for year in (season - 1, season) for name, tag in ASSETS.items()]

    def season_week(item):
        year, week = item
        return [row for event in scoreboard(dates=year, week=week, seasontype=2)
                if (row := parse_event(event)) and row["fbs"] and row["season"] == year and row["season_type"] == 2]

    def asset(item):
        from urllib.error import HTTPError
        year, name, tag = item
        try:
            payload = download(f"{RELEASE}/{tag}/{name}_{year}.parquet")
        except HTTPError as exc:
            if year == season and week_limit <= 1 and exc.code == 404:
                # Preseason forecasts can be supported by the previous season.
                return year, name, None
            raise
        return year, name, pd.read_parquet(BytesIO(payload))

    with ThreadPoolExecutor(max_workers=8) as pool:
        schedule = [pool.submit(season_week, item) for item in weeks]
        assets = [pool.submit(asset, item) for item in files]
        rows = [row for future in schedule for row in future.result()]
        tables = {}
        for future in assets:
            year, name, frame = future.result()
            if frame is not None:
                tables.setdefault(name, []).append(frame)
    by_id = {}
    for row in rows:
        previous = by_id.get(row["gid"])
        if previous is not None and any(previous[key] != row[key] for key in
           ("tip", "season", "week", "away_id", "home_id", "completed")):
            raise ValueError("Conflicting official game identities in the drive model history")
        by_id[row["gid"]] = row
    games = pd.DataFrame(by_id.values())
    if games.empty or not (games.season < season).any():
        raise ValueError("Previous-season FBS drive-model history is unavailable")
    tables = {name: pd.concat(frames, ignore_index=True) for name, frames in tables.items()}
    sides, field = make_side_rows(games[games.completed], tables)
    return games, sides, field, tables["cfb_ratings_weekly"]


def features_for_fixture(fixture, as_of):
    season, week = fixture["season"], fixture["week"]
    postseason = fixture["season_type"] == 3
    # ESPN resets the week counter for bowls. Bowl forecasts use the completed
    # regular season as their current-season history, with the same past-game rules.
    limit = 16 if postseason else week
    games, sides, field, weekly_ratings = source_tables(season, fixture["day"], limit)
    target = {**fixture, "week": limit + 1 if postseason else week}
    matching = games[games.gid.eq(fixture["gid"])]
    if not matching.empty:
        old = matching.iloc[0]
        if old.tip != fixture["tip"] or old.away_id != fixture["away_id"] or old.home_id != fixture["home_id"]:
            raise ValueError("Weekly and dated schedules disagree for this fixture")
        games = games[~games.gid.eq(fixture["gid"])]
    games = pd.concat([games, pd.DataFrame([target])], ignore_index=True)
    features = rate_features(games, sides, field, weekly_ratings,
                             targets={target["gid"]}, before=as_of.timestamp())
    if len(features) != 1:
        raise ValueError("A unique standalone forecast feature row is required")
    return features.iloc[0].to_dict()
