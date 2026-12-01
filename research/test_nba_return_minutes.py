from copy import deepcopy
from datetime import timedelta
import unittest
from unittest.mock import patch

from builders.nba_automation import automated_package, CONDITIONAL_EARLY_VERSION, ROTOWIRE_VERSIONS
from builders.nba_live import BASE, checked_box_minutes, normalize_game
from builders.nba_model import InputError
from builders.nba_rotowire import (prepare_current_rotowire_package, prepare_rotowire_package,
                                   validate_rotowire_package)
from builders.nba_return_minutes import fetch_return_evidence, return_weight
from test_nba_live import NOW, box_fixture, event_fixture, source
from test_nba_rotowire import inputs_fixture, report_fixture


def sample():
    bundle, inputs, _ = inputs_fixture()
    player = inputs["rosters"]["away"]["players"][0]
    event = event_fixture(final=True, now=NOW - timedelta(days=2))
    event["id"] = event["competitions"][0]["id"] = "78901"
    for team in event["competitions"][0]["competitors"]:
        team["team"]["displayName"] = inputs["game"][team["homeAway"]]["name"]
    year = inputs["game"]["season_year"]
    schedule_src = {**source(), "url": BASE + f"teams/1/schedule?season={year}&seasontype=2"}
    final = normalize_game(event, {**source(), "url": BASE + "summary?event=78901"})
    raw = box_fixture(event)
    box, opponent = raw["boxscore"]["players"]
    box["statistics"][0]["athletes"][0]["athlete"] = {"id": player["espn_athlete_id"], "displayName": player["name"]}
    opponent["statistics"][0]["athletes"][1]["stats"][0] = "--"
    # The ten-game rotation has only a DNP for this player, so a prior seed cannot override it.
    inputs["recent"]["away"]["games"] = [{"game": {**final, "game_id": "78800"},
        "players": [{"espn_athlete_id": player["espn_athlete_id"], "minutes": 0.0}]}]
    inputs["recent"]["away"]["rejected"] = [{"game_id": final["game_id"], "reason": "unparseable minutes"}]
    sched = {"team": {"id": "1"}, "season": {"year": year}, "events": [event]}
    return bundle, inputs, player, (sched, schedule_src), (final, raw)


class ReturnMinutesTests(unittest.TestCase):
    def test_current_entry_recovers_only_starter_and_lock_replays_without_reads(self):
        bundle, inputs, player, sched, summary = sample()
        report = report_fixture(inputs)
        with self.assertRaises(InputError):
            checked_box_minutes(summary[1], summary[0])
        with patch("builders.nba_return_minutes.source_get", return_value=sched), \
             patch("builders.nba_return_minutes.fetch_game", return_value=summary) as read:
            pkg = prepare_current_rotowire_package(bundle, inputs, report, clock=lambda: NOW)
            read.assert_called_once_with("78901")
        auto = automated_package(pkg, "early")
        affected = [p for p in pkg["live_provenance"]["minute_audit"]["away"] if "ordinary_weight" in p]
        self.assertEqual([(p["name"], p["weight"]) for p in affected], [(player["name"], 48)])
        for side in ("away", "home"):
            self.assertAlmostEqual(sum(p["minutes"] for p in auto["scenarios"][0][side]["players"]), 240)
        affected[0]["weight"] = 47
        with self.assertRaisesRegex(InputError, "changed"):
            validate_rotowire_package(pkg, as_of=NOW)

    def test_positive_rotation_is_identical_and_does_not_fetch_history(self):
        bundle, inputs, _ = inputs_fixture()
        report = report_fixture(inputs)
        with patch("builders.nba_return_minutes.source_get", side_effect=AssertionError):
            self.assertEqual(prepare_rotowire_package(bundle, inputs, report, as_of=NOW),
                             prepare_current_rotowire_package(bundle, inputs, report, clock=lambda: NOW))

    def test_prior_injury_listed_role_is_reviewable_but_not_an_automatic_clearance(self):
        bundle, inputs, _, sched, summary = sample()
        inputs["recent"]["away"]["rejected"] = []
        with patch("builders.nba_return_minutes.source_get", return_value=sched), \
             patch("builders.nba_return_minutes.fetch_game", return_value=summary):
            pkg = prepare_current_rotowire_package(bundle, inputs, report_fixture(inputs), clock=lambda: NOW)
        with self.assertRaisesRegex(InputError, "review today's workload"):
            automated_package(pkg, "early")

    def test_conditional_early_with_multiple_checked_appearances_and_cap_precedence(self):
        bundle, inputs, player, sched, summary = sample()
        inputs["recent"]["away"]["rejected"] = []
        with patch("builders.nba_return_minutes.source_get", return_value=sched), \
             patch("builders.nba_return_minutes.fetch_game", return_value=summary):
            proof = fetch_return_evidence(inputs, "away", player, lambda: NOW)
        past = deepcopy(proof)
        past.pop("prior_appearances")
        for game in [past["scheduled"], past["final"]]:
            game["game_id"] = "77899"
            game["tipoff"] = (NOW-timedelta(days=5)).isoformat()
        past["final"]["source"]["url"] = BASE + "summary?event=77899"
        proof["prior_appearances"] = [past]
        eid = player["espn_athlete_id"]
        inputs["return_evidence"] = {"away": {eid: proof}}
        pkg = prepare_rotowire_package(bundle, inputs, report_fixture(inputs), as_of=NOW)
        a = automated_package(pkg, "early")
        self.assertEqual(a["automation"]["tracking_version"], CONDITIONAL_EARLY_VERSION)
        self.assertIn("modeled minutes if active", a["automation"]["primary_scenario"])
        self.assertEqual(a, automated_package(a, "early"))
        self.assertTrue(any("OUT" in s["name"] and s is not a["scenarios"][0] for s in a["scenarios"]))
        with self.assertRaisesRegex(InputError, "near-tip"):
            automated_package(pkg, "pregame")
        for sc in a["scenarios"]:
            for side in ("away","home"):
                self.assertAlmostEqual(sum(p["minutes"] for p in sc[side]["players"]), 240)
        cap = {"athlete_id":eid, "team_id":"1","game_id":inputs["game"]["game_id"],
               "tipoff":inputs["game"]["tipoff"],"minutes":20,"published_at":NOW.isoformat(),
               "verified_at":NOW.isoformat(),"source_url":"https://www.nba.com/test-team/news/test",
               "source_statement":"Synthetic coach-confirmed 20-minute maximum."}
        pid = next(p["player_id"] for p in pkg["live_provenance"]["minute_audit"]["away"] if p["espn_athlete_id"] == eid)
        with patch("builders.nba_return_minutes.VERIFIED_RETURN_LIMITS", (cap,)):
            for phase in ("early","pregame"):
                checked = automated_package(pkg, phase)
                self.assertEqual(checked["automation"]["tracking_version"],ROTOWIRE_VERSIONS[phase])
                self.assertEqual(checked["automation"]["verified_return_limits"], [cap])
                for sc in checked["scenarios"]:
                    self.assertLessEqual(next(p["minutes"] for p in sc["away"]["players"] if p["player_id"] == pid),20)
            for key, wrong in [("team_id","9"),("verified_at",(NOW+timedelta(minutes=3)).isoformat()),
                               ("published_at",(NOW-timedelta(days=2)).isoformat()),("source_url","https://example.org/estimated")]:
                with self.subTest(key=key), patch.dict(cap,{key:wrong}), self.assertRaises(InputError):
                    automated_package(pkg,"pregame")
        proof["prior_appearances"] = [deepcopy(proof["prior_appearances"][0])]*2
        with self.assertRaisesRegex(InputError,"distinct"):
            prepare_rotowire_package(bundle,inputs,report_fixture(inputs),as_of=NOW)

    def test_dnp_unknown_box_wrong_team_identity_or_clock_do_not_supply_minutes(self):
        _, inputs, player, sched, summary = sample()
        with patch("builders.nba_return_minutes.source_get", return_value=sched), \
             patch("builders.nba_return_minutes.fetch_game", return_value=summary):
            proof = fetch_return_evidence(inputs, "away", player, lambda: NOW)
        for problem in ("team", "name", "unresolved", "tip", "clock", "bad-box", "dnp"):
            p, who = deepcopy(proof), deepcopy(player)
            athletes = p["team_box"]["statistics"][0]["athletes"]
            if problem == "team": p["team_box"]["team"]["id"] = "3"
            if problem == "name": who["name"] += " other"
            if problem == "unresolved": who["espn_athlete_id"] = "123456789"
            if problem == "tip": p["scheduled"]["tipoff"] = inputs["game"]["tipoff"]
            if problem == "clock": p["final"]["source"]["observed_at"] = (NOW + timedelta(seconds=1)).isoformat()
            if problem == "bad-box": athletes[1]["stats"][0] = "--"
            if problem == "dnp":
                athletes[0]["athlete"]["id"] = "1234567"
                athletes.append({"athlete": {"id": who["espn_athlete_id"], "displayName": who["name"]},
                                 "didNotPlay": True, "stats": []})
            with self.subTest(problem=problem):
                if problem in ("dnp", "unresolved"):
                    self.assertEqual(return_weight(p, inputs["game"], "away", who, NOW), 0)
                else:
                    with self.assertRaises((KeyError, InputError)):
                        return_weight(p, inputs["game"], "away", who, NOW)

    def test_changed_roster_or_out_starter_stays_blocked(self):
        for problem in ("roster", "out"):
            bundle, inputs, _, _, _ = sample()
            report = report_fixture(inputs)
            if problem == "roster":
                inputs["rosters"]["away"]["players"][0]["name"] = "Another Player"
            else:
                report["games"][0]["away"]["players"][0]["status"] = "OUT"
            with self.subTest(problem=problem), patch("builders.nba_return_minutes.source_get", side_effect=AssertionError):
                with self.assertRaises(InputError):
                    prepare_current_rotowire_package(bundle, inputs, report, clock=lambda: NOW)
