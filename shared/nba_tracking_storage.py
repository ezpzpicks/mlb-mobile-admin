"""Append-only NBA research tables using the existing Turso connection.

No public pick/slate dataset is touched. Unique constraints make a second lock
for the same game/model version a no-op across sessions and concurrent clicks.
"""
from __future__ import annotations

import json

from builders.nba_model import InputError
from builders.nba_tracking import LOCK_SCHEMA, RESULT_SCHEMA, unique_predictions, verify_record


def _backend():
    from shared import turso_storage as db
    if not db.is_turso_ready():
        raise InputError("NBA tracking storage is unavailable. The prediction was not saved; download the snapshot for review.")
    return db


def _init(db):
    db._execute("CREATE TABLE IF NOT EXISTS nba_research_predictions (record_id TEXT PRIMARY KEY, experiment_id TEXT NOT NULL, model_version TEXT NOT NULL, game_id TEXT NOT NULL, locked_at TEXT NOT NULL, payload_json TEXT NOT NULL, UNIQUE(experiment_id,model_version,game_id))")
    db._execute("CREATE TABLE IF NOT EXISTS nba_research_results (observation_id TEXT PRIMARY KEY, game_id TEXT NOT NULL, observed_at TEXT NOT NULL, payload_json TEXT NOT NULL)")
    db._execute("CREATE INDEX IF NOT EXISTS nba_research_predictions_by_time ON nba_research_predictions(locked_at,game_id)")
    db._execute("CREATE INDEX IF NOT EXISTS nba_research_results_by_game ON nba_research_results(game_id,observed_at DESC)")


def initialize_tracking():
    _init(_backend())


def _init_rolling(db):
    db._execute("CREATE TABLE IF NOT EXISTS nba_rolling_forecasts (record_id TEXT PRIMARY KEY, date_key TEXT NOT NULL, game_id TEXT NOT NULL, saved_at TEXT NOT NULL, payload_json TEXT NOT NULL)")
    db._execute("CREATE INDEX IF NOT EXISTS nba_rolling_by_date ON nba_rolling_forecasts(date_key, game_id, saved_at)")
    db._execute("CREATE TABLE IF NOT EXISTS nba_rolling_impacts (month TEXT PRIMARY KEY, payload_json TEXT NOT NULL)")


def read_rolling(date_key):
    db = _backend()
    rows = _read_if_initialized(db,"SELECT payload_json FROM nba_rolling_forecasts WHERE date_key="+db._sql_text(date_key)+" ORDER BY saved_at, record_id")
    return [json.loads(row["payload_json"]) for row in rows]


def save_rolling(record):
    db = _backend()
    _init_rolling(db)
    q = db._sql_text
    values = ",".join(q(x) for x in (record["recordId"],record["date"],record["gameId"]))
    sql = ("INSERT INTO nba_rolling_forecasts(record_id,date_key,game_id,saved_at,payload_json) SELECT "
           + values + ",strftime('%Y-%m-%dT%H:%M:%fZ','now')," + q(_payload(record))
           + " WHERE julianday('now')<julianday("+q(record["tipoff"])+") ON CONFLICT DO NOTHING RETURNING record_id")
    return bool(db._result_rows(db._execute(sql)))


def read_rolling_impact(month):
    db = _backend()
    rows = _read_if_initialized(db,"SELECT payload_json FROM nba_rolling_impacts WHERE month="+db._sql_text(month))
    return json.loads(rows[0]["payload_json"]) if rows else None


def save_rolling_impact(value):
    db = _backend()
    _init_rolling(db)
    db._execute("INSERT INTO nba_rolling_impacts(month,payload_json) VALUES ("+db._sql_text(value["month"])+","+db._sql_text(_payload(value))+") ON CONFLICT DO NOTHING")


def _read_if_initialized(db, sql):
    try:
        return db._result_rows(db._execute(sql))
    except Exception as exc:
        if "no such table" in str(exc).lower():
            return []
        raise


def prediction_keys(game_ids, model_versions):
    """Bounded indexed key read; do not load season-sized forecast archives."""
    if not game_ids or not model_versions:
        return set()
    db = _backend()
    q = db._sql_text
    rows = _read_if_initialized(db, "SELECT game_id,model_version FROM nba_research_predictions "
        "WHERE experiment_id=" + q("nba-2026-27-prospective-v1") + " AND model_version IN (" +
        ",".join(q(v) for v in model_versions) + ") AND game_id IN (" + ",".join(q(v) for v in game_ids) + ")")
    return {(r["game_id"], r["model_version"]) for r in rows}


def latest_observation(game_id):
    db = _backend()
    rows = _read_if_initialized(db, "SELECT payload_json FROM nba_research_results WHERE game_id=" +
        db._sql_text(game_id) + " ORDER BY observed_at DESC,observation_id DESC LIMIT 1")
    if not rows:
        return None
    observation = json.loads(rows[0]["payload_json"])
    verify_record(observation, RESULT_SCHEMA)
    return observation


def pending_game_ids(since, *, seed_records=()):
    """Only recent, unsettled IDs; finished games do not get polled forever."""
    db = _backend()
    rows = _read_if_initialized(db, "SELECT DISTINCT p.game_id FROM nba_research_predictions p "
        "WHERE p.locked_at>=" + db._sql_text(since) + " AND COALESCE((SELECT "
        "json_extract(r.payload_json,'$.game.status') FROM nba_research_results r "
        "WHERE r.game_id=p.game_id ORDER BY r.observed_at DESC,r.observation_id DESC LIMIT 1),'')!='STATUS_FINAL'")
    pending = {r["game_id"] for r in rows}
    for record in seed_records:
        verify_record(record, LOCK_SCHEMA)
        if record["locked_at"] >= since:
            last = latest_observation(record["game_id"])
            if last is None or last["game"]["status"] != "STATUS_FINAL":
                pending.add(record["game_id"])
    return sorted(pending)


def save_observation_if_changed(record):
    """Do not rewrite identical scores/boxes just for a new retrieval time."""
    verify_record(record, RESULT_SCHEMA)
    previous = latest_observation(record["game_id"])
    def facts(value):
        return {"game": {k: v for k, v in value["game"].items() if k != "source"},
                "box_minutes": value.get("box_minutes"), "box_error": value.get("box_error", "")}
    if previous is not None and facts(previous) == facts(record):
        return False
    return save_observation(record)


def _payload(value):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if len(raw.encode()) > 2_000_000:
        raise InputError("NBA tracking record exceeds the storage size limit.")
    return raw


def save_prediction(record: dict) -> tuple[dict, bool]:
    verify_record(record, LOCK_SCHEMA)
    db = _backend()
    _init(db)
    values = [record[k] for k in ("record_id", "experiment_id", "model_version", "game_id", "locked_at")]
    values.append(_payload(record))
    sql = "INSERT INTO nba_research_predictions (record_id,experiment_id,model_version,game_id,locked_at,payload_json) SELECT " + ",".join(db._sql_text(v) for v in values) + " WHERE julianday('now')<julianday(" + db._sql_text(record['tipoff']) + ") ON CONFLICT DO NOTHING RETURNING record_id"
    inserted = bool(db._result_rows(db._execute(sql)))
    rows = db._result_rows(db._execute("SELECT payload_json FROM nba_research_predictions WHERE record_id=" + db._sql_text(record["record_id"])))
    if len(rows) != 1:
        raise InputError("NBA tracking save could not be verified or tipoff passed before the database write. Refresh the tracker before retrying.")
    saved = json.loads(rows[0]["payload_json"])
    verify_record(saved, LOCK_SCHEMA)
    return saved, inserted


def save_observation(record: dict) -> bool:
    verify_record(record, RESULT_SCHEMA)
    db = _backend()
    _init(db)
    values = [record[k] for k in ("observation_id", "game_id", "observed_at")]
    values.append(_payload(record))
    sql = "INSERT INTO nba_research_results (observation_id,game_id,observed_at,payload_json) VALUES (" + ",".join(db._sql_text(v) for v in values) + ") ON CONFLICT DO NOTHING RETURNING observation_id"
    return bool(db._result_rows(db._execute(sql)))


def load_ledger(*, seed_records=()) -> tuple[list[dict], list[dict]]:
    db = _backend()
    _init(db)
    predictions = [json.loads(r["payload_json"]) for r in db._result_rows(db._execute("SELECT payload_json FROM nba_research_predictions ORDER BY locked_at,record_id"))]
    observations = [json.loads(r["payload_json"]) for r in db._result_rows(db._execute("SELECT payload_json FROM nba_research_results ORDER BY observed_at,observation_id"))]
    for o in observations:
        verify_record(o, RESULT_SCHEMA)
    return unique_predictions([*seed_records, *predictions]), observations


def combined_history_ids(date_key, games=None):
    """Return current-generation history IDs; the same tip can recur."""
    db = _backend()
    q = db._sql_text
    rows = _read_if_initialized(db,"SELECT game_id,tipoff,'' AS fixture_revision FROM nba_combined_spread_history WHERE date_key="+q(date_key))
    if games is None:
        return {r["game_id"] for r in rows}
    rows += _read_if_initialized(db,"SELECT game_id,tipoff,fixture_revision FROM nba_combined_spread_history_revisions WHERE date_key="+q(date_key))
    from builders.nba_model import timestamp
    tips = {g["game_id"]:timestamp(g["tipoff"],"tipoff") for g in games}
    if not tips: return set()
    scheduled = db._result_rows(db._execute("SELECT payload_json FROM dataset_rows WHERE sport='NBA' AND dataset='schedule' AND date_key="+q(date_key)+" AND game_key IN ("+",".join(q(date_key+"|nba|"+g) for g in tips)+")"))
    revisions={}
    for saved in scheduled:
        try:
            game=json.loads(saved["payload_json"])
            gid=game["Game ID"]
            if gid in tips and timestamp(game["Game Time"],"tipoff")==tips[gid]:
                revisions[gid]=game.get("Fixture Revision","")
        except (KeyError,ValueError,TypeError):
            continue
    return {r["game_id"] for r in rows if r["game_id"] in tips and timestamp(r["tipoff"],"tipoff")==tips[r["game_id"]]
            and r["fixture_revision"]==revisions.get(r["game_id"],"")}


def revised_combined_history(game, day, now):
    """Rebind immutable prior-day history to a corroborated same-date tip.
    Never copy a market quote, report, or prediction from the prior fixture.
    The original history and source observation remain visible in storage.
    """
    from builders.nba_model import timestamp
    db = _backend()
    q = db._sql_text
    gid, tip = game["game_id"], timestamp(game["tipoff"],"tipoff")
    if game["status"]!="STATUS_SCHEDULED" or game["completed"] or not game["time_valid"] or tip<=now:
        return None
    rows = db._result_rows(db._execute("SELECT payload_json FROM dataset_rows WHERE sport='NBA' AND dataset='schedule' AND date_key="+q(day)+" AND game_key="+q(day+"|nba|"+gid)))
    if len(rows)!=1: return None
    schedule=json.loads(rows[0]["payload_json"])
    revision=schedule.get("Fixture Revision")
    if not revision or schedule.get("Source")!="ESPN NBA schedule; ScoresAndOdds market lines" or schedule.get("Status")!="STATUS_SCHEDULED" or schedule.get("Completed")!="FALSE" or timestamp(schedule["Game Time"],"tipoff")!=tip:
        return None
    if any(schedule.get(side.title()+" Team ID")!=game[side]["espn_team_id"] for side in ("away","home")):
        return None
    previous=_read_if_initialized(db,"SELECT payload_json FROM nba_combined_spread_history WHERE date_key="+q(day)+" AND game_id="+q(gid))
    if len(previous)!=1:return None
    record=json.loads(previous[0]["payload_json"])
    if (record.get("schema")!="nba-combined-history-v1" or record.get("date")!=day or record.get("gameId")!=gid
        or record.get("through","")>=day or not record.get("history") or not record.get("rating")
        or record.get("venue")!=("neutral" if game["neutral_site"] else "home")
        or any(record.get(side+"Id")!=game[side]["espn_team_id"] for side in ("away","home"))
        or timestamp(record["observedAt"],"history observation")>now
        or timestamp(schedule["Fixture Revision At"],"revision observation")>now):
        return None
    return {**record,"tipoff":tip.isoformat(),"observedAt":now.isoformat(timespec="milliseconds"),
            "fixtureRevision":revision,"revisionObservedAt":schedule["Fixture Revision At"],
            "priorTipoff":record["tipoff"],"priorHistoryObservedAt":record["observedAt"]}


def save_combined_history(row):
    db = _backend()
    q = db._sql_text
    db._execute("CREATE TABLE IF NOT EXISTS nba_combined_spread_history "
                "(date_key TEXT NOT NULL, game_id TEXT NOT NULL, tipoff TEXT NOT NULL, observed_at TEXT NOT NULL, "
                "payload_json TEXT NOT NULL, PRIMARY KEY(date_key,game_id))")
    fields=("date","gameId","tipoff","observedAt")
    table="nba_combined_spread_history"
    guard=""
    if row.get("fixtureRevision"):
        table="nba_combined_spread_history_revisions"
        db._execute("CREATE TABLE IF NOT EXISTS "+table+" (date_key TEXT NOT NULL, game_id TEXT NOT NULL, tipoff TEXT NOT NULL, observed_at TEXT NOT NULL, payload_json TEXT NOT NULL, fixture_revision TEXT NOT NULL, PRIMARY KEY(date_key,game_id,fixture_revision))")
        guard=(" AND EXISTS(SELECT 1 FROM dataset_rows WHERE sport='NBA' AND dataset='schedule' AND date_key="+q(row["date"])
               +" AND game_key="+q(row["date"]+"|nba|"+row["gameId"])
               +" AND json_extract(payload_json,'$.Status')='STATUS_SCHEDULED' AND json_extract(payload_json,'$.Completed')='FALSE'"
               +" AND json_extract(payload_json,'$.\"Fixture Revision\"')="+q(row["fixtureRevision"])
               +" AND julianday(json_extract(payload_json,'$.\"Game Time\"'))=julianday("+q(row["tipoff"])+"))")
    sql=("INSERT INTO "+table+"(date_key,game_id,tipoff,observed_at,payload_json"+(",fixture_revision" if row.get("fixtureRevision") else "")+") SELECT "
         +",".join(q(row[k]) for k in fields)+","+q(_payload(row))+(","+q(row["fixtureRevision"]) if row.get("fixtureRevision") else "")+" WHERE julianday("+q(row["observedAt"])+")<=julianday('now')"
         +" AND julianday('now')<julianday("+q(row["tipoff"])+")"+guard+" ON CONFLICT DO NOTHING RETURNING game_id")
    return bool(db._result_rows(db._execute(sql)))
