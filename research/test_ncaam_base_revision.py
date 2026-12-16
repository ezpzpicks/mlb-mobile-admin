import json
import sqlite3

from builders.ncaam_base_revision import MODEL_VERSION as REVISED_MODEL, prior_team_moments, response_seed
from builders.ncaam_matchup_projection import MODEL_VERSION
from shared.ncaam_auto_storage import FORECASTS, settled_base_context
from shared.turso_storage import _sql_text


def test_the_bootstrap_applies_only_to_its_season_and_cutover():
    seed = response_seed()
    assert sum(stats[0] for stats in seed["teams"].values()) == 2 * 1227
    current = prior_team_moments({"66"}, "2026-12-07", 2027, [])
    assert current["66"] == seed["teams"]["66"]
    assert prior_team_moments({"66"}, "2026-12-06", 2027, [])["66"][0] == 0
    assert prior_team_moments({"66"}, "2027-11-08", 2028, [])["66"][0] == 0


def test_the_response_history_uses_one_pregame_reference_per_available_final():
    with sqlite3.connect(":memory:") as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE dataset_rows(sport,dataset,row_index INTEGER,payload_json,date_key,game_key)")
        conn.execute("CREATE INDEX dated_rows ON dataset_rows(sport,dataset,date_key)")
        statements = []

        class Store:
            _sql_text = staticmethod(_sql_text)

            @staticmethod
            def _execute(sql):
                statements.append(sql)
                return conn.execute(sql)

            @staticmethod
            def _result_rows(cursor):
                return [{key: str(value) if value is not None else "" for key, value in dict(row).items()} for row in cursor]

        def save(dataset, gid, day, row):
            conn.execute("INSERT INTO dataset_rows VALUES ('NCAAM',?,(SELECT COUNT(*)+1 FROM dataset_rows),?,?,?)",
                         (dataset, json.dumps(row), day, f"{day}|ncaam|{gid}"))

        def game(gid, day, result, *, away_id="66", home_id="150"):
            tip = day + "T21:00:00Z"
            save("schedule", gid, day, {"Game ID": gid, "Away Team ID": away_id, "Home Team ID": home_id,
                "Away Team": "Away", "Home Team": "Home", "Result Updated": result,
                "Status": "STATUS_FINAL", "Completed": "TRUE", "Game Time": tip, "Season": "2027",
                "Source": "ESPN NCAAM schedule; ScoresAndOdds market lines", "Away Score": "70", "Home Score": "80"})
            for clock, margin in (("20:38:00", 4), ("20:55:00", 9)):
                reference = {"model_version": MODEL_VERSION, "margin": margin, "possessions": 71,
                    "team_inputs": {side: {"offense": 110, "defense": 95, "tempo": 69} for side in ("away", "home")}}
                forecast = {"gameId": gid, "tipoff": tip, "phase": "pregame", "lockedAt": f"{day}T{clock}Z",
                    "away_team": "Away", "home_team": "Home", "modelVersion": REVISED_MODEL,
                    "matchup_projection": {"margin": margin + 2, "base_revision": {"reference": reference}}}
                save(FORECASTS, gid, day, {"Details JSON": json.dumps(forecast)})
            save("ncaam_market_projection_updates", gid, day, {"Details JSON": json.dumps(
                {"market_tracking": {"final_pregame": True, "decision_as_of": day + "T20:40:00Z"}})})

        game("123", "2026-12-07", "2026-12-08T00:00:00Z")
        game("456", "2026-12-07", "2026-12-09T00:00:00Z")
        game("789", "2026-12-08", "2026-12-08T23:00:00Z")
        game("999", "2026-12-07", "2026-12-08T00:00:00Z", away_id="400", home_id="401")
        # Out-of-scope snapshot documents must not be parsed in the history join.
        save("ncaam_market_projection_updates", "999", "2026-12-07", {"Details JSON": "not-json"})
        settled = settled_base_context(Store, {"66", "150"}, first_day="2026-12-07", day="2026-12-08",
            season=2027, as_of="2026-12-08T23:30:00Z", reference_version=MODEL_VERSION, revised_version=REVISED_MODEL)
        assert [(g["day"], g["actual_margin"], g["reference_margin"]) for g in settled] == [("2026-12-07", 10, 4)]
        assert len(statements) == 1
        game("234", "2026-12-08", "2026-12-08T23:15:00Z")
        across = settled_base_context(Store, {"66", "150"}, first_day="2026-12-07", day="2026-12-09",
            season=2027, as_of="2026-12-08T23:30:00Z", reference_version=MODEL_VERSION, revised_version=REVISED_MODEL)
        assert len(statements) == 3
        assert sorted((g["day"], g["reference_margin"]) for g in across) == [
            ("2026-12-07", 4), ("2026-12-08", 4), ("2026-12-08", 4),
        ]
        history = prior_team_moments({"66", "150"}, "2026-12-08", 2027, settled)
        assert history["66"][0] == response_seed()["teams"]["66"][0] + 1
        assert history["150"][0] == response_seed()["teams"]["150"][0] + 1
