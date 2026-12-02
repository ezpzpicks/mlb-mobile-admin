from copy import deepcopy
from datetime import timedelta
import unittest
from unittest.mock import patch

from builders import nba_prior_workload as prior
from builders.nba_automation import automated_package, ROTOWIRE_POLICY, ROTOWIRE_VERSIONS
from builders.nba_live import ET
from builders.nba_market import apply_market
from builders.nba_model import InputError
from builders.nba_rotowire import prepare_current_rotowire_package
from builders.nba_tracking import lock_prediction
from nba_market_fixtures import market_rows
from test_nba_live import NOW
from test_nba_return_minutes import sample
from test_nba_rotowire import report_fixture


def stats(stints):
    return {
        "filters": [{"name": "league", "value": "nba"}, {"name": "seasontype", "value": "2"}],
        "categories": [
            {
                "name": "averages",
                "names": ["gamesPlayed", "avgMinutes"],
                "statistics": [
                    {
                        **({"teamId": team} if team else {"displayName": "2025-26 Totals"}),
                        "season": {"year": 2026, "displayName": "2025-26"},
                        "stats": [str(g), str(m)],
                    }
                    for team, g, m in stints
                ],
            }
        ],
    }


def report_pdf(rows):
    # A small original tabular PDF exercises real text and column extraction.
    lines = ["BT /F1 10 Tf"]
    for y, row in enumerate(rows):
        for x, cell in zip((20, 125, 220, 310, 475, 620, 750), row):
            if cell:
                text = cell.replace("(", "\\(").replace(")", "\\)")
                lines.append(f"1 0 0 1 {x} {700-22*y} Tm ({text}) Tj")
    stream = ("\n".join(lines) + "\nET").encode()
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 960 760]/Resources<</Font<</F1 4 0 R>>>>/Contents 5 0 R>>",
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
        b"<</Length " + str(len(stream)).encode() + b">>stream\n" + stream + b"\nendstream",
    ]
    pdf = b"%PDF-1.4\n"
    offsets = []
    for index, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += f"{index} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(pdf)
    return (
        pdf
        + b"xref\n0 6\n0000000000 65535 f \n"
        + b"".join(f"{offset:010} 00000 n \n".encode() for offset in offsets)
        + f"trailer <</Size 6/Root 1 0 R>>\nstartxref\n{xref}\n%%EOF".encode()
    )


class PriorSeasonTests(unittest.TestCase):
    def test_no_appearances_or_wrong_league_season_and_ambiguous_trade(self):
        # IND-CLE: 2024-25 and 2026-27 appearances cannot fill a missed 2025-26.
        rows = stats([])
        for year, label, games, mpg in [(2025, "2024-25", 73, 33.6), (2027, "2026-27", 4, 33)]:
            rows["categories"][0]["statistics"].append(
                {
                    "teamId": "11",
                    "season": {"year": year, "displayName": label},
                    "stats": [str(games), str(mpg)],
                }
            )
        with self.assertRaisesRegex(InputError, "No verified"):
            prior.season_minutes(rows, 2026)
        for bad in [
            stats([("1", 0, 30)]),
            stats([("1", 1, 0)]),
            stats([("1", 20, 30), ("2", 10, 20)]),
            stats([("1", 20, 30), ("2", 10, 20), ("", 30, 30)]),
            stats([("1", 10, 25), ("1", 10, 25)]),
        ]:
            with self.assertRaises(InputError):
                prior.season_minutes(bad, 2026)
        good = stats([("1", 20, 30), ("2", 10, 20), ("", 30, 26.7)])
        self.assertEqual(prior.season_minutes(good, 2026), (30, 26.7))
        good["filters"][1]["value"] = "3"
        with self.assertRaises(InputError):
            prior.season_minutes(good, 2026)

    def test_official_report_exact_game_time_player_team_and_status(self):
        game = {"tipoff": "2026-12-02T00:00:00Z", "away": {"name": "Indiana Pacers"}}
        player = {"name": "Tyrese Haliburton"}
        published = prior._report_clock(prior.REPORTS + "Injury-Report_2026-12-01_06_30PM.pdf")
        rows = [
            ["Injury Report: 12/01/26 06:30 PM"],
            ["GameDate", "GameTime", "Matchup", "Team", "PlayerName", "CurrentStatus", "Reason"],
            ["12/01/2026", "07:00(ET)", "IND@CLE", "Indiana Pacers", "Furphy,Johnny", "Out", "Injury"],
            ["", "", "", "", "Haliburton,Tyrese", "Available", "Hamstring"],
        ]

        def parse(r):
            return prior._clearance_row(report_pdf(r), published, game, "away", player, "IND@CLE")

        self.assertEqual(parse(rows), "Available")
        for row, col, value in [
            (0, 0, "Injury Report: 12/01/26 06:15 PM"),
            (2, 0, "12/02/2026"),
            (2, 1, "07:30(ET)"),
            (2, 2, "CLE@IND"),
            (2, 3, "Cleveland Cavaliers"),
            (3, 4, "Haliburton,Other"),
            (3, 5, "Questionable"),
            (3, 5, "Out"),
            (3, 6, "Minutes restriction"),
        ]:
            bad = deepcopy(rows)
            bad[row][col] = value
            with self.subTest(value=value), self.assertRaises(InputError):
                parse(bad)
        with self.assertRaises(InputError):
            parse(rows + [rows[-1]])
        with self.assertRaisesRegex(InputError, "workload instruction"):
            parse(rows + [["", "", "", "", "", "", "minutes limit"]])

    def test_scheduled_preparation_to_real_lock_and_evidence_replay(self):
        report_fetch = patch(
            "builders.nba_rotowire.current_report", side_effect=InputError("No official report in fixture.")
        )
        report_fetch.start()
        self.addCleanup(report_fetch.stop)
        bundle, inputs, player, sched, summary = sample()
        g = inputs["game"]
        g["tipoff"] = (NOW + timedelta(minutes=30)).isoformat()
        inputs["recent"]["away"]["rejected"] = []
        report = report_fixture(inputs, questionable=False)
        eid = player["espn_athlete_id"]
        evidence = {
            "kind": prior.POLICY,
            "game_id": g["game_id"],
            "tipoff": g["tipoff"],
            "team_id": g["away"]["espn_team_id"],
            "athlete_id": eid,
            "name": player["name"],
            "athlete_uid": "s:40~l:46~a:" + eid,
            "source_name": player["name"],
            "season_year": g["season_year"] - 1,
            "games": 58,
            "mpg": 31.2,
            "stats_url": prior.STATS + eid + "/stats",
            "stats_sha256": "a" * 64,
            "report_sha256": "b" * 64,
            "status": "Available",
            "observed_at": NOW.isoformat(),
            "season_stats": stats([("1", 58, 31.2)]),
            "report_url": prior.REPORTS
            + "Injury-Report_"
            + NOW.astimezone(ET).strftime("%Y-%m-%d_%I_%M%p")
            + ".pdf",
        }

        def build(lineup):
            return prepare_current_rotowire_package(bundle, inputs, lineup, clock=lambda: NOW, scheduled=True)

        with patch("builders.nba_return_minutes.source_get", return_value=sched), patch(
            "builders.nba_return_minutes.fetch_game", return_value=summary
        ), patch("builders.nba_rotowire.fetch_prior_workload", return_value=evidence):
            package = build(report)
            with self.assertRaisesRegex(InputError, "availability conflicts"):
                build(report_fixture(inputs, questionable=True))
        pkg = automated_package(apply_market(package, market_rows(g, NOW), g, NOW), "pregame")
        rec = lock_prediction(
            pkg,
            pkg["automation"]["primary_scenario"],
            g,
            locked_at=NOW,
            roster_reviewed=False,
            minutes_reviewed=False,
            review_note=pkg["automation"]["assumptions"],
            automation_policy=ROTOWIRE_POLICY,
        )
        self.assertEqual(rec["model_version"], ROTOWIRE_VERSIONS["pregame"])
        self.assertFalse(rec["eligible_for_posting"])
        pid = package["live_provenance"]["identity"]["away"][eid]
        for scenario in pkg["scenarios"]:
            ps = scenario["away"]["players"]
            target = next(p for p in ps if p["player_id"] == pid)
            self.assertEqual(target["minutes"], 31.2)
            self.assertEqual(target["minutes_limit"], 48)
            self.assertAlmostEqual(sum(p["minutes"] for p in ps), 240)
            self.assertNotIn("estimated", scenario["name"].lower())
        limit = {
            "athlete_id": eid,
            "team_id": g["away"]["espn_team_id"],
            "game_id": g["game_id"],
            "tipoff": g["tipoff"],
            "minutes": 20,
            "published_at": NOW.isoformat(),
            "verified_at": NOW.isoformat(),
            "source_url": "https://www.nba.com/test-team/announcement",
            "source_statement": "Synthetic 20-minute maximum.",
        }
        with patch("builders.nba_return_minutes.VERIFIED_RETURN_LIMITS", (limit,)):
            capped = automated_package(package, "pregame")
            for scenario in capped["scenarios"]:
                self.assertEqual(
                    next(p["minutes"] for p in scenario["away"]["players"] if p["player_id"] == pid), 20
                )
        with self.assertRaises(InputError):
            automated_package(package, "early")
        for key, value in [
            ("athlete_id", "wrong"),
            ("game_id", "wrong"),
            ("team_id", "wrong"),
            ("season_year", 2025),
            ("mpg", 33),
            ("games", 60),
            ("status", "Questionable"),
            ("report_sha256", "x"),
            ("observed_at", (NOW + timedelta(minutes=1)).isoformat()),
            ("stats_url", "https://example.org"),
        ]:
            p = deepcopy(package)
            p["live_provenance"]["return_evidence"]["away"][eid][key] = value
            with self.subTest(key=key), self.assertRaises(InputError):
                automated_package(p, "pregame")
        # A verified positive game inside the ordinary lookback takes precedence.
        inputs["recent"]["away"]["rejected"] = [{"game_id": "78901", "reason": "opponent box incomplete"}]
        with patch("builders.nba_return_minutes.source_get", return_value=sched), patch(
            "builders.nba_return_minutes.fetch_game", return_value=summary
        ), patch("builders.nba_rotowire.fetch_prior_workload", side_effect=AssertionError):
            self.assertNotIn("kind", build(report)["live_provenance"]["return_evidence"]["away"][eid])
        # If only a historical rotation seed exists, verified clearance also
        # selects actual prior-season MPG. Unlisted peers keep their old seed.
        inputs["recent"]["away"]["games"][0]["players"] = []
        inputs["recent"]["away"]["rejected"] = []

        def listed(raw, published, game, side, roster_player, matchup):
            if roster_player["espn_athlete_id"] != eid:
                raise prior.NoReportEntry("Fixture player not listed")
            return "Available"

        with patch(
            "builders.nba_rotowire.current_report", return_value=(evidence["report_url"], b"test")
        ), patch("builders.nba_rotowire._clearance_row", side_effect=listed), patch(
            "builders.nba_return_minutes.source_get", return_value=sched
        ), patch(
            "builders.nba_return_minutes.fetch_game", return_value=summary
        ), patch(
            "builders.nba_rotowire.fetch_prior_workload", return_value=evidence
        ):
            seeded = automated_package(build(report), "pregame")
        saved = next(
            p for p in seeded["live_provenance"]["minute_audit"]["away"] if p["espn_athlete_id"] == eid
        )
        self.assertEqual(saved["weight"], 31.2)
        self.assertEqual(saved["ordinary_basis"], "Historical prior-team minute seed")
