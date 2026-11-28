"""Admit a missing ESPN event to the scheduled builder's in-memory model schedule."""
from collections import defaultdict
import json
from time import monotonic
from urllib.request import urlopen

from shared.ncaaf_schedule_clock import resolve_schedule, utc_clock
from shared.ncaaf_auto_builder import number, pair_key, team_key


def fetch_team_schedule(team_id, season, season_type):
    if not str(team_id).isascii() or not str(team_id).isdigit():
        raise ValueError("invalid_team_id")
    url = (f"https://site.api.espn.com/apis/site/v2/sports/football/college-football/teams/{team_id}/schedule"
           f"?season={season}&seasontype={season_type}")
    with urlopen(url, timeout=5) as response:
        payload = response.read(2_000_001)
        if len(payload) > 2_000_000:
            raise ValueError("oversized_team_schedule")
        return json.loads(payload)


def ordered_teams(comp):
    teams = comp.get("competitors") or []
    if len(teams) != 2 or {t.get("homeAway") for t in teams} != {"away", "home"}:
        raise ValueError("ordered_team_conflict")
    sides = {t["homeAway"]: t["team"] for t in teams
             if str(t.get("id")) == str(t.get("team", {}).get("id"))}
    if len(sides) != 2 or sides["away"]["id"] == sides["home"]["id"]:
        raise ValueError("ordered_team_conflict")
    return tuple((str(sides[side]["id"]), str(sides[side]["location"])) for side in ("away", "home"))


def confirm_team(data, team, event, comp, ordered, clock):
    school = data["team"]
    season, season_type = event["season"]["year"], event["season"]["type"]
    if ((str(school["id"]), school["location"]) != team or data["season"]["year"] != season
            or data["season"]["type"] != season_type):
        raise ValueError("team_season_identity_conflict")
    if str((school.get("groups") or {}).get("parent", {}).get("id")) != "80":
        raise ValueError("unverified_fbs_membership")
    events = data["events"]
    matches = [e for e in events if str(e["id"]) == str(event["id"])]
    if len(matches) != 1 or len(matches[0]["competitions"]) != 1:
        raise ValueError("team_schedule_event_not_unique")
    match = matches[0]
    fixture = match["competitions"][0]
    status = fixture["status"]["type"]
    if (str(fixture["id"]) != str(event["id"]) or ordered_teams(fixture) != ordered
            or utc_clock(match["date"]) != clock or utc_clock(fixture["date"]) != clock
            or fixture.get("timeValid") is not True or match["season"]["year"] != season
            or match["seasonType"]["type"] != season_type or match["week"]["number"] != event["week"]["number"]
            or fixture.get("neutralSite") is not comp["neutralSite"]
            or fixture["venue"].get("fullName") != comp["venue"]["fullName"]
            or (status.get("state"), status.get("name"), status.get("completed")) != ("pre", "STATUS_SCHEDULED", False)):
        raise ValueError("team_schedule_event_conflict")
    # Use the latest played game on this school's schedule, never the previous meeting of the pair.
    previous = []
    for other in events:
        if str(other["id"]) == str(event["id"]):
            continue
        for prior in other["competitions"]:
            if prior["status"]["type"].get("completed") is True:
                start = utc_clock(prior["date"])
                if (not start or prior.get("timeValid") is not True or str(prior["id"]) != str(other["id"])
                        or team not in ordered_teams(prior) or start >= clock):
                    raise ValueError("unverified_previous_kickoff")
                previous.append(start)
    if not previous:
        raise ValueError("missing_previous_kickoff")
    return round(min(30.0, (clock - max(previous)).total_seconds() / 86400), 1)


def new_row(event, get_team, stored):
    comp = event["competitions"][0]
    clock = utc_clock(comp["date"])
    teams = ordered_teams(comp)
    venue = comp["venue"]
    if (type(comp.get("neutralSite")) is not bool or type(comp.get("conferenceCompetition")) is not bool
            or not venue.get("id") or not venue.get("fullName")):
        raise ValueError("unverified_event_venue")
    season, season_type = event["season"]["year"], event["season"]["type"]
    if type(season) is not int or season_type not in (2, 3) or type(event["week"].get("number")) is not int or event["week"]["number"] <= 0:
        raise ValueError("competition_metadata_conflict")
    address = venue.get("address") or {}
    row = {"Game ID":str(event["id"]), "Season":season, "Week":event["week"]["number"],
           "Season Type":{2:"regular", 3:"postseason"}[season_type], "Game Time":clock.isoformat(),
           "Completed":False, "Neutral Site":comp["neutralSite"], "Conference Game":comp["conferenceCompetition"],
           "Venue ID":str(venue["id"]), "Stadium":venue["fullName"],
           "Location":", ".join(v for v in (address.get("city"), address.get("state")) if v),
           "Roof":"Indoor/Dome" if venue.get("indoor") is True else "Outdoor/Unknown"}
    # The schedule importer enriches these static attributes by venue ID. Never copy
    # matchup fields (scores, lines, weather, personnel or rest) from another game.
    venue_rows = [r for r in stored if number(r.get("Season")) == season
                  and str(r.get("Venue ID")) == row["Venue ID"] and r.get("Stadium") == row["Stadium"]]
    for field in ("Latitude", "Longitude", "Elevation", "Capacity"):
        values = {v for r in venue_rows if (v := number(r.get(field))) is not None}
        if len(values) == 1:
            row[field] = values.pop()
    for side, team in zip(("Away", "Home"), teams):
        data = get_team(team[0], season, season_type)
        row[f"{side} Rest"] = confirm_team(data, team, event, comp, teams, clock)
        row[f"{side} Team"] = team[1]
        row[f"{side} Classification"] = "fbs"
    return row


def resolve_builder_schedule(stored, official, day, now, get_team=fetch_team_schedule):
    schedule, issues = resolve_schedule(stored, official, day)
    by_id = defaultdict(list)
    active_pairs = defaultdict(set)
    for event in official:
        event_id = str(event.get("id", ""))
        by_id[event_id].append(event)
        for comp in event.get("competitions", []):
            if comp.get("status", {}).get("type", {}).get("state") == "pre":
                try:
                    active_pairs[tuple(team_key(name) for _, name in ordered_teams(comp))].add(event_id)
                except (KeyError, TypeError, ValueError, AttributeError):
                    continue
    missing_ids = {i["id"] for i in issues if i["category"] == "missing_cached_event_id"}
    ambiguous = {event_id for ids in active_pairs.values() if len(ids) > 1 and ids & missing_ids for event_id in ids}
    if ambiguous:
        for row in schedule:
            if str(row["Game ID"]) in ambiguous:
                issues.append({"category":"ambiguous_event_ids", "id":row["Game ID"], "official_utc":row["Game Time"]})
        schedule = [r for r in schedule if str(r["Game ID"]) not in ambiguous]
    deadline = monotonic() + 35
    def read_team(*args):
        if monotonic() >= deadline:
            raise ValueError("team_schedule_time_budget")
        return get_team(*args)

    for issue in issues:
        if issue["category"] != "missing_cached_event_id":
            continue
        copies = by_id[issue["id"]]
        if utc_clock(issue["official_utc"]) <= now:
            issue["category"] = "already_started"
            continue
        if any(e != copies[0] for e in copies):
            issue["category"] = "conflicting_event_copies"
            continue
        try:
            event = copies[0]
            pair = tuple(team_key(name) for _, name in ordered_teams(event["competitions"][0]))
            if len(active_pairs[pair]) != 1 or any(
                    pair_key(r) == pair and str(r.get("Game Date")) == day for r in stored):
                raise ValueError("ambiguous_event_ids")
            row = new_row(event, read_team, stored)
            # Apply the incumbent exact-ID, ordered teams, date, clock and status checks again.
            confirmed, _ = resolve_schedule([row], [event], day)
            if len(confirmed) != 1:
                raise ValueError("uncorroborated_new_fixture")
        except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
            issue["category"] = "new_fixture_unavailable"
            issue["reason"] = str(exc) if type(exc) is ValueError else type(exc).__name__
            continue
        confirmed[0]["New Verified Fixture"] = True
        schedule.extend(confirmed)
        issue["category"] = "new_fixture_verified"
        issue["source"] = "ESPN dated scoreboard and both team season schedules"
    return schedule, issues
