"""Pregame-only evidence for a cleared starter's previous NBA regular-season MPG."""

import hashlib
import io
import json
import re
from datetime import datetime, timedelta
from urllib.request import Request, urlopen

from builders.nba_injuries import name_key, _team_key
from builders.nba_live import ET
from builders.nba_model import InputError, timestamp

POLICY = "prior-nba-regular-season-mpg-v1"
REPORTS = "https://ak-static.cms.nba.com/referee/injury/"
REPORT_URL = re.compile(re.escape(REPORTS) + r"Injury-Report_(\d{4}-\d\d-\d\d_\d\d_\d\d[AP]M)\.pdf")
STATS = "https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba/athletes/"
MAX_AGE = timedelta(hours=1)


# Completed seasons only. A roster listing, a projected absence or a missing
# ESPN season row cannot establish zero appearances across the entire league.
VERIFIED_MISSED_SEASONS = (
    {
        "athlete_id": "4396993",
        "name": "Tyrese Haliburton",
        "season_year": 2026,
        "games": 0,
        "source_url": "https://www.nba.com/pacers/news/preview-pacers-pelicans-261021",
        "source_statement": "Haliburton missed the entire 2025-26 season",
        "published_at": "2026-10-20T15:20:15Z",
        "reviewed_at": "2026-12-02T00:17:49Z",
    },
)


def _read(url):
    with urlopen(Request(url, headers={"User-Agent": "EZPZ NBA builder"}), timeout=10) as response:
        if response.geturl() != url:
            raise InputError("Unexpected return-workload source redirect.")
        raw = response.read(4_000_001)
    if len(raw) > 4_000_000:
        raise InputError("Return-workload source exceeds its size limit.")
    return raw


def season_minutes(payload, year):
    filters = {f["name"]: f["value"] for f in payload["filters"]}
    if filters.get("league") != "nba" or filters.get("seasontype") != "2":
        raise InputError("Expected NBA regular-season player statistics.")
    (averages,) = [c for c in payload["categories"] if c["name"] == "averages"]
    label = f"{year-1}-{str(year)[-2:]}"
    teams, totals = {}, []
    for row in averages["statistics"]:
        if row["season"]["year"] != year:
            continue
        if row["season"]["displayName"] != label:
            raise InputError("Previous NBA season label disagrees with year.")
        games = int(row["stats"][averages["names"].index("gamesPlayed")])
        mpg = float(row["stats"][averages["names"].index("avgMinutes")])
        if not 1 <= games <= 90 or not 0 < mpg <= 48:
            raise InputError("No usable previous-season appearances or minutes.")
        if row.get("teamId") and str(row["teamId"]).isdigit() and row["teamId"] not in teams:
            teams[row["teamId"]] = (games, mpg)
        elif " ".join(row.get("displayName", "").split()) == label + " Totals" and not row.get("teamId"):
            totals.append((games, mpg))
        else:
            raise InputError("Ambiguous previous-season player statistics.")
    if not teams:
        raise InputError(f"No verified NBA regular-season appearances in {label}.")
    if len(teams) == 1 and not totals:
        return next(iter(teams.values()))
    count = sum(g for g, _ in teams.values())
    if (
        len(totals) != 1
        or totals[0][0] != count
        or abs(sum(g * m for g, m in teams.values()) / count - totals[0][1]) > 0.101
    ):
        raise InputError("Traded-player minutes do not reconcile with league totals.")
    return totals[0]


def select_workload(season, immediate_year, player, as_of):
    """Prefer the immediate year. Cross one year only on positive proof of zero GP."""
    (averages,) = [c for c in season["categories"] if c["name"] == "averages"]
    rows = [r for r in averages["statistics"] if r["season"]["year"] == immediate_year]
    label = f"{immediate_year-1}-{str(immediate_year)[-2:]}"
    league_zero = False
    if rows:
        gp = averages["names"].index("gamesPlayed")
        # Defer positive or malformed season rows to the existing validator.
        if any(str(r["stats"][gp]) != "0" for r in rows):
            games, mpg = season_minutes(season, immediate_year)
            return immediate_year, games, mpg, None
        if any(r["season"]["displayName"] != label for r in rows):
            raise InputError("Zero-appearance season year and label disagree.")
        totals = [r for r in rows if not r.get("teamId")]
        if (
            any(" ".join(r.get("displayName", "").split()) != label + " Totals" for r in totals)
            or len(totals) > 1
        ):
            raise InputError("Unrecognized zero-appearance season total.")
        if any(
            str(r["stats"][averages["names"].index("avgMinutes")]) not in {"0", "0.0", "--", "-"}
            for r in rows
        ):
            raise InputError("Reported minutes conflict with zero games.")
        league_zero = bool(totals)
    if league_zero:
        receipt = {
            "athlete_id": player["espn_athlete_id"],
            "season_year": immediate_year,
            "games": 0,
            "source_url": STATS + player["espn_athlete_id"] + "/stats",
            "source_field": "NBA regular-season Totals.gamesPlayed",
        }
    else:
        cutoff = timestamp(as_of, "historical workload as-of")
        matches = [
            r
            for r in VERIFIED_MISSED_SEASONS
            if r["athlete_id"] == player["espn_athlete_id"]
            and name_key(r["name"]) == name_key(player["name"])
            and r["season_year"] == immediate_year
            and r["games"] == 0
            and timestamp(r["published_at"], "season evidence publication")
            <= timestamp(r["reviewed_at"], "season evidence review")
            <= cutoff
        ]
        if len(matches) != 1:
            raise InputError(
                f"No verified previous-season workload or full-season zero-appearance evidence for {label}."
            )
        receipt = dict(matches[0])
    games, mpg = season_minutes(season, immediate_year - 1)
    return immediate_year - 1, games, mpg, receipt


def _report_clock(url):
    match = REPORT_URL.fullmatch(url)
    if not match:
        raise InputError("Invalid NBA injury report source.")
    return datetime.strptime(match[1], "%Y-%m-%d_%I_%M%p").replace(tzinfo=ET)


class NoReportEntry(InputError):
    """The official report does not establish a returning-player status."""


def current_report(clock):
    urls = {m[0] for m in REPORT_URL.finditer(_read("https://www.nba.com/players/injury-report").decode())}
    now = clock()
    current = [u for u in urls if timedelta(0) <= now - _report_clock(u) <= MAX_AGE]
    if not current:
        raise InputError("No current official NBA injury report.")
    url = max(current, key=_report_clock)
    return url, _read(url)


def _clearance_row(raw, published, game, side, player, matchup):
    import pdfplumber

    tip = timestamp(game["tipoff"], "tip").astimezone(ET)
    expected = (tip.strftime("%m/%d/%Y"), tip.strftime("%I:%M(ET)"), matchup)
    date = time = pair = team = ""
    matches = []
    continuation = False
    columns = None
    headings = ["GameDate", "GameTime", "Matchup", "Team", "PlayerName", "CurrentStatus", "Reason"]
    with pdfplumber.open(io.BytesIO(raw)) as doc:
        for page in doc.pages:
            rows = []
            for word in sorted(page.extract_words(), key=lambda w: (w["top"], w["x0"])):
                if not rows or word["top"] - rows[-1][0]["top"] > 2:
                    rows.append([])
                rows[-1].append(word)
            heading = "InjuryReport:" + published.strftime("%m/%d/%y%I:%M%p")
            if not any(
                "".join(w["text"] for w in sorted(row, key=lambda w: w["x0"])) == heading for row in rows
            ):
                raise InputError("NBA injury report header and publication time disagree.")
            for row in rows:
                words = sorted(row, key=lambda w: w["x0"])
                if [w["text"] for w in words] == headings:
                    columns = [w["x0"] - 2 for w in words]
                    continue
                if columns is None or any("Page" in w["text"] or "Report:" in w["text"] for w in words):
                    continue
                fields = [
                    " ".join(w["text"] for w in words if a <= w["x0"] < b)
                    for a, b in zip(columns, columns[1:] + [page.width])
                ]
                d, t, p, tm, person, status, reason = fields
                if d:
                    date, time, pair, team = d, "", "", ""
                if t:
                    time, pair, team = t, "", ""
                if p:
                    pair, team = p, ""
                if tm:
                    team = tm
                if not any((d, t, p, tm, person, status)):
                    if reason and continuation:
                        matches[-1][1] += " " + reason
                    continue
                continuation = False
                if (
                    (date, time, pair) != expected
                    or _team_key(team) != _team_key(game[side]["name"])
                    or "," not in person
                ):
                    continue
                last, first = person.split(",", 1)
                if name_key(first + last) == name_key(player["name"]):
                    matches.append([status, reason])
                    continuation = True
    if not matches:
        raise NoReportEntry(f"{player['name']}: absent from the exact official game report.")
    if len(matches) != 1 or matches[0][0] != "Available":
        raise InputError(f"{player['name']}: no unique official Available row for this game.")
    if re.search(r"minute|restriction|limit", matches[0][1], re.I):
        raise InputError("Review the workload instruction on the official report.")
    return matches[0][0]


def fetch_prior_workload(game, side, player, matchup, clock, report_document=None):
    eid = player["espn_athlete_id"]
    if not re.fullmatch(r"[1-9]\d*", eid):
        raise InputError("Invalid roster athlete identity.")
    year = game["season_year"] - 1
    stats_url = STATS + eid + "/stats"
    try:
        profile = json.loads(_read(STATS + eid))
        athlete = profile["athlete"]
        if (
            profile["league"]["slug"] != "nba"
            or athlete["id"] != eid
            or athlete["uid"] != "s:40~l:46~a:" + eid
            or name_key(athlete["displayName"]) != name_key(player["name"])
        ):
            raise InputError("ESPN NBA athlete identity does not match the checked current roster.")
        stats = _read(stats_url)
        response = json.loads(stats)
        (category,) = [c for c in response["categories"] if c["name"] == "averages"]
        # Keep the source fields needed to reproduce the statistic without
        # storing unrelated players, career seasons or an entire league report.
        season = {
            "filters": [{"name": f["name"], "value": f["value"]} for f in response["filters"]],
            "categories": [
                {
                    "name": "averages",
                    "names": category["names"],
                    "statistics": [
                        r for r in category["statistics"] if r["season"]["year"] in (year - 1, year)
                    ],
                }
            ],
        }
        year, games, mpg, skipped = select_workload(season, year, player, clock())
        if not skipped:
            season["categories"][0]["statistics"] = [
                r for r in season["categories"][0]["statistics"] if r["season"]["year"] == year
            ]
        url, raw = report_document or current_report(clock)
        status = _clearance_row(raw, _report_clock(url), game, side, player, matchup)
    except InputError:
        raise
    except Exception as exc:
        raise InputError(
            f"Could not verify previous-season workload and official availability ({type(exc).__name__})."
        ) from None
    return {
        "kind": POLICY,
        "game_id": game["game_id"],
        "tipoff": game["tipoff"],
        "team_id": game[side]["espn_team_id"],
        "athlete_id": eid,
        "name": player["name"],
        "season_year": year,
        "games": games,
        "mpg": mpg,
        "athlete_uid": athlete["uid"],
        "source_name": athlete["displayName"],
        "season_stats": season,
        **({"zero_appearance_season": skipped} if skipped else {}),
        "status": status,
        "observed_at": clock().isoformat(),
        "stats_url": stats_url,
        "report_url": url,
        "stats_sha256": hashlib.sha256(stats).hexdigest(),
        "report_sha256": hashlib.sha256(raw).hexdigest(),
    }


def prior_weight(proof, game, side, player, as_of):
    cutoff = timestamp(as_of, "prior-workload cutoff")
    observed = timestamp(proof["observed_at"], "prior-workload observation")
    if (
        proof["kind"] != POLICY
        or proof["game_id"] != game["game_id"]
        or proof["tipoff"] != game["tipoff"]
        or proof["team_id"] != game[side]["espn_team_id"]
        or proof["athlete_id"] != player["espn_athlete_id"]
        or proof["name"] != player["name"]
        or name_key(proof["source_name"]) != name_key(player["name"])
        or proof["athlete_uid"] != "s:40~l:46~a:" + player["espn_athlete_id"]
        or proof["status"] != "Available"
        or proof["stats_url"] != STATS + player["espn_athlete_id"] + "/stats"
        or not cutoff - MAX_AGE
        <= _report_clock(proof["report_url"])
        <= observed
        <= cutoff
        < timestamp(game["tipoff"], "tipoff")
        or not all(re.fullmatch(r"[0-9a-f]{64}", proof[k]) for k in ("stats_sha256", "report_sha256"))
        or type(proof["games"]) is not int
        or not 1 <= proof["games"] <= 90
        or type(proof["mpg"]) not in (int, float)
        or not 0 < proof["mpg"] <= 48
    ):
        raise InputError("Previous-season workload provenance, clearance or identity mismatch.")
    year, games, mpg, skipped = select_workload(
        proof["season_stats"], game["season_year"] - 1, player, observed
    )
    if year != proof["season_year"] or skipped != proof.get("zero_appearance_season"):
        raise InputError("Saved workload season or zero-appearance evidence disagrees with the source.")
    if (games, mpg) != (proof["games"], proof["mpg"]):
        raise InputError("Saved MPG or appearances differ from ESPN season statistics.")
    return mpg
