#!/usr/bin/env python3
"""Reuse the Render cron for isolated builders and a bounded exact-game recovery pass."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from shared import game_recovery as recovery

CHILD_FLAG = "EZPZ_SCHEDULED_BUILDER_CHILD"
RECOVERY_MAX_SECONDS = 180
RECOVERY_MAX_GAMES = 6
RECOVERY_MAX_PER_SPORT = 3


def emit(event, **fields):
    print(json.dumps({"event": event, **fields}), flush=True)


def run_child(script, args, env, timeout):
    try:
        return subprocess.run([sys.executable, "-u", str(ROOT / "scripts" / script), *args],
                              env=env, timeout=timeout, check=False).returncode
    except subprocess.TimeoutExpired:
        return 124
    except OSError:
        return 126


def recover(spool, jobs, env):
    rows = recovery.read_spool(spool)
    incidents = recovery.unresolved(rows, "initial")
    if not incidents:
        return 0
    scripts = {sport: script for sport,script,_ in jobs}
    now = datetime.now(timezone.utc)
    def priority(item):
        values = item[1]
        tips = [recovery.utc(v["tipoff"]) for v in values if v["tipoff"]]
        return min((t for t in tips if t is not None), default=datetime.max.replace(tzinfo=timezone.utc))
    # All ordinary sports have already run, so this cannot delay an unrelated
    # game's first attempt. Keep one bounded recheck per exact fixture, earliest
    # tip first. A missing/expired identity is not trusted as a candidate.
    grouped = {}
    spent = 0
    unresolved = 0
    for (sport,gid), events in sorted(incidents.items(),key=priority):
        tip = priority(((sport,gid), events))
        actionable = any(e["hard"] or e["near_tip"] for e in events)
        if tip <= now:
            emit("game_recovery_expired",sport=sport,game_id=gid,category=events[0]["category"])
            unresolved += int(actionable)
            continue
        # A corrupted immutable forecast or failed grade is not repaired by
        # replacing a sealed record; let the investigator inspect it instead.
        if any(e["event"] in {"forecast_history_rejected","spread_grade_unavailable","matchup_grade_unavailable"} for e in events):
            emit("game_recovery_escalated",sport=sport,game_id=gid,category=events[0]["category"],
                 reason="immutable history or independent grade needs investigation")
            unresolved += int(actionable)
            continue
        if sport not in scripts or spent >= RECOVERY_MAX_GAMES or len(grouped.get(sport, [])) >= RECOVERY_MAX_PER_SPORT:
            emit("game_recovery_deferred",sport=sport,game_id=gid,category=events[0]["category"],reason="bounded recovery budget")
            unresolved += int(actionable)
            continue
        grouped.setdefault(sport, []).append((gid, events))
        spent += 1
    start = time.monotonic()
    for sport, targets in grouped.items():
        ids = [gid for gid,_ in targets]
        remaining = RECOVERY_MAX_SECONDS-(time.monotonic()-start)
        child_env = dict(env, **{recovery.RETRY:"1"})
        if sport == "NCAAM":
            child_env["NCAAM_AUTO_BUILDER_ENABLED"] = "1"
        if remaining < 10:
            code = 124
        else:
            emit("game_recovery_started",sport=sport,game_ids=ids,mode="fresh exact-game validated recheck")
            code = run_child(scripts[sport], ["--commit", *[part for gid in ids for part in ("--game-id",gid)]],
                             child_env, min(90, remaining))
        latest = [r for r in recovery.read_spool(spool) if r["sport"] == sport and r["attempt"] == "retry"]
        for gid, events in targets:
            observed = [r for r in latest if gid in {r["game_id"],r.get("alias")}]
            saved = any(r["status"] == "saved" for r in observed)
            blocked = any(r["status"] == "blocked" for r in observed)
            # A completed process, a skipped game, or a computed dry result
            # alone is not a recovered save. The original hard failure is
            # separately visible even when recovery succeeds.
            recovered = saved and not blocked
            emit("game_recovery_resolved" if recovered else "game_recovery_escalated",
                 sport=sport,game_id=gid,category=events[0]["category"],retry_exit_code=code,
                 verified_saved=saved,reason="validated saved receipt" if recovered else "no verified saved receipt after bounded retry")
            if not recovered and any(e["hard"] or e["near_tip"] for e in events):
                unresolved += 1
    return unresolved


def main():
    with tempfile.TemporaryDirectory(prefix="ezpz-recovery-") as temp:
        spool = str(Path(temp)/"incidents.jsonl")
        env = dict(os.environ, **{CHILD_FLAG:"1", recovery.SPOOL:spool, recovery.RETRY:"0"})
        failures = 0
        # The quick NBA job goes first so cold NCAAF inputs cannot delay NBA.
        jobs = [("NBA","run_nba_builder.py",480)]
        if os.getenv("NCAAM_AUTO_BUILDER_ENABLED","1").lower() in {"1","true","yes"}:
            jobs.append(("NCAAM","run_ncaam_builder.py",240))
        if (os.getenv("NFL_AUTO_BUILDER_ENABLED","").lower() in {"1","true","yes"}
                or os.getenv("NFL_AUTO_DIAGNOSTIC_UNTIL","").strip()):
            jobs.append(("NFL","run_nfl_builder.py",900))
        jobs.append(("NCAAF","run_ncaaf_builder.py",900))
        stop = threading.Event()
        investigator = threading.Thread(target=recovery.investigate_spool,args=(spool,stop),
                                        kwargs={"max_games":RECOVERY_MAX_GAMES},daemon=True)
        investigator.start()
        try:
            for sport, script, timeout in jobs:
                args = ["--commit"]
                if sport in {"NCAAF","NCAAM"}:
                    args += ["--limit","200" if sport == "NCAAM" else "100"]
                code = run_child(script,args,dict(env,NCAAM_AUTO_BUILDER_ENABLED="1") if sport=="NCAAM" else env,timeout)
                failures += int(code != 0)
                emit("scheduled_builder_finished",sport=sport,exit_code=code)
            unresolved = recover(spool,jobs,env)
        finally:
            stop.set()
            # Diagnostics must not extend cron runtime or delay a healthy build.
            investigator.join(timeout=0.1)
        # Preserve original exit semantics, and expose unresolved hard/near-tip
        # incidents to existing Render failure alert + investigation workflow.
        return int(bool(failures or unresolved))


if __name__ == "__main__":
    raise SystemExit(main())
