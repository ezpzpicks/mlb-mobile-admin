# NFL player prop matchup research

New automatic and manual NFL prop saves include a versioned `Matchup Research`
JSON report on each projection and tracker row. Early reports remain previews;
final reports use the finalized build's own projection, line, price, lineup,
game script and (when available) weather. Existing frozen plays are not rewritten.

The report combines the player's current-season and last-four recorded-game
usage, team opportunity share, model workload estimates, and current-season
defensive allowances for the exact position and market. Published PPR scoring is
shown separately from the actual prop statistic. A defensive rank of 1 means
fewest allowed; ranks include the size of the comparison group.

Rushing reports match observed interior, off-tackle and around-end shares to
the same defensive splits. Passing and receiving reports match observed target
depth, screen/play-action, route, coverage and pressure splits when charting is
available. Player shares use classified opportunities as the denominator; known
and total opportunities are both retained. Defensive sample sizes count the
actual charted games for that split. No-plays, kneels, sacks in passing-attempt
splits, duplicate play IDs, the projection week, future weeks and postseason
observations are excluded.

**Receiver alignment and blocking concept need a verified charting provider.**
Public nflverse PBP, participation and the public FTN subset do not supply those
fields. WR1/WR2/WR3 is depth order, not slot/outside alignment. Run location/gap
is not inside-zone/outside-zone scheme. Missing fields are explicitly disclosed;
no percentage is inferred from either proxy. `build_context` can consume actual
play-level `receiver_alignment` and `run_concept` fields from a future verified
source adapter, but no such source is currently connected.

The independent matchup verdict reviews the saved model direction. Differences
of at least 5% from league allowance are descriptive support/caution. Broad
allowance requires at least 3 defensive games and a 24-defense comparison pool.
Usage-weighted play-type evidence additionally needs 20 classified player
opportunities, 80% player charting coverage, and adequate defensive samples
covering 80% of the player's mix (20 opportunities per defensive category).
Opposing evidence produces a mixed verdict; all adverse evidence produces a
caution. Yardage efficiency is not borrowed as a volume/TD signal. These labels
are not calibrated confidence or win probabilities.

This release saves and displays the reasoning/research review. It does not change
the fitted projections, grade thresholds, official qualification, prices, manual
EZPZ selection or posting workflow. An observed favorable matchup does not itself
make a prop a qualified bet. Any new predictive weights/gates require separate
evaluation. Reports record the source period and observation time. The optional
research cache is versioned independently of the core forecast cache. A matchup
source or report-generation failure does not block a regular model save, and its
limited report explicitly identifies unavailable evidence.

Version 2 reports bind to the exact saved prop decision: game ID and kickoff,
line, pick, odds, projection, phase, build time and quote observation time.
Automated rows and archives get authoritative timestamps at their atomic save.
Manual rows do not invent missing timestamps. Old v1 reports are not rebound to
new rows. An archive restore retains a report only when its original decision
fields still match.

Validation: `python -m pytest research/test_nfl_prop_matchup_research.py research/test_nfl_automation.py -q`.
