"""Scheduled NFL projections using the unchanged production model and grades."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import re
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from builders.nfl_rotowire_props import SourceError, apply_quotes, name_key, team_key
from shared.ncaaf_auto_builder import MarketGame, number, timestamp
from shared.nfl_auto_storage import POLICY, clean, records
from builders.nfl_independent_spread import VERSION as SPREAD_VERSION, grade_projection, storage_fields, storage_version
from builders.nfl_independent_total import grade_projection as total_grade_projection, storage_fields as total_storage_fields, storage_version as total_storage_version

ET = ZoneInfo("America/New_York")
# Include the first half-hour tick after the game-day inactive lists arrive.
# A 75-minute window misses the :37 run for a 1 PM kickoff and waits until :07.
PREGAME_WINDOW_MINUTES = 90

# Official 2026 Week 12 flex, not a blanket weekday/time remapping. Require
# exact native ID, ordered teams, season, week, date and one of the two known
# kickoff instants. Source: https://www.nfl.com/news/week-12-schedule-change
_WEEK_12_FLEX = {
    "2026_12_TEN_JAX": ("TEN", "JAX", "16:05", "13:00"),
    "2026_12_NE_LAC": ("NE", "LAC", "20:20", "16:05"),
    "2026_12_LV_CLE": ("LV", "CLE", "13:00", "20:20"),
}
_WEEK_12_FLEX_DATE = "2026-11-29"


def reconcile_flex(game, kickoff):
    # https://media.nfl.com/news-and-releases/week-14-schedule-change--chiefs-bengals-to-1-p-m--et
    if game["Game ID"] == "2026_14_KC_CIN":
        fixture, week, day = ("KC", "CIN", "16:25", "13:00"), 14, "2026-12-13"
    else:
        fixture, week, day = _WEEK_12_FLEX.get(game["Game ID"]), 12, _WEEK_12_FLEX_DATE
    if fixture is None:
        return kickoff
    away, home, stale, official = fixture
    if (game["Away Team"], game["Home Team"], game["Season"], game["Week"], game["Date"]) != (
            away, home, 2026, week, day):
        raise SourceError("NFL flex kickoff identity disagrees with the verified fixture.")
    stale_at, official_at = (
        datetime.fromisoformat(f"{day}T{value}:00").replace(tzinfo=ET)
        for value in (stale, official)
    )
    if kickoff not in (stale_at, official_at):
        raise SourceError("NFL flex kickoff is neither the known prior nor the verified league time.")
    game["Verified Flex"] = True
    return official_at


def preview_matches_flex_clock(game, rows):
    # These are *saved* preview clocks: do not normalize/reconcile them or
    # stale legacy builds would be mistaken for the corrected preview.
    if not game.get("Verified Flex") and not game.get("ESPN Game ID"):
        return bool(rows)
    return any(timestamp(r.get("Game Time")) == timestamp(game["Game Time"]) for r in rows)


def normalize_game(row):
    game = dict(row)
    kickoff = timestamp(row.get("Game Time"))
    if kickoff is None:
        raw = str(row.get("Game Date", row.get("Date", "")))[:10] + " " + str(row.get("Game Time", ""))
        try:
            kickoff = datetime.strptime(raw, "%Y-%m-%d %H:%M").replace(tzinfo=ET)
        except ValueError:
            raise SourceError("NFL schedule kickoff is missing or invalid.") from None
    game.update({"Date": str(kickoff.astimezone(ET).date()), "Game Date": str(kickoff.astimezone(ET).date()),
        "Game Time": kickoff.isoformat(), "Away Team": team_key(row["Away Team"]), "Home Team": team_key(row["Home Team"]),
        "Season": int(float(row["Season"])), "Week": int(float(row["Week"])), "Game ID": str(row["Game ID"])})
    if game["Away Team"] == game["Home Team"] or not game["Game ID"]:
        raise SourceError("Invalid NFL schedule identity.")
    game["Game Time"] = reconcile_flex(game, kickoff).isoformat()
    return game


def espn_pregame_fixtures(day, *, get=None, on_event=lambda *a, **kw: None):
    """Return exact same-Eastern-date NFL fixtures, quarantining only bad events."""
    from collections import Counter
    get = get or requests.get
    try:
        resp = get("https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard",
                   params={"dates": day.replace("-", "")}, timeout=12)
        resp.raise_for_status()
        payload = resp.json()
        events = payload["events"]
        if not isinstance(events, list):
            raise ValueError("Invalid scoreboard events")
    except (requests.RequestException, KeyError, TypeError, ValueError) as exc:
        raise SourceError(f"NFL dated scoreboard unavailable or invalid: {exc}") from exc
    fixtures = []
    raw_ids = Counter(str(event.get("id", "")) for event in events if isinstance(event, dict))
    pairs = Counter()
    for event in events:
        event_id = str(event.get("id", "")) if isinstance(event, dict) else ""
        try:
            status = event["status"]["type"]
            if status["state"] != "pre" or status.get("completed"):
                continue
            kickoff = timestamp(event.get("date"))
            if kickoff is not None and str(kickoff.astimezone(ET).date()) != day:
                continue
            competition, = event["competitions"]
            teams = competition["competitors"]
            away, = [team_key(t["team"]["abbreviation"]) for t in teams if t["homeAway"] == "away"]
            home, = [team_key(t["team"]["abbreviation"]) for t in teams if t["homeAway"] == "home"]
            # A pregame card with the same exact teams but a missing clock
            # must still quarantine that pair, not only duplicate valid rows.
            pairs[(away, home)] += 1
            if kickoff is None:
                raise ValueError("Missing kickoff")
            season = int(event["season"]["year"])
            week = int((event.get("week") or payload["week"])["number"])
            if away == home or not event_id.isdigit() or len(teams) != 2:
                raise ValueError("Invalid fixture identity")
            fixtures.append({"event_id": event_id, "away": away, "home": home,
                             "kickoff": kickoff, "season": season, "week": week,
                             "regular": int(event["season"]["type"]) == 2})
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            on_event("schedule_fixture_rejected", event_id=event_id, reason=str(exc))
    result = []
    for fixture in fixtures:
        if raw_ids[fixture["event_id"]] != 1 or pairs[(fixture["away"], fixture["home"])] != 1:
            on_event("schedule_fixture_rejected", event_id=fixture["event_id"], reason="Duplicate scoreboard fixture identity")
        else:
            result.append(fixture)
    return result


def resolve_date_schedule(day, saved_rows, live_schedule, *, on_event=lambda *a, **kw: None, get=None):
    """Discover missing current fixtures using ESPN + the native season schedule.

    Only the ordinary forecast path writes anything. No synthetic native IDs,
    schedule replacement, or changes to saved projections/grade policies.
    """
    def normalized(rows):
        out = []
        for row in rows:
            try:
                game = normalize_game(row)
                if game["Date"] == day:
                    out.append(game)
            except (SourceError, KeyError, ValueError, TypeError) as exc:
                on_event("schedule_rejected", reason=str(exc))
        return out

    saved = normalized(saved_rows)
    try:
        fixtures = espn_pregame_fixtures(day, get=get, on_event=on_event)
    except SourceError as exc:
        # Preserve the existing saved-only path for transient ESPN failure.
        # Newly discovered rows are not admitted without a genuine scoreboard.
        on_event("schedule_discovery_unavailable", reason=str(exc), saved=len(saved))
        return saved

    def match(game, fixture):
        if (game["Away Team"], game["Home Team"], game["Season"]) != (
                fixture["away"], fixture["home"], fixture["season"]):
            return False
        if fixture["regular"] and game["Week"] != fixture["week"]:
            return False
        if game["Game ID"] != f'{game["Season"]}_{game["Week"]:02d}_{game["Away Team"]}_{game["Home Team"]}':
            return False
        if timestamp(game["Game Time"]) != fixture["kickoff"]:
            return False
        if str(game.get("Completed", "")).lower() in {"true", "1", "yes"}:
            return False
        return not all(str(game.get(k, "")).strip() not in {"", "None", "nan"}
                       for k in ("Away Score", "Home Score"))

    live_by_season = {}
    result = []
    for fixture in fixtures:
        candidates = [g for g in saved if match(g, fixture)]
        source = "saved_schedule_verified"
        if len(candidates) != 1:
            season = fixture["season"]
            if season not in live_by_season:
                try:
                    # Filter before normalizing: the season feed includes past
                    # games and future placeholder kickoff times.
                    current = live_schedule(season)
                    live_by_season[season] = normalized(
                        row for row in current if str(row.get("Game Date", row.get("Date", "")))[:10] == day)
                except Exception as exc:
                    on_event("schedule_discovery_unavailable", reason=f"{type(exc).__name__}: {exc}")
                    live_by_season[season] = []
            candidates = [g for g in live_by_season[season] if match(g, fixture)]
            source = "live_schedule_recovered"
        if len(candidates) != 1:
            on_event("schedule_fixture_unresolved", event_id=fixture["event_id"],
                     away=fixture["away"], home=fixture["home"], matches=len(candidates))
            continue
        game = {**candidates[0], "ESPN Game ID": fixture["event_id"], "Verified Schedule": True}
        result.append(game)
        if source == "live_schedule_recovered":
            on_event("schedule_fixture_recovered", game_id=game["Game ID"],
                     event_id=fixture["event_id"], kickoff=game["Game Time"],
                     source="ESPN dated scoreboard + current native season schedule")
    return result


def same_scheduled_game(original, check):
    """A new live-discovered fixture must still have fresh ESPN verification."""
    if not check:
        return False
    fields = ("Game ID", "Away Team", "Home Team", "Season", "Week", "Date")
    if not all(original.get(k) == check.get(k) for k in fields):
        return False
    if timestamp(original.get("Game Time")) is None or timestamp(original["Game Time"]) != timestamp(check.get("Game Time")):
        return False
    if original.get("ESPN Game ID") and original["ESPN Game ID"] != check.get("ESPN Game ID"):
        return False
    return True


def verified_schedule_rest(game, rows):
    """Refresh only calendar rest for the exact ESPN-confirmed native fixture.

    The season schedule must independently agree with the last completed game
    for each ordered team. An unverified or conflicting source cannot supply
    new rest values; the caller retains its original schedule row.
    """
    if game.get("Verified Schedule") is not True or not str(game.get("ESPN Game ID","")).isdigit():
        return None
    gid=str(game["Game ID"])
    candidates=[row for row in rows if str(row.get("Game ID",""))==gid]
    if len(candidates)!=1:
        return None
    try:
        current=normalize_game(candidates[0])
        if not same_scheduled_game(game,{**current,"ESPN Game ID":game["ESPN Game ID"]}):
            return None
        target=datetime.fromisoformat(game["Date"]).date()
        if str(current.get("Completed","")).lower() in {"true","1","yes"}:
            return None
        if all(number(current.get(k)) is not None for k in ("Away Score","Home Score")):
            return None
        evidence={"source":"current native season schedule and completed previous fixtures"}
        for side in ("Away","Home"):
            club=game[f"{side} Team"]
            prior=[]
            for row in rows:
                if str(row.get("Game ID",""))==gid or int(float(row.get("Season",0)))!=game["Season"]:
                    continue
                if club not in (team_key(row.get("Away Team","")),team_key(row.get("Home Team",""))):
                    continue
                if int(float(row.get("Week",0)))>=game["Week"]:
                    continue
                if any(number(row.get(k)) is None or number(row.get(k))<0 for k in ("Away Score","Home Score")):
                    continue
                day=datetime.fromisoformat(str(row.get("Game Date") or row.get("Date"))[:10]).date()
                if day<target:
                    prior.append((day,str(row["Game ID"])))
            if not prior:
                return None
            latest=max(day for day,_ in prior)
            ids=[event_id for day,event_id in prior if day==latest]
            rest=(target-latest).days
            stated=number(current.get(f"{side} Rest"))
            if len(ids)!=1 or not 1<=rest<=20 or stated!=rest:
                return None
            evidence[side.lower()]={"days":rest,"previous_game_id":ids[0],"previous_date":latest.isoformat()}
        return {"Away Rest":evidence["away"]["days"],"Home Rest":evidence["home"]["days"],"Verified Rest":evidence}
    except (KeyError,TypeError,ValueError,SourceError,OverflowError):
        return None


def phase_for_game(game, now, previous, *, game_preview_ready=True):
    kickoff = timestamp(game["Game Time"])
    minutes = (kickoff - now).total_seconds() / 60
    local = now.astimezone(ET)
    if game["Date"] != str(local.date()) or local.hour < 8 or minutes < 10:
        return None
    if str(game.get("Completed", "")).lower() in {"true", "1", "yes"}:
        return None
    if all(str(game.get(k, "")).strip() not in {"", "None", "nan"} for k in ("Away Score", "Home Score")):
        return None
    gid = game["Game ID"]
    if minutes <= PREGAME_WINDOW_MINUTES and (gid, "pregame") not in previous:
        return "pregame"
    if 15 <= minutes <= 45 and (gid, "pregame") in previous and (gid, "late") not in previous:
        return "late"
    if minutes > PREGAME_WINDOW_MINUTES and (gid, "early") not in previous and (gid, "pregame") not in previous:
        return "early"
    if (minutes > PREGAME_WINDOW_MINUTES and not game_preview_ready
            and (gid, "early") in previous and (gid, "early_models") not in previous
            and (gid, "pregame") not in previous):
        return "early_models"
    return None


def game_market(rows, game, now):
    normalized = []
    for row in rows:
        try:
            value = dict(row)
            for col in ("Away Team", "Home Team"):
                value[col] = team_key(value[col])
            if value.get("Market") == "Spread":
                value["Selection"] = team_key(value.get("Selection"))
            normalized.append(value)
        except (SourceError, KeyError):
            continue
    selected = {}
    for row in normalized:
        if row.get("Date") != game["Date"] or row.get("Away Team") != game["Away Team"] or row.get("Home Team") != game["Home Team"]:
            continue
        if str(row.get("Source", "")).lower() != "scoresandodds" or row.get("Snapshot Status") not in {"LIVE", "FINAL_PREGAME"}:
            continue
        key = row.get("Market"), row.get("Selection") if row.get("Market") == "Spread" else str(row.get("Side") or row.get("Selection", "")).lower()
        captured = timestamp(row.get("Updated At"))
        if captured and (key not in selected or captured > timestamp(selected[key]["Updated At"])):
            selected[key] = row
    sides = [selected.get(k) for k in (("Spread", game["Away Team"]), ("Spread", game["Home Team"]), ("Total", "over"), ("Total", "under"))]
    if not all(sides):
        raise SourceError("Waiting for fresh ScoresAndOdds spread/total sides matching the NFL kickoff.")
    times = [timestamp(r.get("Updated At")) for r in sides]
    kickoffs = [timestamp(r.get("Game Time")) for r in sides]
    lines = [number(r.get("Line")) for r in sides]
    if any(x is None for x in [*times, *kickoffs, *lines]):
        raise SourceError("Incomplete NFL market timestamps or lines.")
    if any(not -timedelta(minutes=5) <= now - t <= timedelta(minutes=90) for t in times) or max(times) - min(times) > timedelta(minutes=5):
        raise SourceError("NFL spread/total snapshots are stale or inconsistent.")
    kickoff = timestamp(game["Game Time"])
    if kickoff <= now or any(abs((t - kickoff).total_seconds()) > 60 for t in kickoffs):
        raise SourceError("NFL market kickoff does not match the live schedule.")
    if abs(lines[0] + lines[1]) > .001 or abs(lines[2] - lines[3]) > .001 or lines[2] <= 0:
        raise SourceError("NFL spread/total sides are inconsistent.")
    return MarketGame(game["Date"], game["Away Team"], game["Home Team"], kickoff, min(times), lines[1], lines[2], None, None, str(sides[1].get("Game Key", "")))


def fetch_depth(builder, teams, season, *, on_event=None):
    """Resolve only scheduled teams directly from ESPN Core, with bounded I/O.

    The manual loader's 21-page all-time athlete directory is unnecessary here.
    Skill positions retain the full chart so an injured WR3 can be replaced by
    the actual next receiver. Other positions retain rank-three depth.
    """
    started = datetime.now(timezone.utc)
    def get(url):
        response = requests.get(url, headers={"User-Agent": "EZPZ-NFL-Automation/1.0"}, timeout=15)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise SourceError("ESPN Core returned an invalid response.")
        return payload
    def chart(team):
        url = f"https://sports.core.api.espn.com/v2/sports/football/leagues/nfl/seasons/{season}/teams/{builder.ESPN_TEAM_IDS[team]}/depthcharts"
        data = get(url)
        charts = [x for x in data.get("items", []) if isinstance(x, dict)]
        selected = []
        for markers in ({"QB", "RB", "WR", "TE", "LT", "LG", "C", "RG", "RT"},
                        {"DE", "LDE", "RDE", "LE", "RE", "EDGE", "DT", "NT", "MLB", "LB", "ILB", "LILB", "RILB", "OLB", "LCB", "RCB", "CB", "NB", "S", "FS", "SS", "LOLB", "ROLB", "WLB", "SLB"}):
            def score(c):
                return len({str(e.get("position", {}).get("abbreviation", k)).upper() for k, e in c.get("positions", {}).items()} & markers)
            best = max(charts, key=score, default=None)
            if best is None or score(best) < 4:
                raise SourceError(f"ESPN Core has no complete depth chart for {team}.")
            if best not in selected:
                selected.append(best)
        entries = []
        for c in selected:
            for key, entry in c.get("positions", {}).items():
                raw_pos = str(entry.get("position", {}).get("abbreviation", key)).upper()
                pos = builder._normalize_espn_depth_position(raw_pos)
                if not pos:
                    continue
                for order, athlete in enumerate(entry.get("athletes", []), 1):
                    rank = builder._int(athlete.get("rank", order), order)
                    if rank > 3 and pos not in {"QB", "RB", "WR", "TE"}:
                        continue
                    ref = str(athlete.get("athlete", {}).get("$ref", "")).replace("http://", "https://")
                    if not re.fullmatch(r"https://sports\.core\.api\.espn\.com/v2/sports/football/leagues/nfl/(?:seasons/\d{4}/)?athletes/\d+(?:\?[^\s]*)?", ref):
                        raise SourceError(f"Invalid ESPN Core player identity for {team}.")
                    entries.append((team, pos, raw_pos, max(1, rank), builder._int(athlete.get("slot", order), order), ref))
        return entries
    failures = {}
    def safe_chart(team):
        try:
            return chart(team)
        except Exception as exc:
            failures[team] = str(exc)
            return []
    def safe_get(url):
        try:
            return get(url)
        except Exception:
            return None
    with ThreadPoolExecutor(max_workers=8) as pool:
        entries = [r for group in pool.map(safe_chart, sorted(set(teams))) for r in group]
        urls = list(dict.fromkeys(row[-1] for row in entries))
        athletes = dict(zip(urls, pool.map(safe_get, urls)))
    rows = []
    for team, pos, raw_pos, rank, slot, ref in entries:
        athlete = athletes[ref]
        if not athlete:
            failures[team] = "A current ESPN Core player could not be resolved."
            continue
        name = str(athlete.get("displayName", athlete.get("fullName", "")))
        if not name or not athlete.get("status"):
            failures[team] = "Incomplete current player status."
            continue
        status, injury, probability = builder._espn_athlete_availability(athlete)
        rows.append({"team_norm": team, "player_name_display": name, "name_norm": builder._normalize_name(name),
            "pos_norm": pos, "raw_pos_norm": raw_pos, "pos_rank_num": rank, "pos_slot_num": slot,
            "depth_source": "ESPN Core current depth chart", "espn_id": ref.split("/athletes/")[1].split("?")[0],
            "espn_injury_status": status, "espn_injury": injury, "espn_auto_probability": probability})
    if on_event:
        on_event("espn_core_depth_read", teams=sorted(set(teams)), players=len(athletes), observed_at=started.isoformat(), rejected_teams=failures)
    frame = pd.DataFrame([r for r in rows if r["team_norm"] not in failures])
    if not frame.empty:
        frame = frame.sort_values(["team_norm", "pos_norm", "pos_rank_num", "pos_slot_num", "player_name_display"]).drop_duplicates(["team_norm", "pos_norm", "name_norm"])
    return frame, started.isoformat()


def checked_depth(depth, game, inactives, now):
    if int(inactives["season"]) != game["Season"]:
        raise SourceError("RotoWire inactive list belongs to a different season.")
    age = now - datetime.fromisoformat(inactives["observed_at"])
    if not timedelta(0) <= age <= timedelta(minutes=15):
        raise SourceError("Refresh game-day inactives before the final NFL build.")
    output = depth.copy()
    for team in (game["Away Team"], game["Home Team"]):
        if team in inactives.get("rejected_teams", {}):
            raise SourceError(f"Invalid RotoWire inactive list for {team}: {inactives['rejected_teams'][team]}.")
        if team not in inactives["teams"]:
            raise SourceError(f"Waiting for {team}'s published game-day inactive list.")
        inactive = {name_key(p) for p in inactives["teams"][team]}
        for index, row in output[output["team_norm"] == team].iterrows():
            status = str(row["espn_injury_status"]).upper()
            if name_key(row["player_name_display"]) in inactive:
                output.at[index, "espn_injury_status"] = "INACTIVE"
                output.at[index, "espn_auto_probability"] = 0.0
            elif status not in {"OUT", "IR", "INJURED RESERVE", "SUSPENDED", "PUP", "NFI"}:
                # This confirms eligibility, not health or a full workload.
                output.at[index, "espn_injury_status"] = "ACTIVE"
                output.at[index, "espn_auto_probability"] = 1.0
    return output


def weekly_inputs(builder, db, season, week, *, now, commit, on_event):
    from builders import nfl_slot_matchups as slots
    from builders import nfl_prop_matchup_research as prop_research
    key = f"weekly:{builder.MODEL_VERSION}:{SPREAD_VERSION}:{prop_research.VERSION}:{season}:{week}"
    cached = db.cached(key)
    if cached and timedelta(0) <= now - datetime.fromisoformat(cached[0]) <= timedelta(hours=36):
        data = cached[1]
        input_observed_at = cached[0]
        on_event("weekly_inputs_cache_hit", season=season, week=week)
    else:
        input_observed_at = now.isoformat()
        on_event("weekly_inputs_build", season=season, week=week)
        ratings = builder._build_automated_ratings(season, week)
        if not builder._ratings_quality(ratings)["valid"]:
            raise SourceError("Complete production NFL ratings are not ready.")
        stats = {str(year): records(builder._load_player_stats_season(year)) for year in (season - 1, season)}
        if not stats[str(season)] or max(int(r.get("week", 0) or 0) for r in stats[str(season)]) < max(1, week - 1):
            raise SourceError("Current NFL player statistics are not updated through the previous week.")
        data = {"ratings": records(ratings), "stats": stats,
            "profiles": records(builder._blended_player_profiles(season, week)),
            "defense_profiles": records(builder._defense_position_profiles(season, week)),
            "player_values": builder._blend_player_values(season, week),
            "slot_history": records(slots._slot_history(builder, season, max(0, week - 1))),
            "prop_research": prop_research.load_context(builder, season, week),
            "schedules": {str(y): records(builder._schedule_for_season(y)) for y in range(season - builder.HOME_FIELD_LOOKBACK_SEASONS, season + 1)}}
        if not data["profiles"] or not data["defense_profiles"]:
            raise SourceError("NFL player or opponent profiles are unavailable.")
        if commit:
            db.cache(key, data, now)
    stats_loader, schedule_loader = builder._load_player_stats_season, builder._schedule_for_season
    builder._load_player_stats_season = lambda year: pd.DataFrame(data["stats"][str(year)]) if str(year) in data["stats"] else stats_loader(year)
    builder._schedule_for_season = lambda year, refresh=False: pd.DataFrame(data["schedules"][str(year)]) if str(year) in data["schedules"] else schedule_loader(year, refresh=refresh)
    slots._HISTORY_CACHE[(season, max(0, week - 1))] = pd.DataFrame(data["slot_history"], columns=["season", "week", "team", "opponent", "slot", "player", "market", "actual"])
    prop_research.CACHE[(int(season), int(week))] = data["prop_research"]
    return {**data, "input_cache_key": key, "input_observed_at": input_observed_at, "ratings": pd.DataFrame(data["ratings"]), "profiles": pd.DataFrame(data["profiles"]), "defense_profiles": pd.DataFrame(data["defense_profiles"])}


def environment(builder, game):
    from builders import nfl_covers
    raw_roof = str(game.get("Roof", "")).strip().lower()
    roof = raw_roof if raw_roof in {"dome", "closed", "open", "outdoors", "outdoor"} else None
    result = {"roof": roof, "temperature": None, "wind": None, "precipitation": None,
        "status": "unavailable", "source": "Covers.com", "reason": None, "fetched_at": None}
    if roof in {"dome", "closed"}:
        return {**result, "status": "enclosed", "source": "Checked schedule: enclosed stadium"}

    try:
        card = nfl_covers._match_weather(game["Away Team"], game["Home Team"])
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
        return {**result, "reason": "Weather provider lookup failed"}
    if not isinstance(card, dict) or not card:
        return {**result, "reason": "No matching weather card"}
    fetched = number(card.get("fetched_at"))
    if fetched is None or not 0 <= datetime.now(timezone.utc).timestamp() - fetched <= nfl_covers.WEATHER_TTL:
        return {**result, "reason": "Missing or stale weather fetch time"}
    result["fetched_at"] = datetime.fromtimestamp(fetched, timezone.utc).isoformat()
    temp, wind = number(card.get("temperature")), number(card.get("wind"))
    precip = card.get("precipitation")
    if temp is not None and -100 <= temp <= 140:
        result["temperature"] = temp
    if wind is not None and 0 <= wind <= 200:
        result["wind"] = wind
    if card.get("condition_supported") is True and precip in ("None", "Rain", "Heavy Rain", "Snow", "Heavy Snow"):
        result["precipitation"] = precip
    if any(result[key] is None for key in ("temperature", "wind", "precipitation")):
        return {**result, "reason": "Incomplete or malformed weather card"}
    return {**result, "status": "available"}


def input_identity(game, market, quotes, depth, weather, inactives):
    # Observation timestamps and HTML hashes change even if the model inputs do
    # not. Exclude those from the change fingerprint; keep them in provenance.
    value = {"game": {k: game[k] for k in ("Game ID", "Game Time", "Away Team", "Home Team", "Season", "Week")},
        "market": [market.home_spread, market.total], "quotes": sorted(quotes, key=lambda q: (q["team"], q["player"], q["market"], q["book"])),
        **({"verified_rest":[game["Away Rest"],game["Home Rest"]]} if game.get("Verified Rest") else {}),
        "depth": sorted(records(depth), key=lambda r: (r["team_norm"], r["pos_norm"], r["pos_rank_num"], r["name_norm"])),
        "weather": {k: v for k, v in weather.items() if k != "fetched_at"}, "inactives": {t: inactives["teams"].get(t, []) for t in (game["Away Team"], game["Home Team"])} if inactives else {}}
    return hashlib.sha256(json.dumps(clean(value), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def withhold_unavailable_quotes(evaluated, threshold):
    """Keep the public site's independent yardage grader from reviving a hold."""
    output = evaluated.copy()
    held = pd.to_numeric(output.get("_play_probability", pd.Series(0.0, index=output.index)), errors="coerce").fillna(0.0) < threshold
    output.loc[held, "Grade"] = "Availability hold"
    output.loc[held, "Track"] = False
    output.loc[held, "Pick"] = "Availability hold"
    for column in ("Market Line", "Over Odds", "Under Odds", "Pick Odds", "Implied Probability", "Probability Edge", "Projection Edge", "Expected Value"):
        output.loc[held, column] = float("nan")
    output.loc[held, "Line Source"] = "Quote withheld: availability below 90%; original quote retained in build provenance"
    return output


def compute(builder, game, market, weekly, depth, props, *, now, phase, depth_at, inactives=None):
    if not timedelta(0) <= now - datetime.fromisoformat(depth_at) <= timedelta(minutes=15):
        raise SourceError("Current depth/availability observation is stale.")
    if depth.empty or not {game["Away Team"], game["Home Team"]}.issubset(set(depth["team_norm"])):
        raise SourceError("A complete current depth chart is unavailable for this NFL matchup.")
    if phase != "early":
        depth = checked_depth(depth, game, inactives, now)
    depth = depth[depth["team_norm"].isin([game["Away Team"], game["Home Team"]])].copy()
    injuries = {(r["team_norm"], r["name_norm"]): {"status": r["espn_injury_status"], "auto_probability": r["espn_auto_probability"], "injury": r["espn_injury"]} for r in records(depth)}
    lineups, summaries, ratings = {}, {}, {}
    for side in ("Away", "Home"):
        team = game[f"{side} Team"]
        ratings[side] = builder._team_row(weekly["ratings"], team, game["Season"], game["Week"])
        lineup = builder._auto_lineup(team, game["Season"], game["Week"], depth, injuries, weekly["player_values"])
        lineups[side], summaries[side] = builder._finalize_lineup(lineup)
        skill = lineups[side][lineups[side]["Slot"].isin(["QB", "RB1", "WR1", "WR2", "WR3", "TE1"])]
        if skill["Player"].astype(str).str.upper().isin(["", "TBD", "UNKNOWN"]).any():
            raise SourceError(f"The current {team} skill-position depth is incomplete.")
    weather = environment(builder, game)
    weather_adjustment = builder._weather_adjustment(weather["roof"], weather["temperature"], weather["wind"], weather["precipitation"]) if weather["status"] == "available" else 0.0
    reliability, data_confidence, personnel_confidence = builder._reliability(ratings["Away"], ratings["Home"], summaries["Away"], summaries["Home"], game["Week"], False)
    hfa = builder._automatic_home_field_advantage(game["Season"], game["Week"], game["Home Team"], pd.Series(game))
    projection = builder._project_matchup(ratings["Away"], ratings["Home"], summaries["Away"], summaries["Home"],
        {"home_field": hfa["value"], "weather_total_adjustment": weather_adjustment,
         "home_rest_edge": 0.0, "manual_home_margin_adjustment": 0.0, "manual_total_adjustment": 0.0,
         "spread_market_ready": True, "market_home_spread": market.home_spread, "market_total": market.total,
         "home_rest": game.get("Home Rest"), "away_rest": game.get("Away Rest"),
         "neutral_site": builder._is_neutral_schedule_row(game),
         "season": game["Season"], "week": game["Week"], "game_date": game["Date"]})
    seed = builder._simulation_seed(game["Game ID"], game["Away Team"], game["Home Team"], game["Season"], game["Week"])
    simulation = builder._simulate_game(projection, market.home_spread, market.total, reliability, seed)
    selections = {}
    for kind in ("Spread", "Total"):
        home_prob = simulation["home_cover"] if kind == "Spread" else simulation["over"]
        positive = home_prob >= 0.5
        if kind == "Spread" and projection.get("spread_component"):
            positive = projection["margin"] + market.home_spread >= 0
        if kind == "Total" and projection.get("total_component"):
            positive = projection["total"] - market.total >= 0
        probability = home_prob if positive else 1 - home_prob
        if kind == "Spread":
            pick = f"{game['Home Team']} {market.home_spread:+.1f}" if positive else f"{game['Away Team']} {-market.home_spread:+.1f}"
            edge = (projection["margin"] + market.home_spread) * (1 if positive else -1)
            confluence, _ = builder._spread_confluence(positive, edge, ratings["Away"], ratings["Home"], summaries["Away"], summaries["Home"], reliability)
            grade = grade_projection(projection) if projection.get("spread_component") else builder._grade_spread(probability, edge, reliability, confluence)
        else:
            pick = f"{'Over' if positive else 'Under'} {market.total:.1f}"
            edge = (projection["total"] - market.total) * (1 if positive else -1)
            confluence, _ = builder._total_confluence(positive, edge, projection, ratings["Away"], ratings["Home"], None if weather["status"] == "unavailable" else weather_adjustment, reliability)
            grade = total_grade_projection(projection) if projection.get("total_component") else builder._grade_total_direction(pick, probability, edge, reliability, confluence)
        from shared.modeling import expected_value_per_unit
        if probability <= 0.5 or expected_value_per_unit(probability, -110) <= 0:
            grade = f"Non-Edge {kind}"
        selections[kind] = {"Pick": pick, "Probability": probability, "Edge": round(edge, 2), "Grade": grade, "Confluence": confluence}
    label = f"{game['Away Team']} at {game['Home Team']}"
    note = f"{POLICY}; {phase}; ScoresAndOdds game lines, assumed -110 game prices; RotoWire actual prop prices; {weather['source']} ({weather['reason'] or weather['status']}); availability observed, workload conditional."
    version = f"{total_storage_version(storage_version(builder.MODEL_VERSION, projection), projection)}|{POLICY}"
    slate = {"Date": game["Date"], "Season": game["Season"], "Week": game["Week"], "Game ID": game["Game ID"], "Game": label,
        "Away Team": game["Away Team"], "Home Team": game["Home Team"], "Game Time": game["Game Time"],
        "Projected Away": round(projection["away_score"], 1), "Projected Home": round(projection["home_score"], 1),
        "Projected Margin": round(projection["margin"], 1), "Projected Total": round(projection["total"], 1),
        "Market Home Spread": market.home_spread, "Market Total": market.total,
        "Home Spread Odds": -110, "Away Spread Odds": -110, "Total Over Odds": -110, "Total Under Odds": -110,
        "Reliability": reliability, "Data Confidence": data_confidence, "Personnel Confidence": personnel_confidence,
        "Previous Season Weight": ratings["Away"].get("Previous Season Weight", ""), "Current Season Weight": ratings["Away"].get("Current Season Weight", ""),
        "Weather Adjustment": weather_adjustment, "Roof": weather["roof"], "Temperature": weather["temperature"], "Wind": weather["wind"],
        "ML Grade": "No market line", "Model Version": version, "Notes": note}
    slate.update(storage_fields(projection))
    slate.update(total_storage_fields(projection))
    for side in ("Away", "Home"):
        for label_part, field in (("Low", "low"), ("High", "high")):
            slate[f"{side} Score {label_part}"] = round(simulation[f"{side.lower()}_{field}"], 1)
        slate[f"{side} Offensive Absence"] = summaries[side]["offense_absence"]
        slate[f"{side} Defensive Absence"] = summaries[side]["defense_absence"]
    for kind, values in selections.items():
        slate.update({f"{kind} {k}": round(v, 4) if k == "Probability" else v for k, v in values.items()})
    base = builder._build_game_prop_rows(game["Away Team"], game["Home Team"], lineups["Away"], lineups["Home"], weekly["profiles"], weekly["defense_profiles"], ratings["Away"], ratings["Home"], projection, weather_adjustment, market_total=market.total, home_spread=market.home_spread)
    if "_matchup_game_context" in base:
        for context in base["_matchup_game_context"]:
            context["weather"] = weather
    quoted, matched = apply_quotes(base, game, props, now=now)
    evaluated = builder._evaluate_prop_rows(quoted)
    # Keep availability outside the market-grade formula; an unconfirmed player
    # cannot be published merely because a mathematical yardage edge is large.
    evaluated = withhold_unavailable_quotes(evaluated, builder.MIN_GRADED_PROP_PLAY_PROBABILITY)
    p_rows = builder._prop_rows_for_storage(evaluated, game["Date"], game["Season"], game["Week"], game["Game ID"], label, note)
    p_tracker = builder._graded_prop_tracker_rows(evaluated, game["Date"], game["Season"], game["Week"], game["Game ID"], label, note)
    s, t = selections["Spread"], selections["Total"]
    g_tracker = builder._game_tracker_rows(game["Date"], game["Season"], game["Week"], game["Game ID"], label,
        s["Pick"], s["Probability"], -110, 0.5, s["Grade"], s["Confluence"],
        t["Pick"], t["Probability"], -110, 0.5, t["Grade"], t["Confluence"], "", 0.0, -110, "No market line", 0,
        reliability, data_confidence, personnel_confidence, projection["away_score"], projection["home_score"], note)
    l_rows = []
    for side, lineup in lineups.items():
        for row in records(lineup):
            row.update({"Date": game["Date"], "Season": game["Season"], "Week": game["Week"], "Game ID": game["Game ID"], "Team": game[f"{side} Team"]})
            l_rows.append(row)
    for row in [*p_rows, *p_tracker, *l_rows]:
        row.update({"Model Version": f"{builder.MODEL_VERSION}|{POLICY}", "Game Time": game["Game Time"]})
    for row in g_tracker:
        row.update({"Model Version": version, "Game Time": game["Game Time"], **storage_fields(projection), **total_storage_fields(projection)})
    fingerprint = input_identity(game, market, matched, depth, weather, inactives)
    result = clean({"slate": slate, "props": p_rows, "prop_tracker": p_tracker, "game_tracker": g_tracker, "lineups": l_rows,
        "input_hash": fingerprint, "provenance": {"props": {k: props[k] for k in ("source", "source_sha256", "observed_at", "week")},
            "quotes": matched, "depth_observed_at": depth_at, "game_market_observed_at": market.captured.isoformat(),
            "inactives": inactives, "weather": weather, "model_version": builder.MODEL_VERSION,
            "weekly_input_key": weekly.get("input_cache_key"), "weekly_input_observed_at": weekly.get("input_observed_at"),
            "ratings": ratings, "home_field": hfa, "lineup_summaries": summaries, "game_projection": projection,
            **({"schedule_rest":game["Verified Rest"]} if game.get("Verified Rest") else {})}})
    from builders.nfl_research import attach
    return attach(result, weekly["ratings"])
