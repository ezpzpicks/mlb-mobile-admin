"""Exercise market validation and real SQLite transaction semantics without a network."""
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from types import SimpleNamespace

import pandas as pd
import pytest

from shared import turso_storage as turso
from shared.ncaaf_auto_builder import (
    AUTO_TAB, Database, MarketGame, eligible_markets, match_schedule,
    protected_matchup, save_once, team_key, timestamp,
)

NOW = datetime(2026, 11, 22, 15, tzinfo=timezone.utc)


def market_rows():
    base = {"Date": "2026-11-22", "Away Team": "Away", "Home Team": "Home",
            "Source": "ScoresAndOdds", "Game Time": "2026-11-22T18:00:00Z",
            "Updated At": "11/22/2026, 9:45:00 AM EST", "Game Key": "source-game", "Snapshot Status": "LIVE"}
    return [{**base, "Market": market, "Selection": side, "Side": direction,
             "Line": str(line), "Odds": "-135", "Opening Line": str(line)}
            for market, side, direction, line in [
                ("Spread", "Away", "", 3.5), ("Spread", "Home", "", -3.5),
                ("Total", "Over", "Over", 48.5), ("Total", "Under", "Under", 48.5)]]


def test_lines_are_oriented_to_home_and_source_odds_are_ignored():
    markets, skipped = eligible_markets(market_rows(), NOW)
    assert not skipped
    assert markets[0].home_spread == -3.5
    assert markets[0].total == 48.5
    assert markets[0].summary()["assumed_odds"] == -110
    assert timestamp("11/22/2026, 9:45:00 AM EST").utcoffset() == timedelta(hours=-5)
    assert timestamp("10/22/2026, 9:45:00 AM EDT").utcoffset() == timedelta(hours=-4)


@pytest.mark.parametrize("change", ["missing_side", "bad_spread", "bad_total", "stale", "started", "different_kickoff", "wrong_date", "wrong_source"])
def test_incomplete_or_unverified_markets_do_not_build(change):
    rows = market_rows()
    if change == "missing_side": rows.pop()
    elif change == "bad_spread": rows[0]["Line"] = "4.5"
    elif change == "bad_total": rows[2]["Line"] = "49.5"
    elif change == "stale": rows[0]["Updated At"] = "11/21/2026, 9:45:00 AM EST"
    elif change == "different_kickoff": rows[0]["Game Time"] = "2026-11-22T19:00:00Z"
    elif change == "started":
        for row in rows: row["Game Time"] = NOW.isoformat()
    elif change == "wrong_date":
        for row in rows: row["Game Time"] = "2026-11-23T18:00:00Z"
    elif change == "wrong_source":
        for row in rows: row["Source"] = "Other feed"
    assert not eligible_markets(rows, NOW)[0]


def test_schedule_identity_aliases_and_protected_games():
    market = MarketGame("2026-11-22", "James Madison", "App State", NOW + timedelta(hours=3),
                        NOW, 11.5, 56.5, None, None, "sao-id")
    schedule = {"Season": "2026", "Week": "12", "Game ID": "123",
                "Away Team": "James Madison", "Home Team": "Appalachian State",
                "Game Time": (NOW + timedelta(hours=3)).isoformat(), "Completed": "False"}
    assert match_schedule(market, [schedule])["Game ID"] == "123"
    assert protected_matchup(market, schedule, [{"Game ID": "123"}])
    assert protected_matchup(market, schedule, [{"Date": market.date, "Away Team": market.away, "Home Team": market.home}])
    with pytest.raises(ValueError):
        match_schedule(market, [schedule, {**schedule, "Game ID": "456"}])


@pytest.mark.parametrize("market_name,schedule_name", [
    ("Pitt", "Pittsburgh"), ("Michigan St", "Michigan State"),
    ("Mississippi St", "Mississippi State"), ("Sacramento St", "Sacramento State"),
    ("Kansas St", "Kansas State"), ("Arizona St", "Arizona State"),
    ("UL Monroe", "Louisiana-Monroe"), ("Texas A&M", "Texas AandM"),
    ("Texas A & M", "Texas AandM"), ("San Jose St.", "San José State"),
])
def test_scoresandodds_schedule_aliases(market_name, schedule_name):
    assert team_key(market_name) == team_key(schedule_name)


def test_miami_and_texas_remain_distinct():
    assert team_key("Miami") != team_key("Miami (OH)")
    assert team_key("Texas") != team_key("Texas A&M")


@pytest.mark.parametrize("schedule_time", ["2026-11-22", "2026-11-22T00:00:00-05:00"])
def test_midnight_schedule_shell_uses_verified_market_kickoff(schedule_time):
    market = eligible_markets(market_rows(), NOW)[0][0]
    row = {"Season": "2026", "Week": "12", "Game ID": "123",
           "Away Team": "Away", "Home Team": "Home", "Game Time": schedule_time}
    result = match_schedule(market, [row])
    assert timestamp(result["Game Time"]) == market.kickoff
    assert row["Game Time"] == schedule_time
    with pytest.raises(ValueError, match="unique verified"):
        match_schedule(market, [row, {**row, "Game ID": "456"}])


@pytest.mark.parametrize("change", [
    {"Game Time": "2026-11-21T00:00:00-05:00"},
    {"Game Time": "2026-11-22T20:00:00Z"},
    {"Game Time": ""}, {"Completed": "True"}, {"Game ID": ""},
    {"Season": ""}, {"Week": ""}, {"Away Team": "Other"},
])
def test_placeholder_recovery_keeps_identity_and_real_time_gates(change):
    market = eligible_markets(market_rows(), NOW)[0][0]
    row = {"Season": "2026", "Week": "12", "Game ID": "123",
           "Away Team": "Away", "Home Team": "Home",
           "Game Time": "2026-11-22T00:00:00-05:00", **change}
    with pytest.raises(ValueError, match="unique verified"):
        match_schedule(market, [row])


def test_scheduled_ncaaf_processes_full_slate_without_changing_polling(monkeypatch):
    from scripts import run_scheduled_builders as runner
    calls = []
    def run(argv, **kwargs):
        calls.append(argv)
        assert kwargs["timeout"] <= 900
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(runner.subprocess, "run", run)
    assert runner.main() == 0
    ncaaf = next(argv for argv in calls if argv[2].endswith("run_ncaaf_builder.py"))
    assert ncaaf[3:] == ["--commit", "--limit", "100"]


@pytest.fixture
def database():
    connection = sqlite3.connect(":memory:", isolation_level=None)
    connection.executescript('''
      CREATE TABLE dataset_rows (
        sport TEXT, dataset TEXT, row_index INTEGER, payload_json TEXT, source_hash TEXT,
        date_key TEXT, game_key TEXT, game TEXT, market TEXT, selection TEXT,
        result TEXT, snapshot_time TEXT, imported_at TEXT,
        PRIMARY KEY(sport,dataset,row_index));
      CREATE INDEX idx_date ON dataset_rows(sport,dataset,date_key);
      CREATE INDEX idx_game ON dataset_rows(sport,dataset,game_key);
      CREATE TABLE dataset_manifest (
        sport TEXT,dataset TEXT,source_workbook TEXT,source_worksheet TEXT,
        headers_json TEXT,row_count INTEGER,imported_at TEXT,source_kind TEXT,
        PRIMARY KEY(sport,dataset));
    ''')
    seen = []

    def pipeline(requests, **_kwargs):
        output = []
        try:
            for request in requests:
                sql = request["stmt"]["sql"]
                seen.append(sql)
                cursor = connection.execute(sql)
                rows = cursor.fetchall()
                output.append({"response": {"result": {
                    "cols": [{"name": column[0]} for column in cursor.description or []],
                    "rows": [[{"type": "null"} if value is None else {"type": "text", "value": str(value)} for value in row] for row in rows],
                    "rows_read": len(rows), "rows_written": max(0, cursor.rowcount),
                }}})
        except Exception:
            if connection.in_transaction: connection.rollback()
            raise
        # Match the real transport, which appends a close request/response.
        return [*output, {"response": {"type": "close"}}]

    fake = SimpleNamespace(_pipeline=pipeline, _result_rows=turso._result_rows, _sql_text=turso._sql_text)
    yield Database(fake), connection, seen
    connection.close()


class Builder:
    MODEL_VERSION = "production-test"
    SLATE_TAB, TRACKER_TAB, PERSONNEL_TAB = "daily_slate", "bet_tracker", "personnel_snapshots"
    SLATE_COLUMNS = ["Date", "Game ID", "Game", "Away Team", "Home Team", "Notes", "Spread Odds", "Total Odds"]
    TRACKER_COLUMNS = ["Date", "Game ID", "Game", "Bet Type", "Selection", "Result", "Units", "Odds"]
    PERSONNEL_COLUMNS = ["Season", "Week", "Game ID", "Team"]

    def slate_row(self, result):
        game = result["game"]
        return pd.DataFrame([{**game, "Date": "2026-11-22", "Game": "Away @ Home", "Notes": "Model notes", "Spread Odds": -110, "Total Odds": -110,
            "Spread Pick": "Home -3.5", "Total Pick": "Over 48.5", "Spread Grade": "A",
            "Total Grade": "B", "Projected Away": 20, "Projected Home": 30}])

    def tracker_rows(self, result, include_no_plays=False):
        return pd.DataFrame([{"Date": "2026-11-22", "Game ID": "123", "Game": "Away @ Home", "Bet Type": market,
                              "Selection": market, "Result": "Pending", "Units": 0, "Odds": -110}
                             for market in ("Spread", "Total", "Moneyline")])

    def personnel_row(self, personnel, team, season, week, game_id):
        return pd.DataFrame([{"Season": season, "Week": week, "Game ID": game_id, "Team": team}])


def save_fixture():
    market = eligible_markets(market_rows(), NOW)[0][0]
    result = {"game": {"Game ID": "123", "Season": "2026", "Week": "12", "Away Team": "Away", "Home Team": "Home"},
              "away_personnel": None, "home_personnel": None}
    return Builder(), result, market


def test_market_tracking_keeps_forecasts_and_personnel_without_new_game_grades(database):
    from shared.market_projection_grading import POLICY as tracking_policy
    db, connection, seen = database
    activation = {"policy": tracking_policy, "modelVersion": "ncaaf-market-tracking-2026-11-23-v1", "gradingStatus": "ungraded"}
    connection.execute("INSERT INTO dataset_rows(sport,dataset,row_index,date_key,payload_json) VALUES('NCAAF','market_projection_activation',1,'policy',?)",
                       (json.dumps({"Details JSON": json.dumps(activation)}),))
    builder, result, market = save_fixture()
    assert save_once(db, builder, result, market, now=NOW)
    assert connection.execute("SELECT COUNT(*) FROM dataset_rows WHERE dataset='daily_slate'").fetchone()[0] == 1
    assert connection.execute("SELECT COUNT(*) FROM dataset_rows WHERE dataset='personnel_snapshots'").fetchone()[0] == 2
    assert connection.execute("SELECT COUNT(*) FROM dataset_rows WHERE dataset='bet_tracker'").fetchone()[0] == 0


def insert_existing(connection, dataset, payload, game_key="123"):
    connection.execute("INSERT INTO dataset_rows(sport,dataset,row_index,payload_json,date_key,game_key) VALUES('NCAAF',?,1,?,'2026-11-22',?)",
                       (dataset, json.dumps(payload), game_key))


def test_save_is_atomic_and_repeat_runs_write_nothing(database):
    db, connection, seen = database
    builder, result, market = save_fixture()
    assert save_once(db, builder, result, market, now=NOW)
    first = connection.execute("SELECT dataset,payload_json FROM dataset_rows ORDER BY dataset,row_index").fetchall()
    assert len(first) == 7  # Slate + two tracker + two personnel + completion + audit.
    tracker = [json.loads(payload) for dataset, payload in first if dataset == "bet_tracker"]
    assert {row["Bet Type"] for row in tracker} == {"Spread", "Total"}
    assert all(row["Odds Assumption"] == "-110" for row in tracker)
    written = db.rows_written
    assert not save_once(db, builder, result, market, now=NOW)
    assert db.rows_written == written
    assert first == connection.execute("SELECT dataset,payload_json FROM dataset_rows ORDER BY dataset,row_index").fetchall()
    assert not any("odds_snapshot" in sql for sql in seen)


@pytest.mark.parametrize("dataset,payload,key", [
    ("bet_tracker", {"Game ID": "123", "Result": "W", "Units": "4"}, "123"),
    ("personnel_snapshots", {"Game ID": "123", "Team": "Away"}, "123"),
    ("builder_completed", {"Date": "2026-11-22", "Away Team": "Away", "Home Team": "Home"}, ""),
    ("daily_slate", {"Game ID": "123", "Actual Away": "0"}, "123"),
])
def test_existing_manual_or_settled_records_are_protected_inside_transaction(database, dataset, payload, key):
    db, connection, _ = database
    insert_existing(connection, dataset, payload, key)
    before = connection.execute("SELECT * FROM dataset_rows").fetchall()
    assert not save_once(db, *save_fixture(), now=NOW)
    assert before == connection.execute("SELECT * FROM dataset_rows").fetchall()
    assert db.rows_written == 0


def test_unsaved_background_slate_can_be_completed_without_losing_extra_fields(database):
    db, connection, _ = database
    insert_existing(connection, "daily_slate", {"Date": "2026-11-22", "Game ID": "123", "Existing Extra": "keep"})
    assert save_once(db, *save_fixture(), now=NOW)
    row = json.loads(connection.execute("SELECT payload_json FROM dataset_rows WHERE dataset='daily_slate'").fetchone()[0])
    assert row["Existing Extra"] == "keep"


def test_compute_phase_cannot_write_even_if_a_model_hook_tries(database):
    db, connection, _ = database
    with pytest.raises(RuntimeError, match="read-only"):
        db.pipeline([{"type": "execute", "stmt": {"sql": "DELETE FROM dataset_rows"}}])
    assert db.blocked_writes == 1
    assert connection.execute("SELECT COUNT(*) FROM dataset_rows").fetchone()[0] == 0


def test_started_or_stale_game_cannot_save_after_slow_calculation(database):
    db, connection, _ = database
    assert not save_once(db, *save_fixture(), now=NOW + timedelta(hours=4))
    assert not save_once(db, *save_fixture(), now=NOW + timedelta(hours=2))
    assert connection.execute("SELECT COUNT(*) FROM dataset_rows").fetchone()[0] == 0


def test_preview_does_not_lock_or_grade_and_normal_save_still_works(database):
    db, connection, _ = database
    builder, result, market = save_fixture()
    assert save_once(db, builder, result, market, now=NOW, preview=True)
    rows = connection.execute('SELECT dataset,payload_json FROM dataset_rows').fetchall()
    assert len(rows) == 1 and rows[0][0] == 'game_previews'
    preview = json.loads(rows[0][1])
    assert preview['Build Phase'] == 'preview'
    assert preview['Spread Grade'] == preview['Total Grade'] == 'Ungraded preview'
    assert not save_once(db, builder, result, market, now=NOW, preview=True)
    assert save_once(db, builder, result, market, now=NOW)
    assert not save_once(db, builder, result, market, now=NOW, preview=True)
    assert not save_once(db, builder, result, market, now=NOW)
    assert connection.execute("SELECT COUNT(*) FROM dataset_rows WHERE dataset='builder_completed'").fetchone()[0] == 1


def test_preview_rejects_started_stale_and_manual_games(database):
    db, connection, _ = database
    builder, result, market = save_fixture()
    assert not save_once(db, builder, result, market, now=market.kickoff, preview=True)
    assert not save_once(db, builder, result, market, now=NOW + timedelta(minutes=91), preview=True)
    insert_existing(connection, 'bet_tracker', {'Game ID': '123'})
    assert not save_once(db, builder, result, market, now=NOW, preview=True)


@pytest.mark.parametrize('hour,commit,classification,fallback', [
    (7, True, 'fbs', False), (8, True, 'fbs', False), (9, True, 'fbs', False),
    (8, False, 'fbs', False), (8, True, 'fcs', False),
    (8, True, 'unknown', False), (8, True, 'fbs', True),
    (8, True, 'fbs', 'unavailable'),
])
def test_real_entry_point_morning_and_normal_lifecycle(database, monkeypatch, hour, commit, classification, fallback):
    from scripts import run_ncaaf_builder as runner
    db, connection, _ = database
    now = NOW.replace(hour=hour + 5)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now
    monkeypatch.setattr(runner, 'datetime', Clock)
    monkeypatch.setattr(runner, 'Database', lambda _: db)
    monkeypatch.setattr(turso, 'is_turso_ready', lambda: True)
    monkeypatch.setenv('NCAAF_AUTO_BUILDER_ENABLED', '1')
    builder, result, _ = save_fixture()
    game = {**result['game'], 'Game Time': '2026-11-22T18:00:00Z',
            'Away Classification': classification, 'Home Classification': 'fbs'}
    game['Season Type'] = 'regular'
    monkeypatch.setattr(runner, 'fetch_scoreboard', lambda _: [scheduled_event(game)])
    insert_existing(connection, 'schedule', game)
    rows = market_rows()
    for row in rows:
        row['Updated At'] = now.isoformat()
        row['Details JSON'] = json.dumps({'sourceKickoff':row['Game Time']})
    market = eligible_markets(rows, now)[0][0]
    if not fallback:
        for i,row in enumerate(rows):
            connection.execute("INSERT INTO dataset_rows(sport,dataset,row_index,date_key,payload_json) VALUES('NCAAF','weekly_market_trends',?,'2026-11-22',?)", (i+1,json.dumps(row)))
    monkeypatch.setattr(runner, 'missing_schedule_games', lambda *a: [game] if fallback else [])
    def fetch_fallback(*args):
        if fallback == 'unavailable':
            raise RuntimeError('provider unavailable')
        return [market], []
    monkeypatch.setattr(runner, 'fetch_covers_markets', fetch_fallback)
    monkeypatch.setattr(runner, 'prepare_builder', lambda db: builder)
    monkeypatch.setattr(runner, 'ratings_for_week', lambda *a: object())
    monkeypatch.setattr(runner, 'compute', lambda *a: result)
    # Exercise the real transaction with the same simulated clock as run().
    monkeypatch.setattr(runner, 'save_once', lambda *a, **kw: save_once(*a, now=now, **kw))
    args = SimpleNamespace(ignore_window=False, commit=commit, evaluate=not commit, limit=8)
    assert runner.run(args) == 0
    expected = commit and classification == 'fbs' and fallback != 'unavailable'
    dataset = 'game_previews' if hour < 9 else 'daily_slate'
    assert len(db.rows(dataset)) == int(expected)
    if hour < 9:
        assert not db.rows('bet_tracker') and not db.rows('builder_completed')
    written = db.rows_written
    assert runner.run(args) == 0
    assert db.rows_written == written


@pytest.mark.parametrize('hour', [0, 3, 6])
def test_no_overnight_database_or_model_work(monkeypatch, capsys, hour):
    from scripts import run_ncaaf_builder as runner
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.replace(hour=hour + 5)
    monkeypatch.setattr(runner, 'datetime', Clock)
    monkeypatch.setattr(turso, 'is_turso_ready', lambda: pytest.fail('overnight database work'))
    assert runner.run(SimpleNamespace(ignore_window=True, commit=True, evaluate=False, limit=8)) == 0
    assert json.loads(capsys.readouterr().out)['event'] == 'outside_build_window'


def test_production_slate_schema_publishes_kickoff_and_indexed_identity(database):
    import ast
    from pathlib import Path
    # Use the actual production schema, which deliberately has Date but no Game Time.
    tree = ast.parse(Path('builders/cfb_builder.py').read_text())
    columns = next(ast.literal_eval(node.value) for node in tree.body if isinstance(node, ast.Assign)
                   and any(isinstance(t, ast.Name) and t.id == 'SLATE_COLUMNS' for t in node.targets))
    assert 'Date' in columns and 'Game Time' not in columns
    class ProductionShape(Builder):
        SLATE_COLUMNS = columns
        def slate_row(self, result):
            row = super().slate_row(result)
            row['Date'] = result['game']['Game Date']
            row['Model Version'] = self.MODEL_VERSION
            row['Projected Margin'], row['Projected Total'] = 10, 50
            return row.reindex(columns=self.SLATE_COLUMNS).astype(object)
    db, connection, _ = database
    _, result, market = save_fixture()
    result['game'].update({'Game Date': market.date, 'Game Time': market.kickoff.isoformat(),
                          'Away Classification': 'fbs', 'Home Classification': 'fbs'})
    for preview in [True, False]:
        assert save_once(db, ProductionShape(), result, market, now=NOW, preview=preview)
        dataset = 'game_previews' if preview else 'daily_slate'
        raw, date_key, game_key = connection.execute('SELECT payload_json,date_key,game_key FROM dataset_rows WHERE dataset=?', (dataset,)).fetchone()
        row = json.loads(raw)
        assert date_key == row['Date'] == market.date
        assert game_key == row['Game ID'] == '123'
        assert timestamp(row['Game Time']) == market.kickoff
        assert timestamp(row['Build At']) == NOW
        assert row['Projected Home'] == '30' and row['Projected Away'] == '20'


def flex_fixture():
    from pathlib import Path
    return json.loads((Path(__file__).parent / "fixtures/ncaaf_flex_week13.json").read_text())


def test_flex_entry_point_keeps_live_and_final_closed_and_never_moves_friday_odds(monkeypatch, capsys):
    from scripts import run_ncaaf_builder as cron
    f = flex_fixture()
    dt = datetime.fromisoformat("2026-11-28T19:26:00+00:00")
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return dt
    class ReadOnly:
        def __init__(self, *_): pass
        def rows(self, tab, *_args, **_kwargs):
            return f["stored"] if tab == "schedule" else f["quotes"] if tab == "weekly_market_trends" else []
        def query(self, sql):
            assert sql.startswith("SELECT ")
            return []
        def usage(self): return {"rows_written":0}
    monkeypatch.setattr(cron, "Database", ReadOnly)
    monkeypatch.setattr(cron, "datetime", Clock)
    monkeypatch.setattr(turso, "is_turso_ready", lambda: True)
    monkeypatch.setattr(cron, "fetch_scoreboard", lambda day: f["official"])
    monkeypatch.setattr(cron, "fetch_covers_markets", lambda *_: ([], []))
    args=SimpleNamespace(commit=False, evaluate=False, limit=8)
    assert cron.run(args)==0
    events=[json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert [e["id"] for e in events if e["event"]=="pending_market"] == ["401862839"]
    assert not any(e["event"]=="built" for e in events)
    # Controlled pregame status, with the actually archived pregame price quartet.
    # The fetched ESPN status for FAU was already live; never call this a real prior status observation.
    dt=datetime.fromisoformat("2026-11-28T17:45:00+00:00")
    fa=next(e for e in f["official"] if e["id"]=="401862837")
    fa["competitions"][0]["status"]={"type":{"state":"pre","name":"STATUS_SCHEDULED","completed":False}}
    markets,_=eligible_markets(f["quotes"],dt)
    assert len(markets)==1
    with pytest.raises(ValueError,match="no unique verified"):
        match_schedule(markets[0], f["stored"])
    assert cron.run(args)==0
    events=[json.loads(x) for x in capsys.readouterr().out.splitlines()]
    games=next(e["games"] for e in events if e["event"]=="plan")
    assert [(g["game"],g["home_spread"],g["total"]) for g in games]==[("Florida Atlantic @ East Carolina",-2.5,58.5)]
    assert games[0]["schedule"]["id"]=="401862837"
    assert next(e for e in events if e["event"]=="pending_market")["utc"]=="2026-11-28T20:30:00+00:00"


def test_exact_flex_identity_conflicts_midnight_competition_and_duplicates():
    import copy
    from shared.ncaaf_schedule_clock import resolve_schedule
    f=flex_fixture()
    e=next(x for x in f["official"] if x["id"]=="401862839")
    row=next(x for x in f["stored"] if x["Game ID"]==e["id"])
    day="2026-11-28"
    r,issues=resolve_schedule([row,{**row,"Game Time":"TBD"}], [e,e], day)
    assert len(r)==1 and issues[0]["category"]=="schedule_clock_superseded" and r[0]["Game Date"]==day and row["Game Date"]!=day
    c=e["competitions"][0]
    shell={**e,"competitions":[{**c,"timeValid":False}]}
    for events in ([shell,e],[e,shell]):
        got,_=resolve_schedule([row],events,day)
        assert [x["Game ID"] for x in got]==[e["id"]]
    for rows,events,reason in [
        ([{**row,"Away Team":row["Home Team"],"Home Team":row["Away Team"]}], [e], "ordered_team_conflict"),
        ([{**row,"Game ID":"999"}], [e], "missing_cached_event_id"),
        ([row], [{**e,"competitions":[c,c]}], "competition_conflict"),
        ([row], [{**e,"competitions":[{**c,"id":"999"}]}], "competition_conflict"),
        ([row], [{**e,"competitions":[{**c,"timeValid":False}]}], "missing_verified_kickoff"),
        ([row], [{**e,"season":{**e["season"],"type":3}}], "competition_metadata_conflict"),
        ([row,{**row,"Away Classification":"fcs"}], [e], "conflicting_cached_duplicates"),
    ]:
        got,errors=resolve_schedule(rows,events,day)
        assert not got and errors[0]["category"]==reason
    later=copy.deepcopy(e);later["date"]=later["competitions"][0]["date"]="2026-11-28T05:00Z"
    got,errors=resolve_schedule([row],[later,e],day)
    assert not got and errors[0]["category"]=="conflicting_event_copies"
    got,errors=resolve_schedule([row],[later],day)
    assert got and errors[0]["category"]=="schedule_clock_superseded"
    m=MarketGame(day,"Tulane","South Florida",timestamp("2026-11-28T20:30Z"),NOW,0,44,None,None,"test")
    with pytest.raises(ValueError): match_schedule(m,got)
    assert match_schedule(MarketGame(day,m.away,m.home,timestamp(later["date"]),NOW,0,44,None,None,"test"),got)["Game ID"]==e["id"]


def test_scheduled_quotes_cannot_borrow_a_schedule_clock():
    rows=market_rows()
    for r in rows: r["Source Kickoff"]=r["Game Time"]
    assert len(eligible_markets(rows,NOW)[0])==1
    for v in [None, "", "2026-11-21T18:00Z", "2026-11-22T17:00Z"]:
        rows[0]["Source Kickoff"]=v
        assert not eligible_markets(rows,NOW)[0]

def scheduled_event(game):
    return {"id":game["Game ID"], "date":game["Game Time"], "week":{"number":int(game["Week"])},
            "season":{"year":int(game["Season"]),"type":2},
            "competitions":[{"id":game["Game ID"], "date":game["Game Time"], "timeValid":True,
                             "status":{"type":{"name":"STATUS_SCHEDULED","state":"pre","completed":False}},
                             "competitors":[{"homeAway":side.lower(),"team":{"id":side,"location":game[f"{side} Team"]}}
                                            for side in ("Away","Home")]}]}


def test_atomic_rematch_save_preserves_previous_manual_record_and_repeats(database):
    db, connection, _ = database
    previous = {"Game ID":"401860924", "Away Team":"Oregon State", "Home Team":"Fresno State", "Actual Home":24}
    insert_existing(connection, "daily_slate", previous, game_key=previous["Game ID"])
    builder, result, _ = save_fixture()
    market = MarketGame("2026-11-28", "Oregon State", "Fresno State", timestamp("2026-11-29T03:00Z"),
                        timestamp("2026-11-29T02:35Z"), -1.5, 59, None, None, "fixture")
    result["game"].update({"Game ID":"401860927", "Away Team":market.away, "Home Team":market.home,
                           "Game Date":market.date, "Game Time":market.kickoff.isoformat()})
    assert save_once(db, builder, result, market, now=market.captured)
    assert not save_once(db, builder, result, market, now=market.captured)
    assert [(key, json.loads(p)["Game ID"]) for key,p in connection.execute(
        "SELECT game_key,payload_json FROM dataset_rows WHERE dataset='daily_slate' ORDER BY game_key"
    )] == [("401860924","401860924"), ("401860927","401860927")]
    assert json.loads(connection.execute("SELECT payload_json FROM dataset_rows WHERE game_key='401860924'").fetchone()[0]) == previous

def test_malformed_event_copy_does_not_block_other_fixture_at_runner_entry(monkeypatch, capsys):
    from scripts import run_ncaaf_builder as cron
    f=flex_fixture()
    dt=datetime.fromisoformat("2026-11-28T17:45:00+00:00")
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None): return dt
    class ReadOnly:
        def __init__(self,*_): pass
        def rows(self,tab,*a,**kw):
            return f["stored"] if tab=="schedule" else f["quotes"] if tab=="weekly_market_trends" else []
        def query(self,sql):
            assert sql.startswith("SELECT ")
            return []
        def usage(self): return {"rows_written":0}
    valid=next(e for e in f["official"] if e["id"]=="401862837")
    valid["competitions"][0]["status"]={"type":{"state":"pre","name":"STATUS_SCHEDULED","completed":False}}
    # The unrelated malformed duplicate retains its exact ID, plus one row
    # with no identity. Neither may prevent planning the verified FAU fixture.
    f["official"] += [{"id":"401862839","competitions":[None]}, None]
    monkeypatch.setattr(cron,"Database",ReadOnly)
    monkeypatch.setattr(cron,"datetime",Clock)
    monkeypatch.setattr(turso,"is_turso_ready",lambda:True)
    monkeypatch.setattr(cron,"fetch_scoreboard",lambda _: f["official"])
    monkeypatch.setattr(cron,"fetch_covers_markets",lambda *_: ([],[]))
    assert cron.run(SimpleNamespace(commit=False,evaluate=False,limit=8))==0
    events=[json.loads(line) for line in capsys.readouterr().out.splitlines()]
    plans=next(e["games"] for e in events if e["event"]=="plan")
    assert [g["schedule"]["id"] for g in plans]==["401862837"]
    assert any(e["event"]=="schedule_resolution" and e["id"]=="401862839"
               and e["category"]=="conflicting_event_copies" for e in events)
    assert any(e["event"]=="schedule_resolution" and e["category"]=="malformed_event" for e in events)


def test_revised_automatic_kickoff_recomputes_only_baseline_and_keeps_prior_official_rows(database):
    from dataclasses import replace
    from shared.ncaaf_auto_builder import ET, automatic_clock_revision
    from shared.cfb_auto_persistence import save_revised_baseline
    db,connection,_=database
    builder,result,market=save_fixture()
    assert save_once(db,builder,result,market,now=NOW)
    raw=connection.execute("SELECT payload_json FROM dataset_rows WHERE dataset='daily_slate'").fetchone()[0]
    prior=json.loads(raw)
    game={**result["game"],"Verified Schedule":True,"Game Time":(market.kickoff+timedelta(hours=1)).isoformat()}
    revised=replace(market,kickoff=market.kickoff+timedelta(hours=1))
    official=connection.execute("SELECT dataset,payload_json FROM dataset_rows WHERE dataset!='daily_slate' ORDER BY dataset,row_index").fetchall()
    assert automatic_clock_revision(game,[prior],NOW)==prior
    assert save_revised_baseline(db,builder,{**result,"game":game},game,revised,prior,now=NOW)
    assert connection.execute("SELECT original_json FROM ncaaf_fixture_build_revisions").fetchone()[0]==raw
    active=json.loads(connection.execute("SELECT payload_json FROM dataset_rows WHERE dataset='daily_slate'").fetchone()[0])
    assert active["Game Time"]==revised.kickoff.isoformat()
    assert active["Fixture Revision"]
    assert connection.execute("SELECT dataset,payload_json FROM dataset_rows WHERE dataset!='daily_slate' ORDER BY dataset,row_index").fetchall()==official
    assert not save_revised_baseline(db,builder,{**result,"game":game},game,revised,prior,now=NOW)
    assert automatic_clock_revision(game,[{**prior,"Build Source":"Manual"}],NOW) is None
    assert automatic_clock_revision(game,[{**prior,"Actual Home":"24"}],NOW) is None
    assert automatic_clock_revision({**game,"Verified Schedule":False},[prior],NOW) is None
    # A verified return to the first time is a new generation, not a duplicate.
    back={**game,"Game Time":market.kickoff.isoformat()}
    assert save_revised_baseline(db,builder,{**result,"game":back},back,market,active,now=NOW+timedelta(minutes=1))
    assert connection.execute("SELECT count(*) FROM ncaaf_fixture_build_revisions").fetchone()[0]==2


def test_adjacent_date_auto_baseline_revises_exact_game_only(database):
    from shared.ncaaf_auto_builder import ET, automatic_clock_revision
    from shared.cfb_auto_persistence import save_revised_baseline
    db, conn, _ = database
    builder, result, market = save_fixture()
    assert save_once(db,builder,result,market,now=NOW)
    prior = json.loads(conn.execute("SELECT payload_json FROM dataset_rows WHERE dataset='daily_slate'").fetchone()[0])
    old_date = (market.kickoff.astimezone(ET).date()-timedelta(days=1)).isoformat()
    old_tip = (market.kickoff-timedelta(days=1)).isoformat()
    prior.update({"Date":old_date,"Game Time":old_tip,"Build At":(NOW-timedelta(days=1)).isoformat()})
    raw=json.dumps(prior)
    conn.execute("UPDATE dataset_rows SET date_key=?,payload_json=? WHERE dataset='daily_slate'",(old_date,raw))
    game={**result["game"],"Verified Schedule":True,"Game Time":market.kickoff.isoformat()}
    old_official=conn.execute("SELECT dataset,payload_json FROM dataset_rows WHERE dataset!='daily_slate' ORDER BY dataset,row_index").fetchall()
    assert automatic_clock_revision(game,[prior],NOW)==prior
    assert automatic_clock_revision(game,[prior,{**prior,"Date":market.date}],NOW) is None
    assert automatic_clock_revision(game,[{**prior,"Actual Away":"21"}],NOW) is None
    assert automatic_clock_revision(game,[{**prior,"Date":"2026-11-19"}],NOW) is None
    conn.execute("INSERT INTO dataset_rows(sport,dataset,row_index,payload_json,date_key,game_key) VALUES('NCAAF','daily_slate',222,?,?,?)",(json.dumps({"Game ID":"123","Result":"Final"}),market.date,"123"))
    assert not save_revised_baseline(db,builder,{**result,"game":game},game,market,prior,now=NOW)
    conn.execute("DELETE FROM dataset_rows WHERE dataset='daily_slate' AND row_index=222")
    assert save_revised_baseline(db,builder,{**result,"game":game},game,market,prior,now=NOW)
    assert conn.execute("SELECT date_key,original_json FROM ncaaf_fixture_build_revisions").fetchone()==(old_date,raw)
    day,payload=conn.execute("SELECT date_key,payload_json FROM dataset_rows WHERE dataset='daily_slate'").fetchone()
    assert day==market.date and json.loads(payload)["Date"]==market.date
    assert conn.execute("SELECT dataset,payload_json FROM dataset_rows WHERE dataset!='daily_slate' ORDER BY dataset,row_index").fetchall()==old_official
    assert not save_revised_baseline(db,builder,{**result,"game":game},game,market,prior,now=NOW)
