"""Bounded game-specific recovery handoff for scheduled builders.

The normal builder remains the only source of valid forecasts. The dispatcher
runs fresh, exact-game attempts after the first pass, not a second slate build.
No credentials, raw payloads, or guesses are written to the incident spool.
"""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import json
import os
import re

SPOOL = "EZPZ_GAME_RECOVERY_SPOOL"
RETRY = "EZPZ_GAME_RECOVERY_ATTEMPT"
VALID_ID = re.compile(r"^(?:[0-9]{1,20}|20[0-9]{2}_[0-9]{2}_[A-Z]{2,4}_[A-Z]{2,4})$")
HARD = {"game_failed", "schedule_fixture_rejected", "schedule_fixture_unresolved",
        "forecast_history_rejected", "matchup_grade_unavailable", "spread_grade_unavailable",
        "recovery_target_unavailable"}
WAITING = {"waiting_for_market", "pending_market"}
SUCCESS = {"built", "evaluated", "already_saved", "late_inputs_unchanged"}
SCHEDULE_ISSUES = {"ambiguous_event_ids", "market_kickoff_conflict", "unverified_schedule_identity",
                   "conflicting_cached_duplicates", "malformed_event", "duplicate_event_id",
                   "conflicting_event_copies", "ordered_team_conflict", "missing_cached_event_id",
                   "competition_metadata_conflict", "missing_verified_kickoff", "event_competition_clock_conflict"}


def valid_id(value):
    return str(value or "") if VALID_ID.fullmatch(str(value or "")) else ""


def selected(args, *ids):
    targets = getattr(args, "game_id", None)
    return not targets or any(valid_id(i) in targets for i in ids if valid_id(i))


def add_argument(parser):
    def parse(value):
        if not valid_id(value):
            raise ValueError("Invalid exact game ID")
        return value
    parser.add_argument("--game-id", action="append", type=parse,
                        help="Restrict forecast recovery to exact game ID(s); no other game is built.")


def utc(value):
    try:
        d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return d.astimezone(timezone.utc) if d.tzinfo else None
    except (TypeError, ValueError):
        return None


def classify(event, reason):
    text = reason.lower()
    if event in WAITING or any(x in text for x in ("market", "quote", "split", "line unavailable")):
        return "market"
    if "schedule" in event or any(x in text for x in ("identity", "duplicate", "kickoff", "schedule")):
        return "schedule"
    if any(x in text for x in ("lineup", "injur", "inactive", "roster", "depth", "player")):
        return "availability"
    if any(x in text for x in ("weather", "venue", "stadium", "forecast weather")):
        return "venue_weather"
    if any(x in text for x in ("histor", "rating", "box", "prior")):
        return "model_inputs"
    if any(x in text for x in ("timeout", "timed out", "503", "429", "connection")):
        return "transport"
    if any(x in text for x in ("database", "transaction", "storage", "save")):
        return "storage"
    return "unknown"


def capture(sport, event, details):
    path = os.getenv(SPOOL)
    if not path:
        return
    try:
        gid = valid_id(details.get("game_id") or details.get("event_id") or details.get("id"))
        if not gid:
            return
        now = datetime.now(timezone.utc)
        tip = utc(details.get("tipoff") or details.get("kickoff") or details.get("utc") or details.get("official_utc"))
        retry = os.getenv(RETRY) == "1"
        reason = str(details.get("reason") or details.get("error") or details.get("category") or event)
        hard = event in HARD or (event in {"skipped", "schedule_resolution"} and
                                  (details.get("category") in SCHEDULE_ISSUES or
                                   ("duplicate" in reason.lower() or "malformed espn" in reason.lower())))
        # Missing early-market data is expected. Investigate immediately when
        # a genuine near-pregame market is still unavailable.
        waiting = event in WAITING and tip is not None and 0 < (tip-now).total_seconds() <= 5400
        if not (hard or waiting or event in SUCCESS):
            return
        status = ("saved" if ((event == "already_saved" and not details.get("reason") == "existing personnel snapshot") or
                     (event in SUCCESS and details.get("saved") is True))
                  else "blocked" if hard or waiting else "unverified")
        # Some independent model grades can be deferred even when projection
        # saves. Such partial failures remain open; don't mark them repaired
        # just because the projection subsequently saved.
        row = {"sport": sport, "game_id": gid, "event": event,
               "category": classify(event, reason), "status": status,
               "observed_at": now.isoformat(), "tipoff": tip.isoformat() if tip else None,
               "slate_date": (tip or now).astimezone(ZoneInfo("America/New_York")).date().isoformat(),
               "phase": str(details.get("phase") or ""),
               "alias": valid_id(details.get("event_id")),
               "attempt": "retry" if retry else "initial",
               "hard": hard,
               "near_tip": bool(tip and 0 < (tip-now).total_seconds() <= 1800)}
        # Single child per invocation; one JSON line per exact event.
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, separators=(",", ":"))+"\n")
        if status == "blocked":
            print(json.dumps({**row, "failure_event": event, "event": "game_recovery_detected"}), flush=True)
    except (OSError, ValueError, TypeError):
        # Diagnostics must not break a healthy game or mask the builder's
        # original event/exit status.
        print(json.dumps({"event":"game_recovery_spool_unavailable","sport":sport}), flush=True)


def read_spool(path):
    try:
        with open(path, encoding="utf-8") as f:
            return [v for line in f if (v := _row(line)) is not None]
    except OSError:
        return []


def _row(line):
    try:
        value = json.loads(line)
        return value if isinstance(value, dict) and valid_id(value.get("game_id")) else None
    except (ValueError, TypeError):
        return None


def unresolved(rows, attempt):
    """Group once by exact sport/game; never let a forecast save hide a grade failure."""
    groups = {}
    for row in rows:
        if row.get("attempt") == attempt:
            groups.setdefault((row["sport"], row["game_id"]), []).append(row)
    result = {}
    for key, events in groups.items():
        failures = [v for v in events if v["status"] == "blocked"]
        if failures:
            result[key] = failures
    return result


def probe_exact(row):
    """Read-only first diagnostic, never accepts an alternate game or grades it.

    Query ESPN's exact summary, not the full slate; source clocks/market
    presence are witnesses for investigation, not substitute model inputs.
    """
    from urllib.request import Request, urlopen
    paths={"NBA":"basketball/nba","NCAAM":"basketball/mens-college-basketball",
           "NFL":"football/nfl","NCAAF":"football/college-football"}
    sport=row["sport"]
    gid=next((v for v in (row.get("alias"),row["game_id"]) if re.fullmatch(r"\d{9}",v or "")), "")
    if not gid or sport not in paths:
        return {"diagnostic_state":"exact_provider_id_unavailable"}
    try:
        url=f"https://site.api.espn.com/apis/site/v2/sports/{paths[sport]}/summary?event={gid}"
        with urlopen(Request(url, headers={"Accept":"application/json","User-Agent":"EZPZPicks/1.0"}), timeout=4) as response:
            raw=response.read(2_000_001)
        if len(raw)>2_000_000:
            return {"diagnostic_state":"response_too_large"}
        data=json.loads(raw)
        header=data.get("header",{})
        comps=header.get("competitions",[])
        if str(header.get("id"))!=gid or len(comps)!=1:
            return {"diagnostic_state":"identity_unverified"}
        comp=comps[0]
        if str(comp.get("id"))!=gid:
            return {"diagnostic_state":"identity_unverified"}
        tips=utc(comp.get("date"))
        teams=comp.get("competitors",[])
        ordered={t.get("homeAway"):str(t.get("team",{}).get("id") or "") for t in teams}
        if not tips or len(teams)!=2 or set(ordered)!={"away","home"} or not all(ordered.values()) or ordered["away"]==ordered["home"]:
            return {"diagnostic_state":"identity_unverified"}
        expected=utc(row.get("tipoff"))
        if expected and expected!=tips:
            return {"diagnostic_state":"source_clock_conflict","provider_tipoff":tips.isoformat()}
        status=comp.get("status",{}).get("type",{})
        pregame=status.get("state")=="pre" and status.get("name")=="STATUS_SCHEDULED" and status.get("completed") is False and tips>datetime.now(timezone.utc)
        return {"diagnostic_state":"exact_pregame_witness" if pregame else "not_verified_pregame",
                "provider_tipoff":tips.isoformat(),"provider_status":str(status.get("name") or ""),
                "ordered_team_ids":ordered,"scoreboard_quote_present":bool(data.get("pickcenter"))}
    except (OSError,ValueError,TypeError,KeyError,AttributeError) as exc:
        return {"diagnostic_state":"source_unavailable","error_type":type(exc).__name__}


def investigate_spool(path, stop, *, max_games=6, poll_seconds=0.5):
    """Observe failures while original children are still running.

    One read-only diagnostic worker; no additional model execution or DB write.
    Never waits in the first-pass builder's game loop.
    """
    seen=set()
    while True:
        for key, events in unresolved(read_spool(path),"initial").items():
            if key in seen or len(seen)>=max_games:
                continue
            seen.add(key)
            first=events[0]
            print(json.dumps({"event":"game_investigation_started","sport":key[0],"game_id":key[1],
                              "category":first["category"],"slate_date":first["slate_date"]}),flush=True)
            try:
                diagnostic=probe_exact(first)
            except Exception as exc:
                diagnostic={"diagnostic_state":"probe_unavailable","error_type":type(exc).__name__}
            print(json.dumps({"event":"game_investigation_finished","sport":key[0],"game_id":key[1],
                              "category":first["category"],**diagnostic}),flush=True)
        if stop.wait(poll_seconds):
            break
