"""Exercise the actual Render dispatcher and restricted target selectors."""
from datetime import datetime, timezone, timedelta
import json
from pathlib import Path
from types import SimpleNamespace
import pytest
from scripts import run_scheduled_builders as runner
from shared import game_recovery as recovery


def emit_into(env, sport, event, **kw):
    # Simulate a child write through the same production capture function.
    from unittest.mock import patch
    with patch.dict("os.environ", {recovery.SPOOL:env[recovery.SPOOL],recovery.RETRY:env[recovery.RETRY]}):
        recovery.capture(sport,event,kw)


def test_dispatcher_completes_healthy_sports_before_exact_repair(monkeypatch,capsys):
    monkeypatch.setenv("NFL_AUTO_BUILDER_ENABLED","1")
    monkeypatch.setenv("NCAAM_AUTO_BUILDER_ENABLED","1")
    calls=[]
    tip=(datetime.now(timezone.utc)+timedelta(minutes=45)).isoformat()
    def fake(argv,**kwargs):
        script=Path(argv[2]).name
        env=kwargs["env"]
        calls.append((script,argv[3:]))
        if "--game-id" not in argv:
            if script=="run_ncaam_builder.py":
                emit_into(env,"NCAAM","game_failed",game_id="101",tipoff=tip,error="source timeout")
                emit_into(env,"NCAAM","game_failed",game_id="101",tipoff=tip,error="source timeout")
                emit_into(env,"NCAAM","built",game_id="102",saved=True)
            elif script=="run_nfl_builder.py":
                emit_into(env,"NFL","waiting_for_market",game_id="2026_17_BUF_DEN",kickoff=tip)
            return SimpleNamespace(returncode=0)
        if script=="run_ncaam_builder.py":
            assert argv[3:]==["--commit","--game-id","101"]
            emit_into(env,"NCAAM","built",game_id="101",saved=True)
        elif script=="run_nfl_builder.py":
            assert argv[3:]==["--commit","--game-id","2026_17_BUF_DEN"]
            emit_into(env,"NFL","evaluated",game_id="2026_17_BUF_DEN",saved=True)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(runner.subprocess,"run",fake)
    assert runner.main()==0
    assert [v[0] for v in calls[:4]]==["run_nba_builder.py","run_ncaam_builder.py","run_nfl_builder.py","run_ncaaf_builder.py"]
    assert len(calls)==6
    logs=[json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert {v["game_id"] for v in logs if v["event"]=="game_recovery_resolved"}=={"101","2026_17_BUF_DEN"}
    assert not any("102" in args for _,args in calls)


def test_persistent_missing_input_not_a_success_or_pass(monkeypatch,capsys):
    monkeypatch.setenv("NCAAM_AUTO_BUILDER_ENABLED","1")
    tip=(datetime.now(timezone.utc)+timedelta(minutes=20)).isoformat()
    def fake(argv,**kwargs):
        if Path(argv[2]).name=="run_nba_builder.py":
            emit_into(kwargs["env"],"NBA","waiting_for_market",game_id="123",tipoff=tip,reason="missing pairing")
        # Even an ostensibly successful child does not mean a recovered game.
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(runner.subprocess,"run",fake)
    assert runner.main()==1
    logs=[json.loads(line) for line in capsys.readouterr().out.splitlines()]
    escalated=[r for r in logs if r["event"]=="game_recovery_escalated"]
    assert len(escalated)==1 and escalated[0]["game_id"]=="123" and escalated[0]["verified_saved"] is False


def test_early_unposted_lines_and_expired_game_no_retry(monkeypatch,capsys):
    future=(datetime.now(timezone.utc)+timedelta(hours=6)).isoformat()
    expired=(datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat()
    calls=[]
    def fake(argv,**kwargs):
        calls.append(argv)
        if Path(argv[2]).name=="run_nba_builder.py":
            emit_into(kwargs["env"],"NBA","waiting_for_market",game_id="123",tipoff=future)
            emit_into(kwargs["env"],"NBA","game_failed",game_id="124",tipoff=expired)
            emit_into(kwargs["env"],"NBA","game_failed",game_id="../../anything",tipoff=future)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(runner.subprocess,"run",fake)
    assert runner.main()==1
    assert all("--game-id" not in a for a in calls)
    assert '"game_recovery_expired"' in capsys.readouterr().out


def test_immutable_failure_not_replayed_even_with_projection_saved(monkeypatch,capsys):
    calls=[]
    def fake(argv,**kwargs):
        calls.append(argv)
        if Path(argv[2]).name=="run_ncaam_builder.py":
            emit_into(kwargs["env"],"NCAAM","spread_grade_unavailable",game_id="124",error="grade input bad")
            emit_into(kwargs["env"],"NCAAM","built",game_id="124",saved=True)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(runner.subprocess,"run",fake)
    assert runner.main()==1
    assert all("--game-id" not in a for a in calls)
    logs=[json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert any(r["event"]=="game_recovery_escalated" and r["game_id"]=="124" for r in logs)


@pytest.mark.parametrize("ids,yes,no",[
    (["401910210"],("401910210",),("401910209",)),
    (["2026_17_BUF_DEN"],("2026_17_BUF_DEN","401873129"),("2026_17_CHI_GB","401873130")),
    (["401873129"],("2026_17_BUF_DEN","401873129"),("2026_17_CHI_GB","401873130")),
])
def test_exact_target_selection(ids,yes,no):
    args=SimpleNamespace(game_id=ids)
    assert recovery.selected(args,*yes)
    assert not recovery.selected(args,*no)
    assert recovery.selected(SimpleNamespace(),*no)


def test_no_automatic_recovery_if_spool_missing(monkeypatch):
    monkeypatch.setenv(recovery.SPOOL,"/does/not/exist/incidents.jsonl")
    recovery.capture("NBA","game_failed",{"game_id":"123","error":"timeout"})



def test_immediate_investigator_is_read_only_and_deduplicates(tmp_path,monkeypatch,capsys):
    import threading
    path=tmp_path/"spool"
    monkeypatch.setenv(recovery.SPOOL,str(path))
    monkeypatch.setenv(recovery.RETRY,"0")
    recovery.capture("NBA","game_failed",{"game_id":"401910210","reason":"lineup unavailable"})
    recovery.capture("NBA","game_failed",{"game_id":"401910210","reason":"lineup unavailable"})
    seen=[]
    stop=threading.Event()
    def probe(row):
        seen.append(row["game_id"])
        stop.set()
        return {"diagnostic_state":"exact_pregame_witness"}
    monkeypatch.setattr(recovery,"probe_exact",probe)
    recovery.investigate_spool(str(path),stop)
    assert seen==["401910210"]
    logs=[json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len([r for r in logs if r["event"]=="game_investigation_started"])==1
    assert recovery.read_spool(path)[0]["status"]=="blocked"
