from datetime import date, datetime, timezone, timedelta
from unittest import TestCase
from unittest.mock import Mock, patch

import pandas as pd

from builders import nba_rolling_writer as writer
from builders.nba_rolling_inputs import isolated_invalid_box, historical_inputs
from builders.nba_model import InputError

HOME = "1610612749"
AWAY = "1610612750"
BAD = "0022600432"
NOW = datetime(2026, 12, 25, 17, 7, tzinfo=timezone.utc)
QUARANTINE = {"policy": "isolated-invalid-box-v1", "gameId": BAD, "date": "2026-12-23",
              "homeTeamId": HOME, "awayTeamId": AWAY}


def schedule_fixture():
    return pd.DataFrame([{"game_id": str(i), "home_team_id": HOME, "away_team_id": AWAY,
                          "game_date": date(2026, 12, 22)} for i in range(99)] +
                        [{"game_id": BAD, "home_team_id": HOME, "away_team_id": AWAY,
                          "game_date": date(2026, 12, 23)}])


def box_fixture():
    return pd.DataFrame({"game_id": [BAD, BAD], "team_id": [HOME, AWAY],
                         "min": [47.733333, 47.733333], "poss": [96, 96]})


def fixture_game(game_id, away, home, start_hour=21):
    return {"game_id": game_id, "tipoff": datetime(2026, 12, 25, start_hour, tzinfo=timezone.utc).isoformat(),
            "season_year": 2027, "status": "STATUS_SCHEDULED", "state": "pre", "time_valid": True, "completed": False,
            "away": {"name": away, "espn_team_id": "1"}, "home": {"name": home, "espn_team_id": "2"}}


class QuarantineHistoryTests(TestCase):
    def test_only_one_verified_invalid_pair_can_be_quarantined(self):
        s = schedule_fixture()
        f = s.iloc[:-1]
        b = box_fixture()
        self.assertEqual(isolated_invalid_box(s, f, b), QUARANTINE)
        self.assertIsNone(isolated_invalid_box(s, s, b))
        self.assertIsNone(isolated_invalid_box(s, s.iloc[:-2], b))
        self.assertIsNone(isolated_invalid_box(s.iloc[1:], f, b))
        self.assertIsNone(isolated_invalid_box(s, f, b.iloc[:1]))
        self.assertIsNone(isolated_invalid_box(s, f, b.assign(team_id=[HOME, HOME])))
        self.assertIsNone(isolated_invalid_box(s, f, b.assign(min=[48, 48])))
        self.assertIsNone(isolated_invalid_box(s, f, b.assign(min=[float("nan"), 48])))
        self.assertIsNone(isolated_invalid_box(s, f, pd.concat([b, b])))

    def test_historical_inputs_remains_strict_by_default_and_tags_explicit_fallback(self):
        s = schedule_fixture().assign(game_type="regular_season",status="final",
                                      start_time="2026-12-23T20:00Z")
        def reader(label, season, columns):
            if label=="schedule":
                return s
            if label=="team_game_logs":
                return box_fixture() if season==2027 else pd.DataFrame({"game_id":[]})
            return pd.DataFrame({"game_id":[]})
        def merge(schedule, boxes, shots):
            return schedule.iloc[:-1][["game_id"]].copy()
        with patch("builders.nba_rolling_inputs.merge_games",side_effect=merge), patch("builders.nba_rolling_inputs.shot_locations"):
            with self.assertRaises(InputError):
                historical_inputs(2027,"2026-12-25",reader)
            found, _ = historical_inputs(2027,"2026-12-25",reader,allow_isolated_invalid_box=True)
        self.assertEqual(found.attrs["quarantinedGame"],QUARANTINE)
        self.assertNotIn(BAD,found.game_id.tolist())


class QuarantineWriterTests(TestCase):
    def test_directly_affected_games_are_withheld_and_recovery_replaces_only_fallback(self):
        healthy = fixture_game("safe","Miami Heat","Boston Celtics")
        affected = fixture_game("blocked","Oklahoma City Thunder","Minnesota Timberwolves")
        tipped = fixture_game("started","New York Knicks","San Antonio Spurs",start_hour=17)
        data = pd.DataFrame()
        data.attrs["quarantinedGame"] = QUARANTINE
        baseline = {"margin":1.0,"total":227.0,"pace":98.0,"seasonProgress":.4,
                    "historyThrough":"2026-12-23","historyGames":2911}
        complete = {**baseline,"margin":1.1,"historyGames":2912}
        events = Mock()
        with patch.object(writer.store,"read_rolling",return_value=[]), patch.object(
            writer,"historical_inputs",return_value=(data,date(2026,10,20))
        ) as load, patch.object(writer,"RollingRatings") as ratings, patch.object(
            writer.store,"save_rolling",return_value=True
        ) as save:
            ratings.return_value.project.side_effect=lambda game:baseline.copy()
            writer.update_rolling([healthy,affected,tipped],NOW,lambda:NOW,True,events)
            load.assert_called_once_with(2027,"2026-12-25",allow_isolated_invalid_box=True)
            self.assertEqual(save.call_count,1)
            record=save.call_args.args[0]
            self.assertEqual(record["gameId"],"safe")
            self.assertEqual(record["baseline"]["quarantinedGame"],QUARANTINE)
            self.assertTrue(any(x.args[0]=="rolling_nba_game_blocked_history" for x in events.call_args_list))
        with patch.object(writer.store,"read_rolling",return_value=[record]),patch.object(
            writer,"historical_inputs",return_value=(pd.DataFrame(),date(2026,10,20))
        ),patch.object(writer,"RollingRatings") as ratings,patch.object(
            writer.store,"save_rolling",return_value=True
        ) as save:
            ratings.return_value.project.side_effect=lambda game:complete.copy()
            writer.update_rolling([healthy,affected,tipped],NOW+timedelta(minutes=30),
                                  lambda:NOW+timedelta(minutes=30),True,events)
            self.assertEqual(save.call_count,2)
            self.assertEqual({c.args[0]["gameId"] for c in save.call_args_list},{"safe","blocked"})
            self.assertTrue(all("quarantinedGame" not in c.args[0]["baseline"] for c in save.call_args_list))
