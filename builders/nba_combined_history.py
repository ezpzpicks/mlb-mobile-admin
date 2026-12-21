"""Prior-date NBA history for the combined spread policy. No totals or grading."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from hashlib import sha256
from io import BytesIO
import math
import re
import unicodedata

import numpy as np
import pyarrow.parquet as pq
from builders.nba_live import ET
from builders.nba_model import InputError, timestamp
from builders.nba_rolling import TEAMS, team_id
from builders.nba_rolling_inputs import ARCHIVE, read_bytes

COLUMNS = {
    "schedule": "season game_id game_date start_time game_type status home_team_id away_team_id neutral_site",
    "team_game_logs": "game_id team_id game_date pts",
    "player_game_logs": "game_id team_id game_date player_id min pie pts",
    "game_rotations": "game_id team_id player_id in_time out_time matches_box_score",
    "rosters_daily": "as_of_date team_id player_id",
    "player_seasons": "player_id name",
}

def name_key(name):
    return re.sub(r"[^a-z0-9]","",unicodedata.normalize("NFKD", str(name)).lower())

def load(season, reader=None):
    read = reader or (lambda name: read_bytes(f"{ARCHIVE}/{name}/season={season}/data.parquet",22_000_000))
    def one(name):
        data = read(name)
        return name,(pq.read_table(BytesIO(data),columns=COLUMNS[name].split()).to_pylist(),sha256(data).hexdigest())
    with ThreadPoolExecutor(max_workers=3) as pool:
        return dict(pool.map(one,COLUMNS))

def fit_rows(rows):
    teams = {team:i for i,team in enumerate(sorted(team_id(n) for n in TEAMS))}
    x = np.diag([8.]*31+[24.]*30)
    y = np.zeros(61)
    counts = defaultdict(int)
    def vector(home,away,neutral):
        if home == away or home not in teams or away not in teams or type(neutral) is not bool:
            raise InputError("Unverified NBA venue or team identity")
        a=np.zeros(61)
        h,v=teams[home],teams[away]
        a[h],a[v]=1.,-1.
        if not neutral: a[30]=a[31+h]=a[31+v]=1.
        return a
    for g, hp, ap in rows:
        h,a=g["home_team_id"],g["away_team_id"]
        features=vector(h,a,g["neutral_site"])
        x+=np.outer(features,features)
        y+=features*(hp-ap)
        counts[h]+=1
        counts[a]+=1
    beta=np.linalg.solve(x,y)
    def rating(h,a,neutral):
        return {"margin":float(vector(h,a,neutral)@beta),"homeGames":counts[h],"awayGames":counts[a]}
    return rating

def unique(rows, key):
    index={}
    for row in rows:
        k=key(row)
        if k in index: raise InputError("Conflicting NBA archive records")
        index[k]=row
    return index

def prepare(games, day, loaded, observed=None, prior_witness=None):
    iso=date.fromisoformat(day)
    season=iso.year+(iso.month>=7)
    schedules=loaded["schedule"][0]
    current=unique([g for g in schedules if g["game_date"]==iso and g["game_type"]=="regular_season"],
                   lambda g:(g["home_team_id"],g["away_team_id"],g["start_time"]))
    earlier=[g for g in schedules if g["game_date"]<iso and g["season"]==season and
             g["game_type"]=="regular_season" and g["status"]=="final"]
    if not earlier: raise InputError("No earlier NBA finals")
    ids=unique(earlier,lambda g:g["game_id"])
    pts=unique([b for b in loaded["team_game_logs"][0] if b["game_id"] in ids],lambda b:(b["game_id"],b["team_id"]))
    if len(pts)!=2*len(ids):
        raise InputError("Prior NBA league game boxes are incomplete")
    if prior_witness is not None:
        by_witness={(g["game_date"],g["home_team_id"],g["away_team_id"]) for g in earlier}
        for game in prior_witness:
            if not game["completed"]: continue
            key=(timestamp(game["tipoff"],"tipoff").astimezone(ET).date(),
                 team_id(game["home"]["name"]),team_id(game["away"]["name"]))
            if key not in by_witness: raise InputError("Latest prior-day NBA final is missing from the archive")
    verified = []
    for g in earlier:
        pair=[pts.get((g["game_id"],g[s+"_team_id"])) for s in ("home","away")]
        if any(not p or p["game_date"]!=g["game_date"] or type(p["pts"]) is not int or p["pts"]<=0 for p in pair) or pair[0]["pts"]==pair[1]["pts"]:
            raise InputError("Prior NBA final does not match its league box")
        verified.append((g,pair[0]["pts"],pair[1]["pts"]))
    rate=fit_rows(verified)
    box=defaultdict(list)
    for b in loaded["player_game_logs"][0]:
        if b["game_id"] in ids:
            box[b["game_id"],b["team_id"]].append(b)
    rotations=defaultdict(list)
    broken=set()
    for r in loaded["game_rotations"][0]:
        if r["game_id"] not in ids: continue
        if r["matches_box_score"] is not True:
            broken.add(r["game_id"])
        else:
            rotations[r["game_id"],r["team_id"]].append(r)
    names=unique(loaded["player_seasons"][0],lambda r:r["player_id"])
    earlier_rosters=[r for r in loaded["rosters_daily"][0] if r["as_of_date"]<iso]
    roster_day=max((r["as_of_date"] for r in earlier_rosters),default=None)
    by_team=defaultdict(set)
    for r in earlier_rosters:
        if r["as_of_date"]==roster_day: by_team[r["team_id"]].add(r["player_id"])
    through=max(g["game_date"] for g in earlier).isoformat()
    captured=(observed or datetime.now(timezone.utc)).isoformat(timespec="milliseconds").replace("+00:00","Z")
    for g in games:
        tip=timestamp(g["tipoff"],"tipoff")
        identity={s:team_id(g[s]["name"]) for s in ("home","away")}
        witness=current.get((identity["home"],identity["away"],tip))
        if not witness or not g["time_valid"] or g["neutral_site"]!=witness["neutral_site"] or g["season_year"]!=season:
            continue
        history,players,roster=[],{},{}
        good=True
        for side in ("away","home"):
            tm=identity[side]
            tid=g[side]["espn_team_id"]
            roster[tid]=sorted(by_team[tm])
            on_team=set(roster[tid])
            for old,hp,ap in verified:
                if tm not in (old["home_team_id"],old["away_team_id"]): continue
                key=(old["game_id"],tm); evidence=box[key]; when=old["game_date"]
                positive=[b for b in evidence if b["min"] is not None and b["min"]>0]
                expected=hp if tm==old["home_team_id"] else ap
                if (len(positive)<5 or len({b["player_id"] for b in positive})!=len(positive)
                        or any(b["game_date"]!=when or b["pie"] is None or not math.isfinite(b["pie"]) for b in positive)
                        or any(type(b["pts"]) is not int for b in positive) or sum(b["pts"] for b in positive)!=expected):
                    good=False;continue
                boxes=[{"playerId":b["player_id"],"minutes":b["min"],"pie":b["pie"]} for b in positive]
                on_team.update(b["player_id"] for b in positive)
                spins = None if old["game_id"] in broken or not rotations[key] else [
                    {"playerId":r["player_id"],"entered":r["in_time"],"exited":r["out_time"]} for r in rotations[key]]
                history.append({"gameId":old["game_id"],"teamId":tid,"season":season,"date":when.isoformat(),"box":boxes,"rotations":spins})
            players[tid]=[{"playerId":p,"nameKey":name_key(names[p]["name"])} for p in sorted(on_team) if p in names]
            if not roster[tid] or len(players[tid])!=len(on_team): good=False
        yield {"schema":"nba-combined-history-v1","season":season,"date":day,"gameId":g["game_id"],
               "tipoff":tip.isoformat(),"leagueGameId":witness["game_id"],
               "homeId":g["home"]["espn_team_id"],"awayId":g["away"]["espn_team_id"],
               "observedAt":captured,"through":through,"venue":"neutral" if g["neutral_site"] else "home",
               "rating":rate(identity["home"],identity["away"],g["neutral_site"]),
               "history":history if good else None,"players":players if good else None,
               "roster":{"date":roster_day.isoformat(),"teams":roster} if good else None,
               "archiveHashes":{n:digest for n,(_,digest) in loaded.items()}}
