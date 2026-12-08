"""NBA schedule, box scores, and play-by-play inputs for the rolling model."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from io import BytesIO

import numpy as np
import pandas as pd
import requests

from builders.nba_model import InputError

ARCHIVE = "https://basketball-data.billmill.org/nba/stats"
LINEUPS = "https://github.com/ramirobentes/nba_data/releases/download/lineup_stats"
SCHEDULE = ["season", "game_id", "game_date", "start_time", "game_type", "status", "home_team_id", "away_team_id", "neutral_site"]
BOX = ["game_id", "team_id", "pts", "min", "poss", "fg3a", "fg3m", "fgm", "fga", "fta", "oreb", "dreb", "tov"]
EVENTS = ["game_id", "team_id", "is_field_goal", "shot_value", "shot_distance", "x", "y", "pts"]


def read_bytes(url, max_size):
    for attempt in range(2):
        try:
            with requests.get(url, timeout=(10, 20), stream=True) as response:
                response.raise_for_status()
                buffer = BytesIO()
                for chunk in response.iter_content(131072):
                    buffer.write(chunk)
                    if buffer.tell() > max_size:
                        raise InputError("NBA source exceeded the expected file size.")
                return buffer.getvalue()
        except (requests.Timeout, requests.ConnectionError):
            if attempt == 1:
                raise


def archive(name, season, columns):
    url = f"{ARCHIVE}/{name}/season={season}/data.parquet"
    return pd.read_parquet(BytesIO(read_bytes(url, 22_000_000)), columns=columns)


def shot_locations(events):
    shots = events[events.is_field_goal.fillna(False) & events.team_id.notna()].copy()
    rim = shots.shot_value.eq(2) & shots.shot_distance.le(4)
    corner = shots.shot_value.eq(3) & shots.x.abs().ge(220) & shots.y.le(90)
    above = shots.shot_value.eq(3) & (shots.x.abs().lt(220) | shots.y.gt(90))
    rates = shots.assign(shot_attempts=1, rim_a=rim, rim_m=rim & shots.pts.eq(2), corner_a=corner,
                         above_a=above, above_m=above & shots.pts.eq(3))
    return rates.groupby(["game_id", "team_id"])[["shot_attempts", "rim_a", "rim_m", "corner_a", "above_a", "above_m"]].sum().reset_index()


def merge_games(schedule, boxes, shots):
    played = schedule[schedule.game_type.eq("regular_season") & schedule.status.eq("final")].rename(
        columns={"game_date":"date", "start_time":"tip", "home_team_id":"home", "away_team_id":"away", "neutral_site":"neutral"})
    joined = boxes.merge(shots, on=["game_id", "team_id"], how="left", validate="1:1")
    games = played.copy()
    for side, short in [("home","h"),("away","a")]:
        team = joined.rename(columns={"team_id":side}).rename(columns={c:f"{short}_{c}" for c in joined if c not in ("game_id", "team_id")})
        games = games.merge(team,on=["game_id",side],validate="1:1")
    games = games[games.h_poss.ge(50) & games.a_poss.ge(50) & games.h_min.ge(47.9) & games.a_min.ge(47.9)].copy()
    games["length"] = 48+5*((games.h_min+games.a_min)/2-48).div(5).round()
    games["poss"] = (games.h_poss+games.a_poss)/2
    games["pace"] = 48 * games.poss/games.length
    for s, other in [("h", "a"), ("a", "h")]:
        def x(key): return games[f"{s}_{key}"]
        games[f"{s}_eff"] = x("pts") * 100/games.poss
        for key, value in {
            "3rate": x("fg3a")/x("fga"), "3pct":x("fg3m")/x("fg3a").clip(lower=1),
            "2pct":(x("fgm")-x("fg3m"))/(x("fga")-x("fg3a")).clip(lower=1),
            "ftr":x("fta")/x("fga"), "orb":x("oreb")/(x("oreb")+games[f"{other}_dreb"]), "tov":x("tov")/x("poss"),
            "rim":x("rim_a")/x("shot_attempts").replace(0,np.nan), "corner":x("corner_a")/x("shot_attempts").replace(0,np.nan),
            "rim_pct":x("rim_m")/x("rim_a").replace(0,np.nan), "above_pct":x("above_m")/x("above_a").replace(0,np.nan),
        }.items():
            games[f"{s}_{key}"] = value
    games["date"] = pd.to_datetime(games.date)
    games = games.sort_values(["date", "tip", "game_id"])
    if not games.game_id.is_unique or games.neutral.isna().any():
        raise InputError("NBA archive contains ambiguous team games.")
    return games


def historical_inputs(season, day, reader=archive):
    with ThreadPoolExecutor(max_workers=4) as pool:
        keys = [(label,sy,cols) for sy in range(season-2,season+1) for label,cols in
                [("schedule",SCHEDULE),("team_game_logs",BOX),("game_events",EVENTS)]]
        reads = dict(zip(((n,s) for n,s,_ in keys),pool.map(lambda args:reader(*args),keys)))
    games = []
    for sy in range(season-2,season+1):
        schedule = reads["schedule",sy]
        earlier = schedule[schedule.game_date.lt(date.fromisoformat(day))]
        ids = set(earlier.game_id)
        event_rows = reads["game_events",sy]
        games.append(merge_games(earlier,reads["team_game_logs",sy],shot_locations(event_rows[event_rows.game_id.isin(ids)])))
    regular = reads["schedule",season]
    regular = regular[regular.game_type.eq("regular_season")]
    if regular.empty:
        raise InputError("NBA regular-season calendar is missing.")
    today = date.fromisoformat(day)
    found = pd.concat(games,ignore_index=True)
    expected = regular[regular.game_date.lt(today) & regular.status.eq("final")].game_id
    if expected.empty or not set(expected.iloc[-100:]).issubset(set(found.game_id)):
        raise InputError("NBA box scores for the recent schedule are incomplete.")
    return found, regular.game_date.min()


def lineups(season):
    path = f"{LINEUPS}/lineup_stats_regular_{season}.parquet"
    columns = ["game_id", "location_team", "period", "stint", "lineup_team", "lineup_opp", "secs_game_start", "secs_played",
               "poss_team", "pts_team", "poss_opp", "pts_opp"]
    return pd.read_parquet(BytesIO(read_bytes(path, 8_000_000)), columns=columns)
