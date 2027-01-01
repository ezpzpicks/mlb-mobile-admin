"""Source, scheduling and real SQLite transaction checks for NFL automation."""
from datetime import datetime, timedelta, timezone
import copy
import json
import sqlite3
from types import SimpleNamespace

import pandas as pd
import pytest

from builders.nfl_automation import checked_depth, fetch_depth, game_market, normalize_game, phase_for_game, withhold_unavailable_quotes
from builders.nfl_rotowire_props import SourceError, apply_quotes, parse_props_html
from shared import turso_storage as turso
from shared.nfl_auto_storage import NflDatabase, POLICY, save_run, upsert_results, publish_saved_early_props

NOW = datetime(2035, 10, 21, 12, 7, tzinfo=timezone.utc)


def game(kickoff=None):
    return normalize_game({"Season": 2035, "Week": 7, "Game ID": "2035_07_PIT_NO", "Away Team": "PIT", "Home Team": "NO",
        "Game Time": (kickoff or NOW + timedelta(hours=5)).isoformat(), "Away Score": "", "Home Score": ""})


def page(*rows, code="passyds", week=7, table_week=None):
    return f'<h1>Best NFL Player Props Week {week}: Compare Odds</h1><script>const dayNFL = "{table_week or week}"; const prop = "{code}"; const settings = {{container: propID, data: {json.dumps(list(rows))}}};</script>'


def source_row(**changes):
    return {"gameID": "1001", "playerID": "8439", "name": "Aaron Rodgers", "team": "PIT", "opp": "@NO",
        "draftkings_passyds": "245.5", "draftkings_passydsOver": "-115", "draftkings_passydsUnder": "-105", **changes}


def projection():
    return pd.DataFrame([{"Player": "Aaron Rodgers", "Team": "PIT", "Market": "Passing Yards", "Slot": "QB", "Projection": 260}])


def test_quotes_keep_real_same_book_line_and_both_prices():
    report = parse_props_html(page(source_row()), observed_at=NOW)
    out, matched = apply_quotes(projection(), game(), report, now=NOW)
    assert out.iloc[0]["Market Line"] == 245.5
    assert out.iloc[0]["Over Odds"] == -115
    assert out.iloc[0]["Under Odds"] == -105
    assert matched[0]["player_id"] == "rotowire:8439"
    assert "draftkings" in out.iloc[0]["Line Source"]


def test_missing_quote_does_not_manufacture_minus_110():
    row = source_row(draftkings_passydsUnder=None, fanduel_passyds="244.5", fanduel_passydsUnder="-120", fanduel_passydsOver="100")
    out, matched = apply_quotes(projection(), game(), parse_props_html(page(row), observed_at=NOW), now=NOW)
    assert matched[0]["book"] == "fanduel"
    assert out.iloc[0]["Under Odds"] == -120 and out.iloc[0]["Market Line"] == 244.5


def test_anytime_td_uses_one_price_not_a_yardage_line():
    report = parse_props_html(page(source_row(draftkings_anytd="250"), code="anytd"), observed_at=NOW)
    p = projection().assign(Market="Anytime TD")
    out, _ = apply_quotes(p, game(), report, now=NOW)
    assert out.iloc[0]["Market Line"] == 0.5 and out.iloc[0]["Over Odds"] == 250
    assert pd.isna(out.iloc[0]["Under Odds"])


@pytest.mark.parametrize("change", ["week", "team", "home_away", "name", "stale", "ambiguous"])
def test_wrong_identity_or_stale_quotes_are_blocked(change):
    row = source_row()
    if change == "team": row["team"] = "MIA"
    if change == "home_away": row["opp"] = "NO"
    if change == "name": row["name"] = "A. Rodgers"
    rows = [row, {**row, "playerID": "123"}] if change == "ambiguous" else [row]
    if change == "ambiguous":
        with pytest.raises(SourceError): parse_props_html(page(*rows), observed_at=NOW)
        return
    report = parse_props_html(page(*rows), observed_at=NOW)
    if change == "week": report["week"] = 6
    if change == "stale": report["observed_at"] = (NOW - timedelta(minutes=31)).isoformat()
    with pytest.raises(SourceError):
        apply_quotes(projection(), game(), report, now=NOW)


def test_stale_heading_uses_table_week_for_the_scheduled_matchup():
    report = parse_props_html(page(source_row(), week=6, table_week=7), observed_at=NOW)
    assert (report["heading_week"], report["week"]) == (6, 7)
    out, _ = apply_quotes(projection(), game(), report, now=NOW)
    assert out.iloc[0]["Market Line"] == 245.5


def test_changed_layout_or_disagreeing_table_weeks_are_rejected():
    with pytest.raises(SourceError): parse_props_html("<h1>Subscribe now</h1>")
    stale_table = page(source_row(), code="rushyds", table_week=6).split("</h1>", 1)[1]
    with pytest.raises(SourceError, match="disagree on NFL week"):
        parse_props_html(page(source_row()) + stale_table)
    with pytest.raises(SourceError): parse_props_html(page(source_row()).replace('data: [', 'data: evil('))


def test_phase_windows_cover_normal_international_and_dst_kickoffs():
    early = game(NOW + timedelta(minutes=113))
    assert phase_for_game(early, NOW, {}) == "early"
    assert phase_for_game(early, NOW + timedelta(minutes=30), {}) == "pregame"
    prior = {(early["Game ID"], "pregame"): {}}
    assert phase_for_game(early, NOW + timedelta(minutes=90), prior) == "late"
    assert phase_for_game(early, NOW + timedelta(minutes=110), prior) is None
    for offset in (4, 5):
        # The hour is Eastern, not a fixed UTC hour that drifts with DST.
        current = datetime(2035, 11 if offset == 5 else 10, 21, 8 + offset, 7, tzinfo=timezone.utc)
        g = game(current + timedelta(hours=5))
        assert phase_for_game(g, current, {}) == "early"
        assert phase_for_game(g, current - timedelta(hours=1), {}) is None


def test_missing_current_game_preview_gets_one_early_refresh_without_locking():
    g = game()
    previous = {(g["Game ID"], "early"): {}}
    assert phase_for_game(g, NOW, previous, game_preview_ready=False) == "early_models"
    assert phase_for_game(g, NOW, previous, game_preview_ready=True) is None
    previous[(g["Game ID"], "early_models")] = {}
    assert phase_for_game(g, NOW, previous, game_preview_ready=False) is None
    assert phase_for_game(g, NOW + timedelta(hours=4), previous, game_preview_ready=False) == "pregame"


@pytest.mark.parametrize("kickoff,run", [
    ("2026-11-15T13:00:00-05:00", "2026-11-15T11:37:00-05:00"),
    ("2026-11-15T16:05:00-05:00", "2026-11-15T14:37:00-05:00"),
    ("2026-11-15T16:25:00-05:00", "2026-11-15T15:07:00-05:00"),
    ("2026-11-15T20:20:00-05:00", "2026-11-15T19:07:00-05:00"),
])
def test_pregame_uses_the_first_scheduled_tick_within_90_minutes(kickoff, run):
    current = datetime.fromisoformat(run)
    scheduled = game(datetime.fromisoformat(kickoff))
    previous = {(scheduled["Game ID"], "early"): {}}
    assert phase_for_game(scheduled, current - timedelta(minutes=30), previous) is None
    assert phase_for_game(scheduled, current, previous) == "pregame"
    # A missing input may be retried, but a successful lock is never repeated.
    assert phase_for_game(scheduled, current + timedelta(minutes=30), previous) == "pregame"
    previous[(scheduled["Game ID"], "pregame")] = {}
    assert phase_for_game(scheduled, current, previous) is None


def market_rows(g=None):
    g = g or game()
    base = {"Date": g["Date"], "Game Time": g["Game Time"], "Away Team": "Pittsburgh Steelers", "Home Team": "New Orleans Saints",
        "Source": "ScoresAndOdds", "Snapshot Status": "LIVE", "Updated At": NOW.isoformat()}
    return [{**base, "Market": m, "Selection": s, "Side": s, "Line": v} for m, s, v in
        [("Spread", "Pittsburgh Steelers", 3.5), ("Spread", "New Orleans Saints", -3.5), ("Total", "Over", 45.5), ("Total", "Under", 45.5)]]


def test_game_market_normalizes_names_and_checks_all_four_sides():
    assert game_market(market_rows(), game(), NOW).home_spread == -3.5
    for change in ("missing", "stale", "kickoff", "spread", "source"):
        rows = market_rows()
        if change == "missing": rows.pop()
        if change == "stale": rows[0]["Updated At"] = (NOW - timedelta(hours=2)).isoformat()
        if change == "kickoff": rows[0]["Game Time"] = (NOW + timedelta(hours=6)).isoformat()
        if change == "spread": rows[0]["Line"] = 4.5
        if change == "source": rows[0]["Source"] = "other"
        with pytest.raises(SourceError): game_market(rows, game(), NOW)


def test_inactive_lists_are_required_and_only_confirm_game_eligibility():
    depth = pd.DataFrame([{"team_norm": t, "player_name_display": n, "espn_injury_status": s, "espn_auto_probability": p}
        for t, n, s, p in [("PIT", "Aaron Rodgers", "QUESTIONABLE", .65), ("NO", "Test Runner", "OUT", 0), ("PIT", "Test Receiver", "ACTIVE", 1)]])
    report = {"season": 2035, "observed_at": NOW.isoformat(), "teams": {"PIT": ["Test Receiver"], "NO": ["Bench Player"]}}
    result = checked_depth(depth, game(), report, NOW)
    assert list(result["espn_auto_probability"]) == [1, 0, 0]
    assert result.iloc[0]["espn_injury_status"] == "ACTIVE"
    del report["teams"]["NO"]
    with pytest.raises(SourceError): checked_depth(depth, game(), report, NOW)


@pytest.fixture
def database():
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.executescript('''CREATE TABLE dataset_rows (sport TEXT,dataset TEXT,row_index INTEGER,payload_json TEXT,source_hash TEXT,date_key TEXT,game_key TEXT,game TEXT,market TEXT,selection TEXT,result TEXT,snapshot_time TEXT,imported_at TEXT,PRIMARY KEY(sport,dataset,row_index));
    CREATE INDEX ix_game ON dataset_rows(sport,dataset,game_key); CREATE INDEX ix_date ON dataset_rows(sport,dataset,date_key);
    CREATE TABLE dataset_manifest(sport TEXT,dataset TEXT,source_workbook TEXT,source_worksheet TEXT,headers_json TEXT,row_count INTEGER,imported_at TEXT,source_kind TEXT,PRIMARY KEY(sport,dataset));''')
    def pipeline(requests, **kwargs):
        out = []
        try:
            for request in requests:
                cur = conn.execute(request["stmt"]["sql"])
                rows = cur.fetchall()
                out.append({"response": {"result": {"cols": [{"name": c[0]} for c in cur.description or []],
                    "rows": [[{"type": "null"} if v is None else {"type": "text", "value": str(v)} for v in r] for r in rows],
                    "rows_read": len(rows), "rows_written": max(0, cur.rowcount)}}})
            return [*out, {"response": {"type": "close"}}]
        except Exception:
            if conn.in_transaction: conn.rollback()
            raise
    fake = SimpleNamespace(_pipeline=pipeline, _sql_text=turso._sql_text, _result_rows=turso._result_rows, _metadata=turso._metadata)
    db = NflDatabase(fake)
    db.initialize()
    yield db, conn
    conn.close()


def sample_result():
    from builders import nfl_builder as b
    g = game()
    common = {"Date": g["Date"], "Game ID": g["Game ID"], "Game": "PIT at NO", "Away Team": "PIT", "Home Team": "NO", "Model Version": "test"}
    return b, {"input_hash": "abc", "provenance": {"props": {"observed_at": NOW.isoformat()}, "depth_observed_at": NOW.isoformat(), "game_market_observed_at": NOW.isoformat(), "inactives": {"observed_at": NOW.isoformat()}}, "slate": {**common, "Spread Grade": "A Spread", "Total Grade": "B Total"},
        "props": [{**common, "Player": "Test", "Market": "Passing Yards", "Grade": "Regular", "Market Line": 200}],
        "prop_tracker": [{**common, "Player": "Test", "Market": "Passing Yards", "Market Line": 200, "Pick": "Over 200", "Result": "Pending"}],
        "game_tracker": [{**common, "Bet Type": "Total", "Selection": "Over 45", "Result": "Pending"}],
        "lineups": [{**common, "Team": "PIT", "Unit": "Offense", "Slot": "QB", "Player": "Test"}]}


def test_market_tracking_holds_new_game_bets_but_saves_props_and_settles_existing_bets(database):
    from shared.market_projection_grading import POLICY as tracking_policy
    db, conn = database
    activation = {"policy": tracking_policy, "modelVersion": "nfl-market-tracking-2026-11-23-v1", "gradingStatus": "ungraded"}
    conn.execute("INSERT INTO dataset_rows(sport,dataset,row_index,date_key,payload_json) VALUES('NFL','market_projection_activation',1,'policy',?)",
                 (json.dumps({"Details JSON": json.dumps(activation)}),))
    b, result = sample_result()
    assert save_run(db, b, copy.deepcopy(result), game(), "pregame", NOW)
    assert conn.execute("SELECT COUNT(*) FROM dataset_rows WHERE dataset='daily_slate'").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM dataset_rows WHERE dataset='bet_tracker'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM dataset_rows WHERE dataset='prop_tracker'").fetchone()[0] == 1
    old = {**result["game_tracker"][0], "Game ID": "earlier-game", "Result": "Pending"}
    conn.execute("INSERT INTO dataset_rows(sport,dataset,row_index,date_key,game_key,payload_json) VALUES('NFL','bet_tracker',1,?,?,?)",
                 (old["Date"], old["Game ID"], json.dumps(old)))
    settled = {**old, "Result": "Win"}
    upsert_results(db, 'bet_tracker', [settled], b.TRACKER_COLUMNS, NOW)
    saved = conn.execute("SELECT payload_json FROM dataset_rows WHERE dataset='bet_tracker'").fetchall()
    assert len(saved) == 1
    assert json.loads(saved[0][0])["Result"] == "Win"
    assert json.loads(saved[0][0])["Selection"] == old["Selection"]


def test_early_preview_then_final_save_are_atomic_and_idempotent(database):
    db, conn = database
    b, result = sample_result()
    assert save_run(db, b, copy.deepcopy(result), game(), "early", NOW)
    assert not db.rows("prop_tracker") and not db.rows("prop_projections")
    assert len(db.rows("prop_previews")) == 1
    assert db.rows("prop_previews")[0]["Build Phase"] == "early"
    assert db.rows("prop_previews")[0]["Quote Observed At"] == NOW.isoformat()
    assert db.rows("game_previews")[0]["Spread Grade"] == "A Spread"
    assert db.rows("game_previews")[0]["Quote Observed At"] == NOW.isoformat()
    preview = db.rows("daily_slate")[0]
    assert preview["Spread Grade"] == "No Play (pending pregame)"
    assert preview["Total Grade"] == "No Play (pending pregame)"
    assert not save_run(db, b, copy.deepcopy(result), game(), "early", NOW)
    assert save_run(db, b, copy.deepcopy(result), game(), "pregame", NOW)
    assert len(db.rows("daily_slate")) == 1 and db.rows("daily_slate")[0]["Spread Grade"] == "A Spread"
    assert len(db.rows("prop_tracker")) == 1 and len(db.runs(game()["Date"])) == 2
    assert db.rows("prop_projections")[0]["Build Phase"] == "pregame"
    before = conn.total_changes
    assert not save_run(db, b, copy.deepcopy(result), game(), "pregame", NOW)
    assert conn.total_changes == before


def test_current_game_preview_refresh_preserves_the_original_archive_and_prop_preview(database):
    db, _ = database
    b, result = sample_result()
    assert not save_run(db, b, copy.deepcopy(result), game(), "early_models", NOW)
    assert save_run(db, b, copy.deepcopy(result), game(), "early", NOW)
    original = db.run_payload(game()["Game ID"], "early")
    prop_preview = db.rows("prop_previews")
    result["slate"].update({"Spread Grade": "B Spread", "Total Grade": "Under", "Projected Total": 40})
    assert save_run(db, b, copy.deepcopy(result), game(), "early_models", NOW + timedelta(minutes=5))
    assert db.run_payload(game()["Game ID"], "early") == original
    assert db.rows("prop_previews") == prop_preview
    assert not db.rows("bet_tracker") and not db.rows("prop_tracker")
    assert not db.rows("builder_completed")
    assert db.rows("daily_slate")[0]["Spread Grade"] == "No Play (pending pregame)"
    preview = db.rows("game_previews")[0]
    assert preview["Spread Grade"] == "B Spread" and preview["Total Grade"] == "Under"
    assert preview["Build Phase"] == "early" and preview["Projected Total"] == "40"
    assert not save_run(db, b, copy.deepcopy(result), game(), "early_models", NOW + timedelta(minutes=6))
    assert save_run(db, b, copy.deepcopy(result), game(), "pregame", NOW + timedelta(minutes=6))
    assert db.rows("daily_slate")[0]["Spread Grade"] == "B Spread"


@pytest.mark.parametrize("blocked_by", ["started", "pregame", "manual"])
def test_current_game_preview_refresh_never_overwrites_started_or_locked_games(database, blocked_by):
    db, _ = database
    b, result = sample_result()
    assert save_run(db, b, copy.deepcopy(result), game(), "early", NOW)
    if blocked_by == "pregame":
        assert save_run(db, b, copy.deepcopy(result), game(), "pregame", NOW)
    elif blocked_by == "manual":
        with db.writes(): upsert_results(db, "daily_slate", [{**result["slate"], "Notes": "Manual", "Build Policy": "", "Build Phase": "manual"}], b.SLATE_COLUMNS, NOW)
    before = db.rows("game_previews")
    when = NOW + timedelta(hours=6) if blocked_by == "started" else NOW
    if blocked_by == "started":
        for field in ["depth_observed_at", "game_market_observed_at"]: result["provenance"][field] = when.isoformat()
        result["provenance"]["props"]["observed_at"] = when.isoformat()
    assert not save_run(db, b, copy.deepcopy(result), game(), "early_models", when)
    assert db.rows("game_previews") == before


def test_archived_morning_props_become_visible_without_rerunning_or_tracking(database):
    db, _ = database
    b, result = sample_result()
    assert save_run(db, b, copy.deepcopy(result), game(), "early", NOW)
    # Simulate the earlier deployment, whose archives contained props but did
    # not publish a preview dataset. Preserve original model and quote times.
    with db.writes():
        db.query("DELETE FROM dataset_rows WHERE dataset='prop_previews'")
        db.query("DELETE FROM dataset_manifest WHERE dataset='prop_previews'")
    later = NOW + timedelta(hours=1)
    assert publish_saved_early_props(db, b, [game()], db.runs(game()["Date"]), later) == 1
    row = db.rows("prop_previews")[0]
    assert row["Build At"] == row["Quote Observed At"] == NOW.isoformat()
    assert row["Market Line"] == "200" and row["Game Time"] == game()["Game Time"]
    assert not db.rows("prop_tracker") and not db.rows("prop_projections")
    assert len(db.runs(game()["Date"])) == 1
    assert publish_saved_early_props(db, b, [game()], db.runs(game()["Date"]), later) == 0


@pytest.mark.parametrize("blocked_by", ["started", "pregame", "manual"])
def test_archive_publication_never_changes_started_or_locked_games(database, blocked_by):
    db, _ = database
    b, result = sample_result()
    assert save_run(db, b, copy.deepcopy(result), game(), "early", NOW)
    with db.writes(): db.query("DELETE FROM dataset_rows WHERE dataset='prop_previews'")
    if blocked_by == "pregame":
        assert save_run(db, b, copy.deepcopy(result), game(), "pregame", NOW)
    elif blocked_by == "manual":
        with db.writes(): upsert_results(db, "prop_projections", result["props"], b.PROP_PROJECTION_COLUMNS, NOW)
    now = NOW + timedelta(hours=6 if blocked_by == "started" else 1)
    assert publish_saved_early_props(db, b, [game()], db.runs(game()["Date"]), now) == 0
    assert not db.rows("prop_previews")


def test_manual_games_and_elapsed_kickoffs_are_protected(database):
    db, _ = database
    b, result = sample_result()
    with db.writes(): upsert_results(db, "daily_slate", [{**result["slate"], "Notes": "Manual"}], b.SLATE_COLUMNS, NOW)
    assert not save_run(db, b, result, game(), "pregame", NOW)
    assert not db.runs(game()["Date"])
    assert db.rows("daily_slate")[0]["Notes"] == "Manual"
    assert not save_run(db, b, result, game(NOW - timedelta(minutes=1)), "early", NOW)


def test_result_updates_preserve_other_games_and_existing_audit_columns(database):
    db, conn = database
    b, result = sample_result()
    rows = [*result["prop_tracker"], {**result["prop_tracker"][0], "Game ID": "other", "Notes": "Preserve"}]
    upsert_results(db, "prop_tracker", rows, b.PROP_TRACKER_COLUMNS, NOW)
    row = db.rows("prop_tracker")[0]
    row["Result"] = "Win"
    upsert_results(db, "prop_tracker", [row], b.PROP_TRACKER_COLUMNS, NOW)
    assert len(db.rows("prop_tracker")) == 2
    assert db.rows("prop_tracker")[1]["Notes"] == "Preserve"
    before = conn.total_changes
    upsert_results(db, "prop_tracker", [row], b.PROP_TRACKER_COLUMNS, NOW)
    # The data rows are unchanged; bookkeeping touches only two bounded rows.
    assert conn.total_changes - before <= 2


def test_weekly_cache_roundtrip_and_incidental_write_guard(database):
    db, _ = database
    db.cache("week7", {"rows": [{"a": 1, "b": None}], "version": "test"}, NOW)
    assert db.cached("week7")[1]["rows"] == [{"a": 1, "b": None}]
    with pytest.raises(RuntimeError): db.query("DELETE FROM dataset_rows")


def test_stale_inputs_cannot_be_saved_after_a_cold_model_build(database):
    db, _ = database
    b, result = sample_result()
    result["provenance"]["depth_observed_at"] = (NOW - timedelta(minutes=16)).isoformat()
    with pytest.raises(SourceError): save_run(db, b, result, game(), "pregame", NOW)
    assert not db.rows("daily_slate") and not db.runs(game()["Date"])


def test_late_review_never_rewrites_the_locked_play(database):
    db, _ = database
    b, result = sample_result()
    assert not save_run(db, b, result, game(), "late", NOW)
    assert save_run(db, b, copy.deepcopy(result), game(), "pregame", NOW)
    locked = db.rows("prop_projections")
    result["props"][0]["Market Line"] = 999
    result["input_hash"] = "changed"
    assert save_run(db, b, result, game(), "late", NOW)
    assert db.rows("prop_projections") == locked
    assert db.runs(game()["Date"])[(game()["Game ID"], "late")]["input_hash"] == "changed"


def test_partial_final_save_rolls_back_all_datasets(database):
    db, conn = database
    b, result = sample_result()
    conn.execute("CREATE TRIGGER fail_props BEFORE INSERT ON dataset_rows WHEN NEW.dataset='prop_tracker' BEGIN SELECT RAISE(ABORT,'simulated failure'); END")
    with pytest.raises(sqlite3.IntegrityError): save_run(db, b, result, game(), "pregame", NOW)
    assert not db.rows("daily_slate") and not db.rows("prop_projections") and not db.runs(game()["Date"])


def test_schedule_shell_is_upgraded_without_duplicate_full_slate_game(database):
    db, conn = database
    b, result = sample_result()
    shell = {"Date": game()["Date"], "Game ID": "espn-event-123", "Away Team": "PIT", "Home Team": "NO", "Game": "PIT @ NO", "Model Version": "", "Notes": "Schedule-only shell"}
    upsert_results(db, "daily_slate", [shell], b.SLATE_COLUMNS, NOW)
    assert save_run(db, b, result, game(), "pregame", NOW)
    rows = db.rows("daily_slate")
    assert len(rows) == 1 and rows[0]["Game ID"] == game()["Game ID"]
    assert conn.execute("SELECT row_count FROM dataset_manifest WHERE dataset='daily_slate'").fetchone()[0] == 1


def test_public_schedule_sync_cannot_turn_our_preview_into_a_manual_lock(database):
    db, conn = database
    b, result = sample_result()
    result["slate"]["Model Version"] = "model|" + POLICY
    assert save_run(db, b, copy.deepcopy(result), game(), "early", NOW)
    conn.execute("UPDATE dataset_rows SET payload_json=json_remove(payload_json,'$.\"Build Policy\"','$.\"Build Phase\"','$.\"Build At\"') WHERE dataset='daily_slate'")
    assert save_run(db, b, result, game(), "pregame", NOW)


def test_targeted_core_loader_includes_replacements_beyond_wr3(monkeypatch):
    from builders import nfl_builder as b
    def entries(pos, count=1):
        return {"position": {"abbreviation": pos}, "athletes": [{"rank": i, "slot": i,
            "athlete": {"$ref": f"https://sports.core.api.espn.com/v2/sports/football/leagues/nfl/seasons/2035/athletes/{100*len(pos)+i}"}} for i in range(1, count+1)]}
    charts = [{"positions": {p: entries(p, 4 if p == "WR" else 1) for p in ("QB", "RB", "WR", "TE", "LT")}},
              {"positions": {p: entries(p) for p in ("DE", "DT", "CB", "FS")}}]
    calls = []
    def get(url, **kwargs):
        calls.append(url)
        payload = {"items": charts} if url.endswith("depthcharts") else {"displayName": "Test Player " + url.split("/")[-1], "status": {"name": "Active"}, "injuries": []}
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: payload)
    monkeypatch.setattr("builders.nfl_automation.requests.get", get)
    depth, _ = fetch_depth(b, {"PIT"}, 2035)
    assert len(depth[depth["pos_norm"] == "WR"]) == 4
    assert not any("v3" in c for c in calls)


def test_nfl_failure_does_not_skip_other_scheduled_sports(monkeypatch):
    from scripts import run_scheduled_builders as runner
    monkeypatch.setenv("NFL_AUTO_BUILDER_ENABLED", "1")
    monkeypatch.setenv("NCAAM_AUTO_BUILDER_ENABLED", "1")
    calls = []
    def run(argv, **kwargs):
        calls.append(argv[2])
        return SimpleNamespace(returncode=1 if argv[2].endswith("run_nfl_builder.py") else 0)
    monkeypatch.setattr(runner.subprocess, "run", run)
    assert runner.main() == 1
    assert [p.split("/")[-1] for p in calls] == ["run_nba_builder.py", "run_ncaam_builder.py", "run_nfl_builder.py", "run_ncaaf_builder.py"]


def test_public_yardage_regrading_cannot_revive_an_availability_hold():
    rows = pd.DataFrame([{"Player": name, "_play_probability": p, "Market Line": 100, "Projection": 200,
        "Probability Edge": .5, "Projection Edge": 100, "Over Odds": -110, "Under Odds": -110,
        "Grade": "Strong", "Track": True, "Pick": "Over 100", "Line Source": "RotoWire / draftkings"}
        for name, p in (("Unresolved", .65), ("Eligible", .9))])
    out = withhold_unavailable_quotes(rows, .9)
    assert out.iloc[0]["Grade"] == "Availability hold" and not out.iloc[0]["Track"]
    assert pd.isna(out.iloc[0]["Market Line"]) and pd.isna(out.iloc[0]["Probability Edge"])
    assert out.iloc[1]["Grade"] == "Strong" and out.iloc[1]["Market Line"] == 100


def test_large_archives_are_compressed_and_planning_reads_only_metadata(database):
    db, conn = database
    b, result = sample_result()
    result["large_evidence"] = [{"source": "checked input", "value": i % 10} for i in range(1000)]
    assert save_run(db, b, result, game(), "early", NOW)
    raw = conn.execute("SELECT payload_json FROM nfl_auto_runs").fetchone()[0]
    assert json.loads(raw)["codec"] == "zlib-base64"
    assert len(raw) < len(json.dumps(result)) / 2
    assert db.run_payload(game()["Game ID"], "early")["large_evidence"] == result["large_evidence"]
    assert "payload_json" not in db.runs(game()["Date"])[(game()["Game ID"], "early")]


def test_verified_nfl_time_revision_rebuilds_only_baseline_and_preserves_signed_runs(database):
    from shared.nfl_auto_storage import nfl_revision_baseline, save_revised_nfl_baseline
    db,conn=database
    g=game()
    common={"Date":g["Date"],"Game ID":g["Game ID"],"Away Team":g["Away Team"],"Home Team":g["Home Team"],"Game Time":g["Game Time"],"Build At":NOW.isoformat(),"Build Policy":POLICY,"Build Phase":"pregame"}
    result={"slate":{**common,"Projected Away":23,"Projected Home":24},"provenance":{"props":{"observed_at":NOW.isoformat()},"depth_observed_at":NOW.isoformat(),"game_market_observed_at":NOW.isoformat(),"inactives":{"observed_at":NOW.isoformat()}}}
    conn.execute("INSERT INTO dataset_rows(sport,dataset,row_index,payload_json,date_key,game_key) VALUES('NFL','daily_slate',1,?,?,?)",(json.dumps(common),g["Date"],g["Game ID"]))
    conn.execute("INSERT INTO dataset_rows(sport,dataset,row_index,payload_json,date_key,game_key) VALUES('NFL','bet_tracker',1,?,?,?)",(json.dumps({"Game ID":g["Game ID"],"Result":"Pending"}),g["Date"],g["Game ID"]))
    conn.execute("INSERT INTO nfl_auto_runs VALUES(?,?,?,?,?,?,?)",(g["Game ID"],"pregame",POLICY,g["Date"],NOW.isoformat(),"original",json.dumps({"original":"sealed"})))
    prior=db.rows("daily_slate")[0]
    raw=conn.execute("SELECT payload_json FROM dataset_rows WHERE dataset='daily_slate'").fetchone()[0]
    original=conn.execute("SELECT dataset,payload_json FROM dataset_rows WHERE dataset!='daily_slate' ORDER BY dataset,row_index").fetchall()
    runs=conn.execute("SELECT * FROM nfl_auto_runs").fetchall()
    moved={**g,"Game Time":(NOW+timedelta(hours=3)).isoformat(),"Verified Schedule":True,"ESPN Game ID":"401900123"}
    assert nfl_revision_baseline(moved,[prior],NOW)==(prior,"early")
    assert save_revised_nfl_baseline(db,copy.deepcopy(result),moved,prior,"early",NOW)
    new=db.rows("daily_slate")[0]
    assert new["Game Time"]==moved["Game Time"] and new["Fixture Revision"]
    assert conn.execute("SELECT original_json FROM nfl_fixture_build_revisions").fetchone()[0]==raw
    assert conn.execute("SELECT dataset,payload_json FROM dataset_rows WHERE dataset!='daily_slate' ORDER BY dataset,row_index").fetchall()==original
    assert conn.execute("SELECT * FROM nfl_auto_runs").fetchall()==runs
    assert not save_revised_nfl_baseline(db,copy.deepcopy(result),moved,prior,"early",NOW)
    assert nfl_revision_baseline({**moved,"Verified Schedule":False},[prior],NOW) is None
    assert nfl_revision_baseline(moved,[{**prior,"Build Policy":"manual"}],NOW) is None
    assert nfl_revision_baseline(moved,[{**prior,"Actual Away":"21"}],NOW) is None
    assert nfl_revision_baseline(moved,[new],NOW+timedelta(hours=2))==(new,"pregame")
    assert nfl_revision_baseline(moved,[new],NOW+timedelta(hours=2,minutes=51)) is None
    assert nfl_revision_baseline({**moved,"Away Score":"0","Home Score":"0"},[prior],NOW) is None


def test_adjacent_date_nfl_generation_preserves_signed_records_and_rejects_conflict(database):
    from shared.nfl_auto_storage import nfl_revision_baseline, save_revised_nfl_baseline
    db,conn=database
    g={**game(),"Verified Schedule":True,"ESPN Game ID":"401900123"}
    old=game(NOW-timedelta(days=1)+timedelta(hours=5))
    prior={"Date":old["Date"],"Game ID":g["Game ID"],"Away Team":g["Away Team"],"Home Team":g["Home Team"],"Game Time":old["Game Time"],"Build At":(NOW-timedelta(days=1)).isoformat(),"Build Policy":POLICY,"Build Phase":"pregame"}
    raw=json.dumps(prior)
    result={"slate":{**prior,"Projected Away":23,"Projected Home":24},"provenance":{"props":{"observed_at":NOW.isoformat()},"depth_observed_at":NOW.isoformat(),"game_market_observed_at":NOW.isoformat(),"inactives":{"observed_at":NOW.isoformat()}}}
    conn.execute("INSERT INTO dataset_rows(sport,dataset,row_index,payload_json,date_key,game_key) VALUES('NFL','daily_slate',1,?,?,?)",(raw,old["Date"],g["Game ID"]))
    conn.execute("INSERT INTO nfl_auto_runs VALUES(?,?,?,?,?,?,?)",(g["Game ID"],"pregame",POLICY,old["Date"],prior["Build At"],"original",json.dumps({"original":"sealed"})))
    signed=conn.execute("SELECT * FROM nfl_auto_runs").fetchall()
    assert nfl_revision_baseline(g,[prior],NOW)==(prior,"early")
    assert nfl_revision_baseline(g,[prior,{**prior,"Date":g["Date"]}],NOW) is None
    assert nfl_revision_baseline(g,[{**prior,"Actual Home":"7"}],NOW) is None
    assert nfl_revision_baseline(g,[{**prior,"Date":"2035-10-18"}],NOW) is None
    conn.execute("INSERT INTO dataset_rows(sport,dataset,row_index,payload_json,date_key,game_key) VALUES('NFL','daily_slate',222,?,?,?)",(json.dumps({"Game ID":g["Game ID"],"Result":"Final"}),g["Date"],g["Game ID"]))
    assert not save_revised_nfl_baseline(db,result,g,prior,"early",NOW)
    conn.execute("DELETE FROM dataset_rows WHERE dataset='daily_slate' AND row_index=222")
    assert save_revised_nfl_baseline(db,result,g,prior,"early",NOW)
    assert conn.execute("SELECT date_key,original_json FROM nfl_fixture_build_revisions").fetchone()==(old["Date"],raw)
    day,payload=conn.execute("SELECT date_key,payload_json FROM dataset_rows WHERE dataset='daily_slate'").fetchone()
    assert day==g["Date"] and json.loads(payload)["Date"]==g["Date"]
    assert conn.execute("SELECT * FROM nfl_auto_runs").fetchall()==signed
    assert not save_revised_nfl_baseline(db,result,g,prior,"early",NOW)


def test_exact_schedule_rest_corrects_only_verified_fixture_using_completed_previous_games():
    from builders.nfl_automation import normalize_game, verified_schedule_rest
    game=normalize_game({"Season":2026,"Week":17,"Game ID":"2026_17_BAL_CIN","Game Time":"2026-12-31T20:15:00-05:00","Away Team":"BAL","Home Team":"CIN","Away Rest":4,"Home Rest":4})
    game.update({"Verified Schedule":True,"ESPN Game ID":"401873156"})
    native={**game,"Home Rest":5}
    bal={"Season":2026,"Week":16,"Game ID":"2026_16_BAL_BUF","Game Date":"2026-12-27","Away Team":"BAL","Home Team":"BUF","Away Score":17,"Home Score":20}
    cin={"Season":2026,"Week":16,"Game ID":"2026_16_CIN_IND","Game Date":"2026-12-26","Away Team":"CIN","Home Team":"IND","Away Score":30,"Home Score":22}
    checked=verified_schedule_rest(game,[native,bal,cin])
    assert checked["Away Rest"]==4 and checked["Home Rest"]==5
    assert checked["Verified Rest"]["home"]["previous_game_id"]==cin["Game ID"]
    assert game["Home Rest"]==4  # never mutate the previously saved row
    assert verified_schedule_rest(game,[{**native,"Home Rest":4},bal,cin]) is None
    assert verified_schedule_rest(game,[native,bal,{**cin,"Home Score":""}]) is None
    assert verified_schedule_rest(game,[native,native,bal,cin]) is None
    assert verified_schedule_rest(game,[{**native,"Home Team":"CLE"},bal,cin]) is None
    assert verified_schedule_rest({**game,"Verified Schedule":False},[native,bal,cin]) is None
