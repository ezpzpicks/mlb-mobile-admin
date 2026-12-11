from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

import requests

from builders import nba_rolling_availability as availability, nba_rolling_writer as writer
from builders.nba_live import digest
from builders.nba_model import InputError
from builders.nba_rolling import VERSION, team_id
from builders.nba_rolling_inputs import read_bytes


NOW = datetime(2026, 12, 9, 2, 7, tzinfo=timezone.utc)
STAMP = NOW.astimezone(availability.ET).replace(minute=0)
INDEX = "https://www.nba.com/players/injury-report"
URL = availability.PDF_BASE + "Injury-Report_2026-12-08_09_00PM.pdf"
PDF_BYTES = b"%PDF-1.7 synthetic timing fixture"
AWAY, HOME = "San Antonio Spurs", "Memphis Grizzlies"
GAME = {"game_id": "401937080", "tipoff": "2026-12-09T02:30:00+00:00", "season_year": 2027,
        "status": "STATUS_SCHEDULED", "state": "pre", "time_valid": True, "completed": False,
        "away": {"name": AWAY, "espn_team_id": "24"}, "home": {"name": HOME, "espn_team_id": "29"}}


def page(number, count, rows, header="12/08/26 09:00 PM"):
    """Positioned words, including an early continuation row and a page footer."""
    width = 800
    title = f"Injury Report: {header}"
    footer = f"Page{number}of{count}"
    words = [{"x0": 280, "top": 45, "text": title}, {"x0": 375, "top": 538, "text": footer}]
    for top, cells in rows:
        words.extend({"x0": x * width, "top": top, "text": cell}
                     for x, cell in zip((.03, .143, .239, .315, .506, .697, .792), cells) if cell)
    return SimpleNamespace(width=width, extract_text=lambda: f"{title}\n{footer}", extract_words=lambda: words)


def pages(*, day="12/08/2026", header="12/08/26 09:00 PM", matchup="SAS@MEM", player_status="Available"):
    return [
        page(1, 2, [(107.7, ("GameDate", "GameTime", "Matchup", "Team", "PlayerName", "CurrentStatus", "Reason")),
                    (128.9, (day, "09:30 (ET)", matchup, AWAY, "Lead, Avery", "Out", "Fixture")),
                    (215.0, ("", "", "", HOME, "Guard, Jordan", "Available", "Fixture"))], header),
        page(2, 2, [(89.6, ("", "", "", "", "Wing, Taylor", "Out", "")),
                    (118.7, ("", "", "", "", "Guard, Jordan", player_status, ""))], header),
    ]


def pdf_pages(content):
    context = MagicMock()
    context.__enter__.return_value = SimpleNamespace(pages=content)
    return patch.object(availability.pdfplumber, "open", return_value=context)


def http_response(url, status=200, content_type="application/pdf", body=PDF_BYTES):
    response = requests.Response()
    response.url = url
    response.status_code = status
    response.headers["Content-Type"] = content_type
    response._content = body
    response._content_consumed = True
    return response


def read_fixture(content=None, clock=NOW, games=None):
    with pdf_pages(content if content is not None else pages()), patch.object(
        availability, "read_published_pdf", return_value=PDF_BYTES
    ):
        return availability.official_report(clock, games)


class OfficialReportTests(unittest.TestCase):
    def test_rejected_index_and_public_pdf_at_newest_elapsed_eastern_slot(self):
        def get(url, **kwargs):
            return http_response(url, 403 if url == INDEX else 200)

        with patch.object(requests, "get", side_effect=get) as fetch, pdf_pages(pages()):
            with self.assertRaisesRegex(requests.HTTPError, "403.*nba.com/players/injury-report"):
                read_bytes(INDEX, 6_000_000)
            fetch.reset_mock()
            report = availability.official_report(NOW)
            fetch.assert_called_once_with(URL, timeout=(4, 8), stream=True, allow_redirects=False)
        self.assertEqual(report["at"], STAMP)
        self.assertEqual(report["url"], URL)
        self.assertEqual(report["sha256"], sha256(PDF_BYTES).hexdigest())
        self.assertEqual(availability.game_report(GAME, report)[HOME]["players"],
                         {"jordanguard": "Available", "taylorwing": "Out"})

    def test_newest_slot_changes_at_its_cutoff(self):
        future = STAMP + timedelta(minutes=15)
        with pdf_pages(pages(header="12/08/26 09:15 PM")), patch.object(
            availability, "read_published_pdf", return_value=PDF_BYTES
        ) as fetch:
            with self.assertRaisesRegex(InputError, "timestamp"):
                availability.official_report(future - timedelta(seconds=1))
            fetch.assert_called_once_with(URL)
            fetch.reset_mock()
            self.assertEqual(availability.official_report(future)["at"], future)
            fetch.assert_called_once_with(URL.replace("09_00PM", "09_15PM"))

    def test_missing_or_rejected_latest_slot_does_not_try_other_urls(self):
        for status in (403, 404, 503):
            with self.subTest(status=status), patch.object(requests, "get", return_value=http_response(URL, status)) as fetch:
                with self.assertRaises(requests.HTTPError):
                    availability.official_report(NOW)
                fetch.assert_called_once_with(URL, timeout=(4, 8), stream=True, allow_redirects=False)

    def test_redirect_wrong_origin_empty_and_oversize_bodies_are_rejected(self):
        for response in (http_response(URL, 302), http_response(URL.replace("ak-static.cms", "www")),
                         http_response(URL, content_type="text/html"), http_response(URL, body=b""),
                         http_response(URL, body=PDF_BYTES + bytes(availability.PDF_MAX_BYTES))):
            with self.subTest(status=response.status_code, url=response.url), patch.object(requests, "get", return_value=response):
                with self.assertRaises(InputError):
                    availability.official_report(NOW)

    def test_stale_wrong_day_empty_and_incomplete_documents_are_rejected(self):
        cases = [(pages(header="12/08/26 07:15 PM"), "timestamp"),
                 (pages(header="12/07/26 09:00 PM"), "timestamp"),
                 (pages(day="12/09/2026"), "no player rows"),
                 ([page(1, 1, [])], "no player rows"), (pages()[:1], "missing or unordered"),
                 (pages()[::-1], "missing or unordered"),
                 (pages()[:1] + pages(header="12/08/26 08:45 PM")[1:], "timestamp")]
        for content, error in cases:
            with self.subTest(error=error), self.assertRaisesRegex(InputError, error):
                read_fixture(content)

    def test_games_require_exact_ordered_teams_season_date_time_and_complete_statuses(self):
        report = read_fixture()
        mismatches = [{"away": GAME["home"], "home": GAME["away"]}, {"season_year": 2026},
                      {"tipoff": "2026-12-09T02:35:00+00:00"}, {"tipoff": "2026-12-10T02:30:00+00:00"},
                      {"tipoff": "2026-12-08T14:30:00+00:00"}]
        for mismatch in mismatches:
            with self.subTest(mismatch=mismatch):
                self.assertIsNone(availability.game_report({**GAME, **mismatch}, report))
        rep = read_fixture(pages(matchup="MEM@SAS"))
        self.assertIsNone(availability.game_report(GAME, rep))
        for status in ("Out", "Unknown", "NOT YET SUBMITTED"):
            self.assertIsNone(availability.game_report(GAME, read_fixture(pages(player_status=status))))


DETROIT, PHILADELPHIA = "Detroit Pistons", "Philadelphia 76ers"
GROUPED_GAME = {**GAME, "game_id": "401938680",
                "away": {"name": DETROIT, "espn_team_id": "8"},
                "home": {"name": PHILADELPHIA, "espn_team_id": "20"}}
GROUP_START = ("", "", "DET@PHI", DETROIT, "Pivot, Alex", "Out", "Fixture")
GROUP_HOME = ("", "", "", PHILADELPHIA, "Wing, Sky", "Questionable", "Fixture")


def grouped_pages(start=GROUP_START, home=GROUP_HOME, trailing=()):
    return [pages()[0], page(2, 2, [(89.6, start),
                                  (118.7, ("", "", "", "", "Guard, Rowan", "Available", "Fixture")),
                                  (150.0, home), *trailing])]


class GroupedReportTests(unittest.TestCase):
    def test_grouped_matchup_on_new_page_uses_own_teams_and_players(self):
        report = read_fixture(grouped_pages(), games=[GAME, GROUPED_GAME])
        self.assertEqual(set(report["games"]), {("SAS@MEM", "09:30"), ("DET@PHI", "09:30")})
        self.assertEqual(availability.game_report(GAME, report)[HOME]["players"], {"jordanguard": "Available"})
        listed = availability.game_report(GROUPED_GAME, report)
        self.assertEqual(listed[DETROIT]["players"], {"alexpivot": "Out", "rowanguard": "Available"})
        self.assertEqual(listed[PHILADELPHIA]["players"], {"skywing": "Questionable"})
        self.assertIsNone(availability.game_report({**GROUPED_GAME, "game_id": "1"}, report))

    def test_grouped_matchup_requires_same_exact_scheduled_instant(self):
        with self.assertRaisesRegex(InputError, "grouped time"):
            read_fixture(grouped_pages())
        for tip in ("2026-12-09T02:35:00+00:00", "2026-12-08T14:30:00+00:00"):
            with self.subTest(tip=tip), self.assertRaisesRegex(InputError, "grouped time"):
                read_fixture(grouped_pages(), games=[GAME, {**GROUPED_GAME, "tipoff": tip}])
        with self.assertRaisesRegex(InputError, "time disagrees"):
            read_fixture(grouped_pages(), games=[{**GAME, "tipoff": "2026-12-09T02:35:00+00:00"}, GROUPED_GAME])

    def test_missing_reversed_or_ambiguous_scheduled_pair_is_rejected(self):
        reversed_game = {**GROUPED_GAME, "away": GROUPED_GAME["home"], "home": GROUPED_GAME["away"]}
        for slate in ([GAME], [GAME, reversed_game], [GAME, {**GROUPED_GAME, "tipoff": "2026-12-10T02:30:00+00:00"}]):
            with self.subTest(slate=slate), self.assertRaisesRegex(InputError, "scheduled slate"):
                read_fixture(grouped_pages(), games=slate)
        for extra_game in ({**GROUPED_GAME, "game_id": "1"}, {**GROUPED_GAME, "time_valid": False}):
            slate = [GAME, GROUPED_GAME, extra_game] if extra_game["time_valid"] else [GAME, extra_game]
            with self.assertRaisesRegex(InputError, "ambiguous or unverified"):
                read_fixture(grouped_pages(), games=slate)

    def test_explicit_date_change_isolated_from_group_and_untimed_new_date_rejected(self):
        unrelated = [(180.0, ("12/09/2026", "08:00(ET)", "SAS@MEM", AWAY, "Later, Casey", "Out", "Fixture")),
                     (210.0, ("", "", "", "", "Late, Robin", "Out", "Fixture"))]
        report = read_fixture(grouped_pages(trailing=unrelated), games=[GAME, GROUPED_GAME])
        self.assertEqual(len(report["games"]), 2)
        self.assertEqual(availability.game_report(GAME, report)[AWAY]["players"], {"averylead": "Out"})
        new_date = (270.0, ("12/08/2026", *GROUP_START[1:]))
        with self.assertRaisesRegex(InputError, "grouped time"):
            read_fixture(grouped_pages(trailing=[*unrelated, new_date]), games=[GAME, GROUPED_GAME])

    def test_new_matchup_cannot_inherit_team_or_player_status(self):
        for team in ("", HOME):
            heading = (*GROUP_START[:3], team, *GROUP_START[4:])
            with self.subTest(team=team), self.assertRaisesRegex(InputError, "listed team and game"):
                read_fixture(grouped_pages(start=heading), games=[GAME, GROUPED_GAME])
        no_status = (*GROUP_START[:5], "", "")
        report = read_fixture(grouped_pages(start=no_status), games=[GAME, GROUPED_GAME])
        self.assertIsNone(availability.game_report(GROUPED_GAME, report))
        self.assertIsNotNone(availability.game_report(GAME, report))

    def test_not_yet_submitted_team_has_no_eligible_adjustment(self):
        unsubmitted = ("", "", "", PHILADELPHIA, "NOT YET SUBMITTED", "", "")
        report = read_fixture(grouped_pages(home=unsubmitted), games=[GAME, GROUPED_GAME])
        self.assertFalse(report["games"]["DET@PHI", "09:30"][PHILADELPHIA]["complete"])
        self.assertIsNone(availability.game_report(GROUPED_GAME, report))
        self.assertIsNotNone(availability.game_report(GAME, report))


def rotation_fixture():
    minutes = {team_id(team): [{str(first + i): 24 for i in range(10)}] * 5
               for team, first in [(AWAY, 100), (HOME, 200)]}
    names = {"averylead": {"100"}, "jordanguard": {"200"}, "taylorwing": {"201"}}
    impact = {"month": "2026-12-01", "players": {"100": [-12, 0]}}
    return impact, (minutes, names)


def baseline_record():
    row = {**writer.game_identity(GAME), "date": "2026-12-08", "version": VERSION,
           "baseline": {"margin": -3.2, "total": 235.0413, "pace": 99.0, "seasonProgress": 0,
                        "historyThrough": "2026-12-07", "historyGames": 2800}, "injury": None}
    return {**row, "recordId": digest(row), "lockedAt": "2026-12-08T17:37:37.869+00:00"}


class RollingIngestionTests(unittest.TestCase):
    def test_writer_binds_grouped_report_before_tip_using_the_schedule(self):
        first = baseline_record()
        next_game = {**first, **writer.game_identity(GROUPED_GAME), "recordId": "b" * 64}
        impact, (minutes, names) = rotation_fixture()
        for team, base in ((DETROIT, 300), (PHILADELPHIA, 400)):
            minutes[team_id(team)] = [{str(base + i): 24 for i in range(10)}] * 5
        names.update(alexpivot={"300"}, rowanguard={"301"}, skywing={"400"})
        impact["players"]["300"] = [-12, 0]
        events = Mock()
        with pdf_pages(grouped_pages()), patch.object(availability, "read_published_pdf", return_value=PDF_BYTES), patch.object(
            writer.store, "read_rolling", return_value=[first, next_game]
        ), patch.object(writer.store, "read_rolling_impact", return_value=impact), patch.object(
            writer, "as_of_rotation_inputs", return_value=(minutes, names)
        ), patch.object(writer.store, "save_rolling", return_value=True) as save:
            writer.update_rolling([GAME, GROUPED_GAME], NOW, lambda: NOW, True, events)
            records = [call.args[0] for call in save.call_args_list]
            self.assertEqual([r["gameId"] for r in records], [GAME["game_id"], GROUPED_GAME["game_id"]])
            self.assertEqual(records[1]["injury"]["reportAt"], STAMP.isoformat())
            self.assertGreater(records[1]["injury"]["weighted"]["total"], 1)
            save.reset_mock()
            tipoff = datetime.fromisoformat(GROUPED_GAME["tipoff"])
            writer.update_rolling([GAME, GROUPED_GAME], tipoff, lambda: tipoff, True, events)
            save.assert_not_called()

    def test_verified_report_appends_once_and_conflict_does_not_replace_evidence(self):
        old = baseline_record()
        before = deepcopy(old)
        report = read_fixture()
        impact, rotations = rotation_fixture()
        events = Mock()

        with closing(sqlite3.connect(":memory:")) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("CREATE TABLE dataset_rows(sport TEXT, payload_json TEXT)")
            sentinel = [("NCAAM", "existing grade"), ("NFL", "existing forecast")]
            connection.executemany("INSERT INTO dataset_rows VALUES (?, ?)", sentinel)
            executed = []
            database_clock = old["lockedAt"]

            def execute(sql):
                executed.append(sql)
                fixed_sql = sql.replace("'now'", f"'{database_clock}'")
                return [dict(row) for row in connection.execute(fixed_sql).fetchall()]

            db = SimpleNamespace(_execute=execute, _result_rows=lambda rows: rows,
                                 _sql_text=lambda value: "'" + str(value).replace("'", "''") + "'")
            with patch.object(writer.store, "_backend", return_value=db), patch.object(
                writer.store, "read_rolling_impact", return_value=impact
            ), patch.object(writer, "as_of_rotation_inputs", return_value=rotations), patch.object(
                writer, "official_report", side_effect=[report, report, {**report, "sha256": "b" * 64}]
            ):
                self.assertTrue(writer.store.save_rolling(old))
                database_clock = "2026-12-09T02:07:01.000Z"
                for _ in range(3):
                    writer.update_rolling([GAME], NOW, lambda: NOW, True, events)
                saved = writer.store.read_rolling("2026-12-08")
            self.assertEqual([tuple(row) for row in connection.execute("SELECT * FROM dataset_rows")], sentinel)
        self.assertEqual(sum(sql.startswith("INSERT INTO nba_rolling_forecasts") for sql in executed), 2)
        self.assertFalse(any(sql.startswith(("UPDATE ", "DELETE ")) or "dataset_rows" in sql for sql in executed))
        self.assertEqual(len(saved), 2)
        self.assertEqual(saved[0], before)
        new = saved[1]
        self.assertEqual(new["baseline"], old["baseline"])
        self.assertNotEqual(new["recordId"], old["recordId"])
        self.assertEqual(new["injury"]["reportAt"], STAMP.isoformat())
        self.assertGreater(new["injury"]["weighted"]["total"], 1)
        self.assertIn("rolling_nba_report_conflict", [call.args[0] for call in events.call_args_list])

    def test_failure_off_day_started_and_late_save_do_not_write(self):
        report = read_fixture()
        impact, rotations = rotation_fixture()
        events = Mock()
        tipped = {**GAME, "status": "STATUS_IN_PROGRESS", "state": "in"}
        next_day = {**GAME, "tipoff": "2026-12-10T02:30:00+00:00"}
        with patch.object(writer.store, "read_rolling", return_value=[baseline_record()]) as read, patch.object(
            writer.store, "save_rolling"
        ) as save, patch.object(writer.store, "read_rolling_impact", return_value=impact), patch.object(
            writer, "as_of_rotation_inputs", return_value=rotations
        ), patch.object(writer, "official_report", side_effect=[requests.HTTPError("403"), report]) as get:
            writer.update_rolling([], NOW, lambda: NOW, True, events)
            writer.update_rolling([tipped, next_day], NOW, lambda: NOW, True, events)
            get.assert_not_called()
            read.assert_not_called()
            writer.update_rolling([GAME], NOW, lambda: NOW, True, events)
            self.assertIn("rolling_nba_report_unavailable", [call.args[0] for call in events.call_args_list])
            clocks = iter((NOW, datetime.fromisoformat(GAME["tipoff"])))
            writer.update_rolling([GAME], NOW, lambda: next(clocks), True, events)
        save.assert_not_called()
