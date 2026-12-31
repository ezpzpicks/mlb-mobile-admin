"""Regression: moving a verified game must not rewrite immutable NBA history."""
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from shared import nba_tracking_storage as store


def test_revised_history_saved_in_new_generation_without_rewriting_original(monkeypatch):
    now = datetime.now(timezone.utc)
    day = now.date().isoformat()
    gid = "401900001"
    old_tip = (now + timedelta(minutes=15)).isoformat()
    new_tip = (now + timedelta(minutes=75)).isoformat()
    game = {"game_id":gid,"tipoff":new_tip,"status":"STATUS_SCHEDULED","completed":False,"time_valid":True,
            "neutral_site":False,"away":{"espn_team_id":"1"},"home":{"espn_team_id":"2"}}
    history = {"schema":"nba-combined-history-v1","date":day,"gameId":gid,"tipoff":old_tip,
               "through":(now.date()-timedelta(days=1)).isoformat(),"venue":"home","awayId":"1","homeId":"2",
               "observedAt":(now-timedelta(hours=2)).isoformat(),"history":[{"prior":"unchanged"}],"rating":{"margin":1}}
    schedule={"Game ID":gid,"Source":"ESPN NBA schedule; ScoresAndOdds market lines","Status":"STATUS_SCHEDULED","Completed":"FALSE",
              "Fixture Revision":"verified-revision","Fixture Revision At":(now-timedelta(minutes=2)).isoformat(),
              "Game Time":new_tip,"Home Team ID":"2","Away Team ID":"1"}
    conn=sqlite3.connect(":memory:")
    conn.row_factory=sqlite3.Row
    conn.execute("CREATE TABLE dataset_rows(sport,dataset,date_key,game_key,payload_json)")
    conn.execute("INSERT INTO dataset_rows VALUES(?,?,?,?,?)",("NBA","schedule",day,day+"|nba|"+gid,json.dumps(schedule)))
    class Backend:
        _sql_text=staticmethod(lambda x:"'"+str(x).replace("'","''")+"'")
        _execute=staticmethod(conn.execute)
        _result_rows=staticmethod(lambda cur:[dict(r) for r in cur])
    monkeypatch.setattr(store,"_backend",lambda:Backend)
    assert store.save_combined_history(history)
    assert store.combined_history_ids(day,[game])==set()
    revised=store.revised_combined_history(game,day,now)
    assert revised["tipoff"]==new_tip
    assert revised["history"]==history["history"]
    assert revised["priorHistoryObservedAt"]==history["observedAt"]
    assert revised["fixtureRevision"]=="verified-revision"
    assert store.save_combined_history(revised)
    assert not store.save_combined_history(revised)
    assert store.combined_history_ids(day,[game])=={gid}
    unchanged=json.loads(conn.execute("SELECT payload_json FROM nba_combined_spread_history").fetchone()[0])
    assert unchanged==history
    # A→B→A and A→B→C→B are different immutable generations even
    # when the same tip reappears. Do not let an old clock mark it ready.
    for index, current_tip in enumerate([old_tip,(now+timedelta(minutes=105)).isoformat(),new_tip],2):
        schedule["Game Time"]=current_tip
        schedule["Fixture Revision"]=f"verified-revision-{index}"
        conn.execute("UPDATE dataset_rows SET payload_json=?",(json.dumps(schedule),))
        current={**game,"tipoff":current_tip}
        assert store.combined_history_ids(day,[current])==set()
        rebound=store.revised_combined_history(current,day,now)
        assert rebound is not None and rebound["fixtureRevision"]==schedule["Fixture Revision"]
        assert store.save_combined_history(rebound)
        assert store.combined_history_ids(day,[current])=={gid}
    assert conn.execute("SELECT COUNT(*) FROM nba_combined_spread_history_revisions").fetchone()[0]==4
    assert store.revised_combined_history({**game,"completed":True},day,now) is None
    assert store.revised_combined_history({**game,"away":{"espn_team_id":"99"}},day,now) is None
    assert store.revised_combined_history(game,day,now+timedelta(hours=2)) is None
