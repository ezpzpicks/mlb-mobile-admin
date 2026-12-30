"""Date-indexed NCAAM reads and atomic, idempotent forecast saves."""
from __future__ import annotations

from datetime import date, timedelta
import json
import math

SPORT = "NCAAM"
FORECASTS = "ncaam_model_forecasts"
RATINGS = "ncaam_rating_inputs"
MATCHUP_GRADES = "ncaam_matchup_total_grades"
SPREAD_GRADES = "ncaam_matchup_spread_grades"


def rows(db, dataset, day):
    q = db._sql_text
    data = db._result_rows(db._execute(
        f"SELECT payload_json FROM dataset_rows WHERE sport='NCAAM' AND dataset={q(dataset)} AND date_key={q(day)}"))
    return [json.loads(row["payload_json"]) for row in data]


def rows_for_keys(db, dataset, keys):
    """One bounded indexed read for requested team rosters."""
    if not keys: return []
    if len(set(keys)) > 400: raise ValueError('Too many NCAAM input keys.')
    q = db._sql_text
    data = db._result_rows(db._execute(
        f"SELECT payload_json FROM dataset_rows WHERE sport='NCAAM' AND dataset={q(dataset)} AND date_key IN ({','.join(q(key) for key in sorted(set(keys)))})"))
    return [json.loads(row['payload_json']) for row in data]


def settled_base_context(db, team_ids, *, first_day, day, season, as_of, reference_version, revised_version):
    """Read one pregame base per prior Division I final for the requested teams."""
    # Native schedule, forecast and snapshot keys share the form
    # date|ncaam|event. Bound server work by one slate per read. Never
    # substitute incomplete history after a read failure.
    result = []
    slate_day = date.fromisoformat(first_day)
    end = date.fromisoformat(day)
    while slate_day < end and team_ids:
        key = slate_day.isoformat()
        try:
            result.extend(_settled_base_context_day(
                db, team_ids, key=key, season=season, as_of=as_of,
                reference_version=reference_version, revised_version=revised_version,
            ))
        except Exception as exc:
            raise RuntimeError(f"NCAAM settled history read failed for {key}: {exc}") from exc
        slate_day += timedelta(days=1)
    return result


def _settled_base_context_day(db, team_ids, *, key, season, as_of, reference_version, revised_version):
    q = db._sql_text
    teams = ','.join(q(team) for team in sorted(team_ids))
    dates = f"date_key={q(key)}"
    # Materialize the small requested-final set first and parse only related
    # documents. Joining date-ranged raw rows otherwise allows repeated range
    # scans and repeated JSON parsing as recent market snapshots accumulate.
    sql = f"""
      WITH final_candidates AS MATERIALIZED (
        SELECT game_key, date_key, payload_json AS g,
          json_extract(payload_json,'$."Away Team ID"') AS away_id,
          json_extract(payload_json,'$."Home Team ID"') AS home_id,
          julianday(json_extract(payload_json,'$."Game Time"')) AS tip,
          julianday(json_extract(payload_json,'$."Result Updated"')) AS observed
        FROM dataset_rows WHERE sport='NCAAM' AND dataset='schedule' AND {dates}
          AND json_extract(payload_json,'$.Status')='STATUS_FINAL'
          AND json_extract(payload_json,'$.Completed')='TRUE'
          AND json_extract(payload_json,'$.Source')='ESPN NCAAM schedule; ScoresAndOdds market lines'
          AND json_extract(payload_json,'$.Season')={q(season)}
      ), finals AS MATERIALIZED (
        SELECT * FROM final_candidates
        WHERE (away_id IN ({teams}) OR home_id IN ({teams}))
          AND tip < observed AND observed <= julianday({q(as_of)})
      ), frozen_docs AS MATERIALIZED (
        SELECT game_key, json_extract(payload_json,'$."Details JSON"') AS doc
        FROM dataset_rows WHERE sport='NCAAM' AND dataset='ncaam_market_projection_updates' AND {dates}
          AND game_key IN (SELECT game_key FROM finals)
      ), frozen AS MATERIALIZED (
        SELECT f.game_key, min(julianday(json_extract(d.doc,'$.market_tracking.decision_as_of'))) AS cutoff
        FROM frozen_docs d JOIN finals f ON f.game_key=d.game_key
        WHERE json_extract(d.doc,'$.market_tracking.final_pregame')=1
          AND (coalesce(json_extract(f.g,'$."Fixture Revision"'),'')='' OR
            (julianday(json_extract(d.doc,'$.tipoff'))=f.tip
              AND json_extract(d.doc,'$.fixture_revision')=json_extract(f.g,'$."Fixture Revision"')
              AND json_extract(d.doc,'$.fixture_venue_id')=json_extract(f.g,'$."Venue ID"')
              AND json_extract(d.doc,'$.neutral_site')=CASE json_extract(f.g,'$."Neutral Site"') WHEN 'true' THEN 1 WHEN 'false' THEN 0 ELSE -2 END))
        GROUP BY f.game_key
      ), forecast_docs AS MATERIALIZED (
        SELECT game_key, row_index, json_extract(payload_json,'$."Details JSON"') AS doc
        FROM dataset_rows WHERE sport='NCAAM' AND dataset={q(FORECASTS)} AND {dates}
          AND game_key IN (SELECT game_key FROM finals)
      ), ranked AS (
        SELECT g, away_id, home_id, games.date_key AS day,
          coalesce(json_extract(doc,'$.matchup_projection.base_revision.reference'),
            json_extract(doc,'$.matchup_projection')) AS ref,
          row_number() OVER (PARTITION BY games.game_key
            ORDER BY julianday(json_extract(doc,'$.lockedAt')) DESC, forecasts.row_index DESC) AS position
        FROM finals games JOIN forecast_docs forecasts ON forecasts.game_key=games.game_key
        LEFT JOIN frozen ON frozen.game_key=games.game_key
        WHERE julianday(json_extract(doc,'$.tipoff'))=tip
          AND (coalesce(json_extract(g,'$."Fixture Revision"'),'')='' OR
            (json_extract(doc,'$.fixture_revision')=json_extract(g,'$."Fixture Revision"')
              AND json_extract(doc,'$.fixture_venue_id')=json_extract(g,'$."Venue ID"')
              AND json_extract(doc,'$.neutral_site')=CASE json_extract(g,'$."Neutral Site"') WHEN 'true' THEN 1 WHEN 'false' THEN 0 ELSE -2 END
              AND julianday(json_extract(doc,'$.schedule_observed_at'))>=julianday(json_extract(g,'$."Fixture Revision At"'))))
          AND julianday(json_extract(doc,'$.lockedAt'))<tip
          AND julianday(json_extract(doc,'$.lockedAt'))<=coalesce(frozen.cutoff,tip)
          AND json_extract(doc,'$.gameId')=json_extract(g,'$."Game ID"')
          AND json_extract(doc,'$.phase') IN ('early','pregame')
          AND json_extract(doc,'$.modelVersion') IN ({q(reference_version)},{q(revised_version)})
          AND json_extract(doc,'$.away_team')=json_extract(g,'$."Away Team"')
          AND json_extract(doc,'$.home_team')=json_extract(g,'$."Home Team"')
      )
      SELECT day,away_id,home_id,
        json_extract(g,'$."Home Score"') AS home_score,
        json_extract(g,'$."Away Score"') AS away_score,
        json_extract(ref,'$.margin') AS reference_margin,
        json_extract(ref,'$.possessions') AS reference_pace,
        json_extract(ref,'$.team_inputs') AS team_inputs
      FROM ranked WHERE position=1 AND json_extract(ref,'$.model_version')={q(reference_version)}
    """
    results = []
    for row in db._result_rows(db._execute(sql)):
        try:
            home_score, away_score = int(row['home_score']), int(row['away_score'])
            pace, margin = float(row['reference_pace']), float(row['reference_margin'])
            inputs = json.loads(row['team_inputs'])
            values = [inputs[side][field] for side in ('away', 'home') for field in ('offense', 'defense', 'tempo')]
        except (KeyError, TypeError, ValueError):
            continue
        if (home_score > 0 and away_score > 0 and home_score != away_score and 45 < pace < 95
            and row['away_id'].isdigit() and row['home_id'].isdigit() and row['away_id'] != row['home_id']
            and all(type(value) in (int, float) and math.isfinite(value) for value in [margin, *values])):
            results.append(dict(day=row['day'], away_id=row['away_id'], home_id=row['home_id'],
                actual_margin=home_score-away_score, reference_margin=margin,
                reference_pace=pace, team_inputs=inputs))
    return results


def upsert(db, dataset, row, *, immutable=False):
    """The transaction protects stable positions and the first saved forecast."""
    upsert_many(db, [(dataset, row, immutable)])


def upsert_many(db, entries):
    """Save a forecast and its grade together; retain immutable capture identities."""
    if not entries:
        return
    q = db._sql_text
    statements = []
    manifests = {}
    for dataset, row, immutable in entries:
        identity = (f"sport='NCAAM' AND dataset={q(dataset)} AND date_key={q(row['Date'])} "
                    f"AND game_key={q(row['Game Key'])} AND market={q(row.get('Market', ''))} AND selection={q(row.get('Selection', ''))}")
        payload = json.dumps(row, sort_keys=True, separators=(",", ":"))
        values = [q(SPORT), q(dataset), f"(SELECT COALESCE(MAX(row_index),0)+1 FROM dataset_rows WHERE sport='NCAAM' AND dataset={q(dataset)})",
                  q(payload), "''", q(row["Date"]), q(row["Game Key"]), q(row.get("Game", "")), q(row.get("Market", "")),
                  q(row.get("Selection", "")), q(row.get("Result", "")), q(row.get("Snapshot Time ET", "")), q(row.get("Updated At", ""))]
        statements.append(f"INSERT INTO dataset_rows (sport,dataset,row_index,payload_json,source_hash,date_key,game_key,game,market,selection,result,snapshot_time,imported_at) SELECT {','.join(values)} WHERE NOT EXISTS (SELECT 1 FROM dataset_rows WHERE {identity})")
        if not immutable:
            statements.append(f"UPDATE dataset_rows SET payload_json={q(payload)}, imported_at={q(row.get('Updated At', ''))} WHERE {identity} AND payload_json!={q(payload)}")
        manifests[dataset] = row
    for dataset, row in manifests.items():
        statements.append(f"INSERT INTO dataset_manifest (sport,dataset,source_workbook,source_worksheet,headers_json,row_count,imported_at,source_kind) VALUES ('NCAAM',{q(dataset)},'turso-native',{q(dataset)},{q(json.dumps(list(row)))},(SELECT COALESCE(MAX(row_index),0) FROM dataset_rows WHERE sport='NCAAM' AND dataset={q(dataset)}),{q(row.get('Updated At',''))},'turso') ON CONFLICT(sport,dataset) DO UPDATE SET row_count=excluded.row_count,headers_json=excluded.headers_json,imported_at=excluded.imported_at")
    # Hrana sequences stop on error. Closing an uncommitted stream rolls back.
    db._pipeline([{"type": "sequence", "sql": ";\n".join(["BEGIN IMMEDIATE", *statements, "COMMIT"])}])
