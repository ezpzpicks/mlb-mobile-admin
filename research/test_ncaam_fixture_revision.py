from datetime import datetime, timezone
import pytest
from scripts.run_ncaam_builder import fixture_fingerprint, revision_for_fixture

DATE="2026-12-29"
TIP="2026-12-30T00:30:00Z"
OBS=datetime(2026,12,30,0,9,tzinfo=timezone.utc)
GAME={"game_id":"401921196", "date":DATE, "tipoff":TIP,"away_id":"314","home_id":"2771",
      "neutral_site":False,"fixture_venue_id":"9012","status":"STATUS_SCHEDULED"}
ROW={"Date":DATE,"Game ID":GAME["game_id"],"Game Key":f"{DATE}|ncaam|{GAME['game_id']}",
     "Game Time":TIP,"Away Team ID":"314","Home Team ID":"2771","Neutral Site":"false","Venue ID":"9012",
     "Fixture Revision":"new-verified-revision","Fixture Revision At":"2026-12-30T00:06:00Z",
     "Source":"ESPN NCAAM schedule; ScoresAndOdds market lines","Status":"STATUS_SCHEDULED","Completed":"FALSE"}

def test_unchanged_projection_digest_changes_on_fixture_revisions_only():
    assert fixture_fingerprint(GAME)==fixture_fingerprint({**GAME,"fixture_venue_name":"new label"})
    for changes in [{"tipoff":"2026-12-30T00:00:00Z"},{"neutral_site":True},{"fixture_venue_id":"1218"},{"fixture_revision":"second"}]:
        assert fixture_fingerprint(GAME)!=fixture_fingerprint({**GAME,**changes})
    assert revision_for_fixture(GAME,[ROW],OBS)=="new-verified-revision"
    assert revision_for_fixture(GAME,[],OBS)==""

@pytest.mark.parametrize("changes",[
    {"Home Team ID":"99"},{"Game Time":"2026-12-30T00:00:00Z"},{"Venue ID":"1218"},
    {"Neutral Site":"true"},{"Status":"STATUS_IN_PROGRESS"},{"Completed":"TRUE"},
    {"Fixture Revision At":"2026-12-30T00:10:00Z"},{"Source":"unverified"},
])
def test_revised_event_does_not_use_old_or_conflicting_schedule(changes):
    with pytest.raises(ValueError): revision_for_fixture(GAME,[{**ROW,**changes}],OBS)

def test_duplicate_and_unrelated_fixture_are_isolated():
    with pytest.raises(ValueError):revision_for_fixture(GAME,[ROW,ROW],OBS)
    other={**GAME,"game_id":"401921197"}
    assert revision_for_fixture(other,[ROW,ROW],OBS)==""


def test_settled_history_ignores_superseded_venue_baseline_and_freeze():
    import sqlite3, json
    from shared.ncaam_auto_storage import settled_base_context
    from builders.ncaam_base_revision import MODEL_VERSION as revised_version
    from builders.ncaam_matchup_projection import MODEL_VERSION as reference_version
    with sqlite3.connect(":memory:") as conn:
        conn.row_factory=sqlite3.Row
        conn.execute("CREATE TABLE dataset_rows(sport,dataset,row_index INTEGER,payload_json,date_key,game_key)")
        class Store:
            _sql_text=staticmethod(lambda x:"'"+str(x).replace("'","''")+"'")
            _execute=staticmethod(conn.execute)
            _result_rows=staticmethod(lambda cursor:[{key:str(value) if value is not None else "" for key,value in dict(row).items()} for row in cursor])
        def save(dataset,payload):
            conn.execute("INSERT INTO dataset_rows VALUES ('NCAAM',?,(SELECT COUNT(*)+1 FROM dataset_rows),?,?,?)",
                         (dataset,json.dumps(payload),DATE,ROW["Game Key"]))
        save("schedule",{**ROW,"Status":"STATUS_FINAL","Completed":"TRUE","Season":"2027",
            "Away Team":"Away","Home Team":"Home","Away Score":"70","Home Score":"80",
            "Result Updated":"2026-12-30T03:00:00Z"})
        for marker,venue,clock,margin in (("old","1218","2026-12-29T23:59:00Z",99),
                                          ("new-verified-revision","9012","2026-12-30T00:09:00Z",4)):
            doc={"gameId":GAME["game_id"],"tipoff":TIP,"phase":"pregame","lockedAt":clock,
                 "away_team":"Away","home_team":"Home","modelVersion":revised_version,
                 "fixture_revision":marker,"fixture_venue_id":venue,"neutral_site":False,
                 "schedule_observed_at":clock,
                 "matchup_projection":{"base_revision":{"reference":{"model_version":reference_version,
                     "margin":margin,"possessions":71,"team_inputs":{side:{"offense":110,"defense":95,"tempo":69} for side in ("away","home")}}}}}
            save("ncaam_model_forecasts",{"Details JSON":json.dumps(doc)})
            save("ncaam_market_projection_updates",{"Details JSON":json.dumps({**doc,"market_tracking":{"final_pregame":True,"decision_as_of":clock}})})
        out=settled_base_context(Store,{"314","2771"},first_day=DATE,day="2026-12-30",season=2027,
            as_of="2026-12-30T05:00:00Z",reference_version=reference_version,revised_version=revised_version)
        assert [r["reference_margin"] for r in out]==[4]


@pytest.mark.parametrize("status", ["STATUS_IN_PROGRESS", "STATUS_HALFTIME", "STATUS_END_PERIOD", "STATUS_FINAL"])
def test_started_revised_fixture_is_not_a_pregame_recovery_incident(status):
    from scripts.run_ncaam_builder import apply_pregame_fixture_revisions
    game = {**GAME, "status": status}
    after_tip = datetime(2026, 12, 30, 0, 37, tzinfo=timezone.utc)
    events = []
    apply_pregame_fixture_revisions([game], [{**ROW, "Status": status}], after_tip,
                                    on_event=lambda event, **details: events.append(event))
    assert events == []
    assert game["status"] == status
    assert "fixture_revision" not in game


def test_genuine_pregame_revision_conflict_remains_isolated():
    from scripts.run_ncaam_builder import apply_pregame_fixture_revisions
    bad, healthy = dict(GAME), {**GAME, "game_id": "401921197"}
    events = []
    apply_pregame_fixture_revisions([bad, healthy], [{**ROW, "Venue ID": "1218"}], OBS,
                                    on_event=lambda event, **details: events.append((event, details["game_id"])))
    assert events == [("schedule_fixture_rejected", GAME["game_id"])]
    assert bad["status"] == "UNKNOWN_TIME"
    assert healthy["status"] == "STATUS_SCHEDULED"
