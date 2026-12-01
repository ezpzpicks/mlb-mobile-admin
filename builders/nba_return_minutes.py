"""Recover only a blocked starter's workload from a checked same-team appearance."""
from datetime import timedelta
import re
from statistics import median
from urllib.parse import urlparse

from builders.nba_injuries import name_key
from builders.nba_live import BASE, checked_box_minutes, fetch_game, normalize_game, source_get
from builders.nba_model import InputError, timestamp


class MissingStarterMinutes(InputError):
    def __init__(self, side, player):
        self.side, self.player = side, player
        super().__init__(f"{player['name']}: a RotoWire starter has no checked minute evidence; review replacement minutes before building.")


def return_weight(evidence, target, side, player, as_of):
    """Replay the unmodified team box with both sources and the original cutoff."""
    game, scheduled = evidence["final"], evidence["scheduled"]
    tid, eid = target[side]["espn_team_id"], player["espn_athlete_id"]
    year = target["season_year"]
    tip = timestamp(game["tipoff"], "prior tipoff")
    cutoff = timestamp(as_of, "return minutes cutoff")
    if (not game["completed"] or game["state"] != "post" or game["status"] != "STATUS_FINAL"
            or game["game_id"] == target["game_id"] or game["season_year"] != year
            or not timedelta(0) < cutoff - tip <= timedelta(days=45)
            or cutoff >= timestamp(target["tipoff"], "target tipoff")
            or tid not in (game["away"]["espn_team_id"], game["home"]["espn_team_id"])
            or any(scheduled[k] != game[k] for k in ("game_id", "tipoff", "season_year", "away", "home", "completed", "status", "period"))):
        raise InputError("Return minutes require the same completed team game and verified schedule.")
    for row, url in ((scheduled, f"teams/{tid}/schedule?season={year}&seasontype=2"),
                     (game, f"summary?event={game['game_id']}")):
        src = row["source"]
        if (src["url"] != BASE + url or not re.fullmatch(r"[a-f0-9]{64}", src.get("source_sha256", ""))
                or not tip < timestamp(src["observed_at"], "return source observation") <= cutoff):
            raise InputError("Return minutes source or observation clock mismatch.")
    box = {"boxscore": {"players": [evidence["team_box"]]}}
    if str(evidence["team_box"]["team"]["id"]) != tid:
        raise InputError("Return evidence belongs to another team.")
    rows = checked_box_minutes(box, game, team_id=tid)[tid]
    matches = [p for p in rows if p["espn_athlete_id"] == eid]
    if matches and name_key(matches[0]["name"]) != name_key(player["name"]):
        raise InputError("Return box athlete ID and current roster name disagree.")
    return matches[0]["minutes"] if matches else 0.0


def fetch_return_evidence(inputs, side, player, clock):
    target = inputs["game"]
    tid, year = target[side]["espn_team_id"], target["season_year"]
    payload, src = source_get(f"teams/{tid}/schedule?season={year}&seasontype=2")
    if str(payload["team"]["id"]) != tid or int(payload["season"]["year"]) != year:
        raise InputError("Return-minute schedule team or season mismatch.")
    cutoff = clock()
    recent = {item["game"]["game_id"] for item in inputs["recent"][side]["games"]}
    games = [normalize_game(event, src) for event in payload["events"]]
    prior = sorted((g for g in games if g["completed"] and g["season_year"] == year
                    and timedelta(0) < cutoff - timestamp(g["tipoff"], "prior tipoff") <= timedelta(days=45)),
                   key=lambda g: g["tipoff"], reverse=True)[:24]
    if len({g["game_id"] for g in prior}) != len(prior):
        raise InputError("Duplicate team schedule event in return-minute evidence.")
    appearances = []
    rejected_recent = {item["game_id"] for item in inputs["recent"][side]["rejected"]}
    for scheduled in prior:
        if scheduled["game_id"] in recent:
            continue  # The original checked sample had no positive minutes for this starter.
        final, raw = fetch_game(scheduled["game_id"])
        boxes = [b for b in raw["boxscore"]["players"] if str(b["team"]["id"]) == tid]
        if len(boxes) != 1:
            raise InputError("Missing or ambiguous returning starter's team box.")
        evidence = {"scheduled": scheduled, "final": final, "team_box": boxes[0]}
        if return_weight(evidence, target, side, player, clock()) > 0:
            if not appearances and scheduled["game_id"] in rejected_recent:
                return evidence
            appearances.append(evidence)
            if len(appearances) == 4:
                break
    if appearances:
        return {**appearances[0], "prior_appearances": appearances[1:]}
    raise MissingStarterMinutes(side, player)

def return_role_weight(proof, target, side, player, as_of):
    sample = [proof, *proof.get("prior_appearances", [])]
    games = [p["final"] for p in sample]
    if (len(sample) > 4 or len({g["game_id"] for g in games}) != len(sample)
            or any(timestamp(b["tipoff"], "older appearance") >= timestamp(a["tipoff"], "newer appearance")
                   for a, b in zip(games, games[1:]))):
        raise InputError("Returning starter needs distinct, newest-first appearances.")
    cutoff = timestamp(as_of, "return role cutoff")
    for p in sample:
        for row in (p["scheduled"], p["final"]):
            if cutoff - timestamp(row["source"]["observed_at"], "return source observation") > timedelta(days=1):
                raise InputError("Refresh the checked return-minute evidence before preparation.")
    minutes = [return_weight(p, target, side, player, as_of) for p in sample]
    if any(value <= 0 for value in minutes):
        raise InputError("Return evidence contains no played minutes for the current starter.")
    return median(minutes)


# Reviewed team-announced limits only. Each record is scoped to the game and
# athlete, with the official source, publication/verification clocks and limit.
# An external projection or unrestricted roster default is never a team limit.
VERIFIED_RETURN_LIMITS = ()


def confirmed_return_limit(game, side, eid, cutoff):
    matching = [r for r in VERIFIED_RETURN_LIMITS if r["game_id"] == game["game_id"]
                and r["athlete_id"] == eid]
    if not matching:
        return None
    if len(matching) != 1:
        raise InputError("Conflicting team-announced return limits.")
    r = matching[0]
    tip = timestamp(game["tipoff"], "current tip")
    received = timestamp(r["verified_at"], "verified limit observation")
    url = urlparse(r["source_url"])
    if (r["team_id"] != game[side]["espn_team_id"] or timestamp(r["tipoff"], "limit tip") != tip
            or url.scheme != "https" or url.hostname not in {"nba.com", "www.nba.com"}
            or not url.path.strip("/") or not r["source_statement"].strip()
            or not 0 < float(r["minutes"]) <= 48 or isinstance(r["minutes"], bool)
            or not cutoff - timedelta(days=1) <= timestamp(r["published_at"], "limit publication") <= received <= cutoff < tip):
        raise InputError("Team-announced return limit is stale or conflicts with this game.")
    return r
