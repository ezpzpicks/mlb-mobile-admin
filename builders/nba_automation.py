"""Fixed, explicitly conditional rotation policy for scheduled NBA research.

Automated early and near-tipoff forecasts have separate tracking versions. No
human acknowledgement, confirmed starting five, market line or probability is
invented. The original manual model/version remains independently tracked.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import timedelta

from builders.nba_live import allocate_minutes, digest
from builders.nba_model import InputError, MODEL_VERSION, timestamp
from builders.nba_return_minutes import confirmed_return_limit
from builders.nba_prior_workload import POLICY as PRIOR_MPG

POLICY = "nba-auto-market-v2"
PHASES = ("early", "pregame")
VERSIONS = {phase: f"{MODEL_VERSION}+{POLICY}-{phase}" for phase in PHASES}
EXPECTED_POLICY = "nba-auto-expected-rotation-v1"
EXPECTED_VERSIONS = {phase: f"{MODEL_VERSION}+{EXPECTED_POLICY}-{phase}" for phase in PHASES}
ROTOWIRE_POLICY = "nba-auto-rotowire-html-v1"
ROTOWIRE_VERSIONS = {phase: f"{MODEL_VERSION}+{ROTOWIRE_POLICY}-{phase}" for phase in PHASES}
CONDITIONAL_EARLY_VERSION = f"{MODEL_VERSION}+nba-conditional-return-v1-early"
ROTOWIRE_NOTE = ("RotoWire public lineup HTML supplies expected/confirmed starters and individual availability labels. "
    "OUT/DOUBTFUL excluded from the primary rotation; Questionable/Probable/other unresolved roles assumed IN with "
    "single-player sensitivity checks. Unlisted players remain UNKNOWN. ESPN current rosters and prior-game minutes "
    "supply the full 240-minute rotation; no subscription minutes, human review or posting eligibility is claimed.")
FINAL_WINDOW = timedelta(minutes=45)
MIN_LEAD = timedelta(minutes=3)
MAX_ALTERNATIVES = 6
NOTE = ("Automatic research forecast; no human roster or minute review. "
        "OUT/DOUBTFUL players excluded from the primary rotation; other unresolved "
        "players with minute evidence assumed IN. Prior 10 current-season games, "
        "falling back to dated historical minute seeds; proportional allocation "
        "to 240 minutes with individual caps. Single-player alternatives are "
        "sensitivity checks, not calibrated probabilities or full joint coverage. "
        "Starters remain unconfirmed and estimated return dates never clear an injury.")
EXPECTED_NOTE = ("Temporary expected-rotation forecast; injury feed bypassed by user choice. "
    "Availability unchecked and starters unconfirmed. Current-roster players with checked "
    "minute evidence are assumed IN; prior 10 current-season games fall back to historical "
    "minute seeds, allocated proportionally to 240 minutes with individual caps. "
    "No human review, injury clearance or public-posting eligibility is claimed.")


def expected_rotation(package):
    return package.get("availability_provenance", {}).get("mode") == "expected_rotation"


def phase_for_game(game, now):
    remaining = timestamp(game["tipoff"], "tipoff") - timestamp(now, "run time")
    if (game["status"] != "STATUS_SCHEDULED" or game["state"] != "pre" or
            game["completed"] or not game["time_valid"] or remaining < MIN_LEAD):
        return None
    return "pregame" if remaining <= FINAL_WINDOW else "early"


def _scenarios(package, fixed):
    original = package["scenarios"][0]
    primary = deepcopy(original)
    expected = expected_rotation(package)
    rotowire = package.get("availability_provenance", {}).get("mode") == "rotowire_html"
    primary["name"] = ("RotoWire lineup: OUT/DOUBTFUL out; other unresolved minute roles IN" if rotowire else
        "Expected rotation: injury feed bypassed; evidenced roles assumed IN" if expected else
        "Automatic primary: OUT/DOUBTFUL out; other unresolved minute roles IN")
    weights, candidates = {}, []
    names = {p["player_id"]: p["name"] for side in ("away", "home") for p in package[side]["players"]}
    for side in ("away", "home"):
        evidence = {p["player_id"]: float(p["weight"]) for p in package["live_provenance"]["minute_audit"][side]}
        plan = primary[side]
        weights[side] = {p["player_id"]: evidence.get(p["player_id"], 0.0)
                         if p["status"] not in {"OUT", "DOUBTFUL"} else 0.0 for p in plan["players"]}
        allocated = allocate_minutes(weights[side], {p["player_id"]: p["minutes_limit"] for p in plan["players"]}, fixed=fixed[side])
        for player in plan["players"]:
            pid = player["player_id"]
            player["minutes"] = allocated[pid]
            player["starter"] = player["starter"] if rotowire else False
            player["assumption"] = ("IN" if allocated[pid] else "OUT") if player["status"] not in {"OUT", "AVAILABLE"} else ""
            if player["status"] in {"QUESTIONABLE", "DAY_TO_DAY", "PROBABLE", "DOUBTFUL"} and evidence.get(pid, 0) > 0:
                candidates.append((evidence[pid], side, pid, evidence[pid]))
        if not rotowire:
            plan.update(report_complete=False, starters_confirmed=False,
                        lineup_source=("Checked current rosters and minute evidence; expected rotation, injury feed bypassed"
                            if expected else "ESPN inputs; fixed automatic conditional rotation policy " + POLICY))
    scenarios, omitted = [primary], []
    for _, side, pid, evidence in sorted(candidates, key=lambda c: (-c[0], c[1], c[2]))[:MAX_ALTERNATIVES]:
        alternative = deepcopy(primary)
        active = next(p for p in primary[side]["players"] if p["player_id"] == pid)["minutes"] > 0
        other_weights = dict(weights[side]); other_weights[pid] = 0.0 if active else evidence
        try:
            allocated = allocate_minutes(other_weights, {p["player_id"]: p["minutes_limit"] for p in primary[side]["players"]}, fixed=fixed[side])
        except InputError as exc:
            omitted.append({"player_id": pid, "reason": str(exc)})
            continue
        alternative["name"] = f"Sensitivity only: {names[pid]} {'OUT' if active else 'IN'}"
        for player in alternative[side]["players"]:
            player["minutes"] = allocated[player["player_id"]]
            if player["status"] not in {"OUT", "AVAILABLE"}:
                player["assumption"] = "IN" if player["minutes"] else "OUT"
        if any(p["starter"] and p["minutes"] == 0 for p in alternative[side]["players"]):
            alternative[side]["starters_confirmed"] = False
            for player in alternative[side]["players"]:
                player["starter"] = False
            alternative[side]["lineup_source"] += "; hypothetical starter absence, replacement five unconfirmed"
        scenarios.append(alternative)
    return scenarios, omitted, max(0, len(candidates) - MAX_ALTERNATIVES)


def automated_package(package, phase):
    if phase not in PHASES or not package.get("live_provenance"):
        raise InputError("Automatic NBA preparation needs a live matchup and a supported phase.")
    output = deepcopy(package)
    expected = expected_rotation(output)
    rotowire = output.get("availability_provenance", {}).get("mode") == "rotowire_html"
    fixed = {"away": {}, "home": {}}
    conditional = []
    limits = []
    if rotowire:
        from builders.nba_rotowire import validate_rotowire_package
        validate_rotowire_package(output, as_of=output["context"]["as_of"])
        live = output["live_provenance"]
        for side, recovered in live.get("return_evidence", {}).items():
            # A box rejected in the ordinary window can establish a post-return
            # workload. A pre-absence box alone cannot settle a current injury limitation.
            window_ids = {item["game_id"] for item in live["recent"][side]["rejected"]}
            roster = {row["espn_athlete_id"]: row for row in live["minute_audit"][side]}
            plan = {p["player_id"]: p for p in output["scenarios"][0][side]["players"]}
            for eid, proof in recovered.items():
                player = roster[eid]
                entry = plan[player["player_id"]]
                cap = confirmed_return_limit(live["game"], side, eid, timestamp(output["context"]["as_of"], "cutoff"))
                if proof.get("kind") == PRIOR_MPG:
                    if phase != "pregame" or (not cap and entry["minutes_limit"] != 48):
                        raise InputError("Prior-season MPG cannot override a current workload or a different build phase.")
                    if cap:
                        entry["minutes_limit"] = float(cap["minutes"])
                        limits.append(deepcopy(cap))
                    fixed[side][entry["player_id"]] = min(proof["mpg"], entry["minutes_limit"])
                    continue
                if cap:
                    # Return path is automatic. Rebuild the effective cap from the
                    # checked team statement on both preparation and validation.
                    entry["minutes_limit"] = float(cap["minutes"])
                    limits.append(deepcopy(cap))
                elif proof["final"]["game_id"] not in window_ids and entry["minutes_limit"] != 48:
                    raise InputError("Unverified minutes cap on a conditional returning starter.")
                if proof["final"]["game_id"] in window_ids or cap:
                    continue
                if phase != "early" or not proof.get("prior_appearances"):
                    raise InputError(f"{player['name']}: review today's workload/limit; an early conditional build "
                                     "needs multiple positive appearances and a near-tip build needs updated evidence.")
                conditional.append((side, player["player_id"], player["name"]))
    if expected:
        if output.get("injury_provenance") or output["availability_provenance"].get("injury_verified") is not False:
            raise InputError("Expected rotations cannot claim injury verification.")
        for scenario in output["scenarios"]:
            for side in ("away", "home"):
                plan = scenario[side]
                if (plan["injury_as_of"] is not None or plan["report_complete"] or plan["starters_confirmed"]
                        or any(p["status"] != "UNKNOWN" or p.get("injury") is not None for p in plan["players"])):
                    raise InputError("Expected rotations require explicitly unchecked availability.")
    scenarios, omitted, truncated = _scenarios(output, fixed)
    if conditional:
        roles = []
        for side, pid, name in conditional:
            primary = next(p for p in scenarios[0][side]["players"] if p["player_id"] == pid)
            roles.append(f"{name} {primary['minutes']:.1f} modeled minutes if active")
        scenarios[0]["name"] = "Conditional workload: " + "; ".join(roles) + ". Minutes unconfirmed."
    output["scenarios"] = scenarios
    policy, versions, note = ((ROTOWIRE_POLICY, ROTOWIRE_VERSIONS, ROTOWIRE_NOTE) if rotowire else
        (EXPECTED_POLICY, EXPECTED_VERSIONS, EXPECTED_NOTE) if expected else (POLICY, VERSIONS, NOTE))
    output["automation"] = {"policy": policy, "phase": phase, "tracking_version": CONDITIONAL_EARLY_VERSION if conditional else versions[phase],
        "primary_scenario": scenarios[0]["name"], "scenarios_sha256": digest(scenarios),
        "assumptions": note, "omitted_sensitivity_checks": omitted,
        "truncated_sensitivity_checks": truncated, "human_reviewed": False}
    if conditional:
        output["automation"]["assumptions"] += " " + scenarios[0]["name"]
        output["automation"]["workload_expires_at"] = (timestamp(live["game"]["tipoff"], "tipoff") - FINAL_WINDOW).isoformat()
    if limits:
        output["automation"]["verified_return_limits"] = limits
    return output


def validate_automated_package(package, game, now, policy):
    automatic = package.get("automation") or {}
    phase = automatic.get("phase")
    required_policy = ROTOWIRE_POLICY if package.get("availability_provenance", {}).get("mode") == "rotowire_html" else EXPECTED_POLICY if expected_rotation(package) else POLICY
    if policy != required_policy or phase not in PHASES or phase_for_game(game, now) != phase:
        raise InputError("Automatic NBA policy or pregame build window does not match.")
    expected = automated_package(package, phase)
    if automatic != expected["automation"] or package["scenarios"] != expected["scenarios"]:
        raise InputError("Automatic NBA rotations were changed after applying the fixed policy.")
    from builders.nba_market import market_for_game
    provenance = package.get("market_provenance") or {}
    expected_market, _ = market_for_game(provenance.get("rows", []), game, now)
    if package.get("market") != expected_market:
        raise InputError("Automatic NBA tracking requires the original complete ScoresAndOdds market snapshot.")
    return expected["automation"]["tracking_version"]
