# Scheduled game recovery

The existing Render cron, not an additional paid service, owns automatic recovery.

- Every exact game failure emits the original failure and a structured
  `game_recovery_detected` record with sport, ID, ET slate date, observed time,
  phase, category and kickoff where available. Missing market data more than
  90 minutes before kickoff is normal waiting, not an incident.
- A single lightweight concurrent investigator immediately checks the exact
  ESPN summary for the affected ID (where known), using a four-second network
  timeout. This confirms the fixture/status/clock or identifies missing,
  conflicting or unavailable provider evidence. It never supplies model inputs
  or writes anything; original healthy games continue normally.
- After existing normal builder jobs finish, one fresh targeted process per
  affected sport retries the exact games, earliest kickoff first, no more than
  six games per invocation, three per sport, 90 seconds per sport and 180
  seconds aggregate. The normal calculation, source validation, save guards
  and phase/clock rules remain authoritative. No model formulas change.
- Invalid immutable forecast history or an independently failed grade is
  escalated, not overwritten. No grade from a missing quote, no regeneration
  of a sealed decision, no post-start build or retrospective pick.
- A process exit code alone is not proof of recovery. Require an actual exact
  saved/previously verified receipt and no remaining blocked event. Report
  unresolved hard or near-tip (within 30 minutes) failures to the existing
  Render nonzero-exit notification path. Original exit status is retained.
- The investigator's output is an operational log, not a public pick. A
  persistent source outage or code defect still requires investigation; a
  retry cannot manufacture an unavailable input. Do not trigger parallel
  full-slate rebuilds or weaken verification.

The diagnostic-only observer can be tested with synthetic inputs; no production
credentials are required. Run `pytest research/test_ncaam_game_recovery.py`.
