"""Same-day ESPN fixture identities. Only the cached model's own team metadata may be used."""
from collections import defaultdict
from datetime import datetime, timezone
from urllib.request import urlopen
import json

from shared.ncaaf_auto_builder import ET, number, pair_key, team_key


def utc_clock(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else None
    except (TypeError, ValueError):
        return None


def fetch_scoreboard(day):
    url = ("https://site.api.espn.com/apis/site/v2/sports/football/college-football/scoreboard"
           f"?dates={day.replace('-', '')}&groups=80&limit=200")
    with urlopen(url, timeout=10) as response:
        events = json.load(response)["events"]
    if not isinstance(events, list) or len(events) >= 200:
        raise ValueError("invalid scoreboard")
    return events


def candidate(row):
    clock = utc_clock(row.get("Game Time"))
    return {"id": str(row.get("Game ID", "")), "date": str(row.get("Game Date", "")),
            "utc": clock.isoformat() if clock else None}


def resolve_schedule(stored, events, day):
    """Resolve in memory. A market may never supply the identity, official clock or classifications."""
    by_id = defaultdict(list)
    for row in stored:
        by_id[str(row.get("Game ID", ""))].append(row)
    resolved, issues = [], []
    by_event = defaultdict(list)
    for event in events:
        if not isinstance(event, dict):
            issues.append({"category":"malformed_event", "id":"", "official_utc":None, "candidates":[]})
            continue
        by_event[str(event.get("id", ""))].append(event)
    for event_id, copies in by_event.items():
        saved = by_id.get(event_id, [])
        decisions = []
        for event in copies:
            try:
                comps = event.get("competitions") or []
                if not event_id.isdigit() or len(comps) != 1 or str(comps[0].get("id")) != event_id:
                    decisions.append(("competition_conflict", None))
                    continue
                comp = comps[0]
                teams = comp.get("competitors") or []
                sides = [[r["team"] for r in teams if r.get("homeAway") == role and r.get("team")] for role in ("away", "home")]
                clock = utc_clock(comp.get("date"))
                status = comp.get("status", {}).get("type", {})
                if len(teams) != 2 or any(len(s) != 1 for s in sides):
                    decisions.append(("ordered_team_conflict", None))
                    continue
                team_ids = tuple(str(s[0].get("id") or "") for s in sides)
                if not all(team_ids) or team_ids[0] == team_ids[1]:
                    decisions.append(("ordered_team_conflict", None))
                    continue
                aliases = [{team_key(s[0].get(k)) for k in ("location","shortDisplayName","abbreviation")} - {""} for s in sides]
                metadata = (number(event.get("season", {}).get("year")), number(event.get("week", {}).get("number")),
                            {2:"regular", 3:"postseason"}.get(event.get("season", {}).get("type")))
                if not clock or (comp.get("timeValid", event.get("timeValid")) is not True):
                    category = "missing_verified_kickoff"
                elif event.get("date") and utc_clock(event["date"]) != clock:
                    category = "event_competition_clock_conflict"
                elif clock.astimezone(ET).date().isoformat() != day:
                    category = "different_official_date"
                elif status.get("name") != "STATUS_SCHEDULED" or status.get("state") != "pre" or status.get("completed") is not False:
                    category = "not_scheduled_pregame"
                elif not saved:
                    category = "missing_cached_event_id"
                elif not all(a in aliases[0] and h in aliases[1] for a,h in map(pair_key,saved)):
                    category = "ordered_team_conflict"
                elif not all(metadata) or any((number(r.get("Season")), number(r.get("Week")), str(r.get("Season Type","")).lower()) != metadata for r in saved):
                    category = "competition_metadata_conflict"
                elif any(str(r.get("Completed","")).lower() in {"true","1","yes"} for r in saved):
                    category = "completed_in_cache"
                else:
                    category = "verified"
                decisions.append((category, (clock, team_ids, metadata)))
            except (KeyError, TypeError, ValueError, AttributeError):
                decisions.append(("malformed_event", None))
        verified = [d for d in decisions if d[0] == "verified"]
        if verified:
            decisions = [d for d in decisions if not (d[0] == "missing_verified_kickoff" and d[1]
                         and d[1][1:] == verified[0][1][1:])]
        category, identity = decisions[0]
        if any(decision != decisions[0] for decision in decisions):
            category = "conflicting_event_copies"
        clock = identity[0] if identity else None
        if category == "verified":
            # Time-only duplicates are harmless. Conflicting model metadata is not.
            meta = [{k:v for k,v in row.items() if k not in {"Game Time","Date","Game Date"}} for row in saved]
            if any(m != meta[0] for m in meta):
                category = "conflicting_cached_duplicates"
        if category == "verified":
            if all(candidate(row)["utc"] != clock.isoformat() for row in saved):
                issues.append({"category":"schedule_clock_superseded","id":event_id,"official_utc":clock.isoformat(),
                               "candidates":[candidate(row) for row in saved]})
            resolved.append({**saved[0], "Game Date":day, "Game Time":clock.isoformat(), "Verified Schedule":True})
        else:
            issues.append({"category":category,"id":event_id,"official_utc":clock.isoformat() if clock else None,
                           "candidates":[candidate(r) for r in saved]})
    return resolved, issues
