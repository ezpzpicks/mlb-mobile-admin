"""Official NBA reports and rolling offense/defense player impact."""
from collections import defaultdict
from datetime import datetime, timedelta
from hashlib import sha256
from io import BytesIO
import re
import unicodedata

import numpy as np
import pandas as pd
import pdfplumber
import requests

from builders.nba_live import ET
from builders.nba_model import InputError, timestamp
from builders.nba_rolling import COEFFICIENTS, TEAMS, team_id
from builders.nba_rolling_inputs import archive, lineups

PDF_BASE = "https://ak-static.cms.nba.com/referee/injury/"
PDF_MAX_BYTES = 3_000_000
REPORT_TITLE = re.compile(r"^Injury\s*Report:\s*(\d{2}/\d{2}/\d{2}\s+\d{1,2}:\d{2}\s+[AP]M)$", re.M)
REPORT_PAGE = re.compile(r"^Page\s*(\d+)\s*of\s*(\d+)$", re.M)
REPORT_GAME_TIME = re.compile(r"(?:0[1-9]|1[0-2]):[0-5]\d\s*\(ET\)")
TABLE_HEAD = "gamedategametimematchupteamplayernamecurrentstatusreason"
PLAY = {"Out":0., "Doubtful":.02, "Questionable":.68, "Probable":.95, "Available":.98}
NBA_ABBREVS = dict(zip(TEAMS, "ATL BOS CLE NOP CHI DAL DEN GSW HOU LAC LAL MIA MIL MIN BKN NYK ORL IND PHI PHX POR SAC SAS OKC TOR UTA MEM WAS DET CHA".split()))


def name_key(text):
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD", text).lower())


TEAM_LABELS = {name_key(team): team for team in TEAMS} | {"laclippers": "Los Angeles Clippers"}


def report_matchup(game):
    away, home = (TEAM_LABELS.get(name_key(game[side]["name"])) for side in ("away", "home"))
    if not away or not home or away == home:
        raise InputError("NBA injury report schedule must identify distinct NBA teams.")
    return f"{NBA_ABBREVS[away]}@{NBA_ABBREVS[home]}", away, home


def slate_report_games(games, day):
    """Index the verified slate by ordered NBA pair, keeping the full Eastern tip."""
    bindings = {}
    for game in games:
        tip = timestamp(game["tipoff"], "scheduled tipoff").astimezone(ET)
        if tip.date() != day:
            continue
        pair, _, _ = report_matchup(game)
        if pair in bindings or game["time_valid"] is not True or game["season_year"] != day.year + (day.month >= 7):
            raise InputError("NBA injury report schedule has an ambiguous or unverified matchup.")
        bindings[pair] = (game["game_id"], tip)
    return bindings


def parse_report(data, stamp, slate=None):
    """Read the report's position-based columns, including page continuations."""
    groups = defaultdict(dict)
    current_date = current_time = group_tip = matchup = team = None
    report_day = stamp.strftime("%m/%d/%Y")
    with pdfplumber.open(BytesIO(data)) as doc:
        page_count = len(doc.pages)
        if not 0 < page_count <= 30:
            raise InputError("Unrecognized NBA injury report length.")
        for index, page in enumerate(doc.pages, 1):
            page_text = page.extract_text() or ""
            clocks = REPORT_TITLE.findall(page_text)
            if len(clocks) != 1 or datetime.strptime(clocks[0], "%m/%d/%y %I:%M %p").replace(tzinfo=ET) != stamp:
                raise InputError("NBA injury report timestamp does not match its URL on every page.")
            if REPORT_PAGE.findall(page_text) != [(str(index), str(page_count))]:
                raise InputError("NBA injury report has missing or unordered pages.")
            rows = defaultdict(list)
            for word in page.extract_words():
                rows[round(word["top"], 1)].append(word)
            for top in sorted(rows):
                words = sorted(rows[top], key=lambda word: word["x0"])
                line = " ".join(word["text"] for word in words)
                if REPORT_TITLE.fullmatch(line) or REPORT_PAGE.fullmatch(line) or name_key(line) == TABLE_HEAD:
                    continue
                cells = ["" for _ in range(7)]
                for word in words:
                    col = int(np.searchsorted([.125,.224,.30,.485,.677,.777], word["x0"]/page.width, side="right"))
                    cells[col] += word["text"] + " "
                day, tip, match, label, player, status, _ = map(str.strip, cells)
                if not any((day, tip, match, label, player, status)):
                    continue
                if day:
                    datetime.strptime(day, "%m/%d/%Y")
                    current_date = day
                    current_time = group_tip = matchup = team = None
                if current_date is None:
                    raise InputError("NBA injury report has no date for a game row.")
                if current_date != report_day:
                    continue
                if tip or match:
                    match = match.replace(" ", "")
                    if not re.fullmatch(r"[A-Z]{2,3}@[A-Z]{2,3}", match) or (tip and not REPORT_GAME_TIME.fullmatch(tip)):
                        raise InputError("NBA injury report has an unrecognized game heading.")
                    scheduled = slate.get(match) if slate is not None else None
                    scheduled_tip = scheduled[1] if scheduled else None
                    if slate is not None and scheduled_tip is None:
                        raise InputError("NBA injury report matchup does not match the scheduled slate.")
                    if tip:
                        current_time, group_tip = tip[:5], scheduled_tip
                        if scheduled_tip and scheduled_tip.strftime("%I:%M") != current_time:
                            raise InputError("NBA injury report time disagrees with the scheduled tip.")
                    elif group_tip is None or scheduled_tip != group_tip:
                        raise InputError("NBA injury report grouped time does not match the scheduled tip.")
                    matchup, team = match, None
                if label:
                    team = TEAM_LABELS.get(name_key(label))
                if not (team and matchup and current_time and NBA_ABBREVS[team] in matchup.split("@")):
                    raise InputError("NBA injury report row cannot be assigned to its listed team and game.")
                entry = groups[(matchup,current_time)].setdefault(team, {"complete": True, "players": {}})
                if not player and not status:
                    continue
                if "notyetsubmitted" in name_key(player + status):
                    entry["complete"] = False
                    continue
                last, _, first = player.partition(",")
                if status not in PLAY or not name_key(first) or not name_key(last):
                    entry["complete"] = False
                    continue
                previous = entry["players"].setdefault(name_key(first + last), status)
                if previous != status:
                    entry["complete"] = False
    if not any(team["players"] for teams in groups.values() for team in teams.values()):
        raise InputError("NBA injury report has no player rows for its Eastern date.")
    return groups


def read_published_pdf(url):
    with requests.get(url, timeout=(4, 8), stream=True, allow_redirects=False) as response:
        response.raise_for_status()
        if (response.status_code != 200 or response.url != url
            or response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/pdf"):
            raise InputError("NBA injury report source did not return a direct PDF.")
        buffer = BytesIO()
        for chunk in response.iter_content(65_536):
            buffer.write(chunk)
            if buffer.tell() > PDF_MAX_BYTES:
                raise InputError("NBA injury report exceeds the PDF size limit.")
    data = buffer.getvalue()
    if not data.startswith(b"%PDF-"):
        raise InputError("NBA injury report has no PDF header.")
    return data


def official_report(now, games=None):
    """Verify the latest elapsed Eastern slot in the NBA's public PDF series."""
    local = now.astimezone(ET)
    stamp = local.replace(minute=local.minute // 15 * 15, second=0, microsecond=0)
    # The NBA's public injury report links use quarter-hour Eastern filenames.
    # Make one request for that slot. A missing or rejected file supplies no new evidence.
    url = f"{PDF_BASE}Injury-Report_{stamp:%Y-%m-%d_%I_%M%p}.pdf"
    data = read_published_pdf(url)
    slate = slate_report_games(games, stamp.date()) if games is not None else None
    return {"at": stamp, "url": url, "sha256": sha256(data).hexdigest(), "games": parse_report(data, stamp, slate),
            "slate": slate}


def month_impacts(games, season, first):
    """Possession-weighted ridge on verified five-on-five stints."""
    from scipy import sparse
    from scipy.linalg import solve

    earlier = games[games.date.lt(pd.Timestamp(first)) & games.date.ge(pd.Timestamp(first)-pd.Timedelta(days=840))]
    use = earlier[["game_id","date","h_pts","a_pts","poss","length","neutral"]]
    tape = pd.concat([lineups(year) for year in range(season-2,season+1)],ignore_index=True)
    tape = tape[tape.location_team.eq("home")].merge(use,on="game_id",validate="m:1")
    players_in = re.compile(r"(?:^|,\s*)(\d+)\s+")
    home = tape.lineup_team.fillna("").map(players_in.findall)
    away = tape.lineup_opp.fillna("").map(players_in.findall)
    wrong = home.map(lambda x:len(x)!=5 or len(set(x))!=5) | away.map(lambda x:len(x)!=5 or len(set(x))!=5)
    sums = tape.groupby("game_id")[["pts_team","pts_opp","poss_team","poss_opp","secs_played"]].sum()
    stats = use.set_index("game_id").join(sums)
    valid = stats.pts_team.eq(stats.h_pts) & stats.pts_opp.eq(stats.a_pts) & (stats.poss_team-stats.poss_opp).abs().le(7)
    valid &= ((stats.poss_team+stats.poss_opp)/2-stats.poss).abs().le(12) & (stats.secs_played-stats.length*60).abs().le(12)
    valid &= ~stats.index.isin(tape.loc[wrong,"game_id"])
    tape = tape.assign(home=home,away=away).loc[tape.game_id.isin(stats.index[valid])].sort_values(["date","game_id","period","stint"])
    if len(tape) < 1000:
        raise InputError("NBA lineup archive has too few verified stints.")
    players = sorted(set().union(*tape.home)|set().union(*tape.away))
    index = {v:i for i,v in enumerate(players)}
    n = len(index)
    h = np.array([[index[p] for p in v] for v in tape.home])
    a = np.array([[index[p] for p in v] for v in tape.away])
    m = 2*len(tape)
    cols = np.empty((m,12),dtype=np.int32)
    cols[0::2,:5],cols[0::2,5:10],cols[1::2,:5],cols[1::2,5:10] = h,a+n,a,h+n
    cols[:,-2],cols[:,-1] = 2*n,2*n+1
    coeff = np.tile([1.]*5+[-1.]*5+[1.,0.],(m,1))
    coeff[0::2,-1] = np.where(tape.neutral,0.,.5)
    coeff[1::2,-1] = -coeff[0::2,-1]
    x = sparse.csr_matrix((coeff.ravel(),(np.repeat(np.arange(m),12),cols.ravel())),shape=(m,2*n+2))
    pts = tape[["pts_team","pts_opp"]].to_numpy().ravel()
    poss = tape[["poss_team","poss_opp"]].to_numpy().ravel()
    net = tape.pts_team-tape.pts_opp
    running = net.groupby(tape.game_id).cumsum()-net
    deweight = np.where(tape.secs_game_start.ge(2520)&running.abs().ge(18),.45,1.)
    decay = np.repeat(np.exp2((tape.date-pd.Timestamp(first)).dt.days.to_numpy()/210)*deweight,2)
    normal = (x.T @ x.multiply((poss*decay)[:,None])).toarray()
    rating = solve(normal + np.diag(np.r_[np.repeat(2700.,2*n),0.,135.]), x.T @ (100*pts*decay),assume_a="pos")
    return {"month":first,"stints":len(tape),"players":{p:[float(rating[i]),float(rating[i+n])] for p,i in index.items()}}


def as_of_rotation_inputs(season, day):
    dates = pd.Timestamp(day).date()
    history = pd.concat([archive("player_game_logs", year, ["game_id","game_date","team_id","player_id","min"])
                         for year in [season-1,season]],ignore_index=True)
    history = history[history.game_id.str.startswith("002") & history.game_date.lt(dates) & history.game_date.ge(dates-timedelta(days=125)) & history["min"].gt(0)]
    primary = archive("player_seasons",season,["player_id","name"])
    name_map = defaultdict(set)
    for r in primary.itertuples():
        name_map[name_key(r.name)].add(r.player_id)
    team_minutes = defaultdict(list)
    for (team, when, _), rows in history.sort_values(["game_date","game_id"]).groupby(["team_id","game_date","game_id"],sort=True):
        total = rows["min"].sum()
        if len(rows) == rows.player_id.nunique() and 238.5 <= total <= 315.5:
            team_minutes[team].append(dict(zip(rows.player_id,rows["min"]*240/total)))
    return team_minutes,name_map


def allocate(wanted, caps):
    if caps.sum() < 240-1e-6:
        return None
    real = np.zeros(len(wanted))
    available = (wanted > 0) & (caps > 0)
    remaining = 240.
    while available.any():
        counts = remaining * wanted[available] / wanted[available].sum()
        pinned = counts > caps[available]+1e-9
        if not pinned.any():
            real[available] = counts
            return real
        index = np.flatnonzero(available)[pinned]
        real[index]=caps[index]
        remaining -= caps[index].sum()
        available[index]=False
    return real if abs(real.sum()-240)<1e-6 else None


def rotation(history, listed, names, impacts):
    sample = history[-15:]
    if len(sample) < 5 or not listed:
        return None
    reference, past = defaultdict(float), defaultdict(list)
    for minutes in sample:
        for p,m in minutes.items():
            reference[p] += m/len(sample)
    for minutes in history[-32:]:
        for p,m in minutes.items():
            past[p].append(m)
    status = {}
    for name,s in listed.items():
        ids = names[name]
        same = ids & reference.keys()
        if len(same) == 1 or len(ids) == 1:
            status[next(iter(same or ids))]=s
        else:
            return None
    roster = sorted(reference.keys()|status.keys())
    ref = np.array([reference[p] for p in roster])
    healthy = np.array([.7*max(float(np.median(past[p][-6:])),r)+.3*r if len(past[p])>=3 else r for p,r in zip(roster,ref)])
    caps = np.maximum(ref,np.clip(healthy*1.35,14.,42.))
    listed_status = [status.get(p) for p in roster]
    wanted = np.where([s is None for s in listed_status],ref,healthy)
    imp = np.array([impacts.get(p,[0.,0.]) for p in roster])
    plans = []
    for q in [None,"Available","Out"]:
        chances = np.array([PLAY.get(q if q and s=="Questionable" else s,1.) for s in listed_status])
        minutes = allocate(wanted*chances,caps*chances)
        if minutes is None:
            return None
        plans.append((minutes-ref) @ imp / 48)
    return plans


def game_report(game, report):
    tip = timestamp(game["tipoff"], "scheduled tipoff").astimezone(ET)
    stamp = report["at"]
    if stamp.date() != tip.date() or stamp >= tip or game["season_year"] != tip.year + (tip.month >= 7):
        return None
    pair, away, home = report_matchup(game)
    slate = report.get("slate")
    if slate is not None and slate.get(pair) != (game["game_id"], tip):
        return None
    key = pair, tip.strftime("%I:%M")
    teams = report["games"].get(key, {})
    if set(teams) == {away, home} and all(teams[team]["complete"] and teams[team]["players"] for team in (away,home)):
        return teams
    return None


def game_adjustment(game, baseline, report, listed, impact, inputs):
    minutes,names = inputs
    results = []
    for side in ["home","away"]:
        team = game[side]["name"].replace("LA Clippers","Los Angeles Clippers")
        r = rotation(minutes[team_id(team)],listed[team]["players"],names,impact["players"])
        if r is None:
            return None
        results.append(r)
    h,a = results
    cases = []
    for (h_off,h_def),(a_off,a_def) in zip(h,a):
        home = (h_off-a_def)*baseline["pace"]/100
        away = (a_off-h_def)*baseline["pace"]/100
        cases.append({"margin":float((home-away)*COEFFICIENTS["injury_margin_multiplier"]),
                      "total":float((home+away)*COEFFICIENTS["injury_total_multiplier"])})
    return {"reportAt":report["at"].isoformat(),"url":report["url"],"sha256":report["sha256"],"impactMonth":impact["month"],
            "weighted":cases[0],"questionableIn":cases[1],"questionableOut":cases[2]}
