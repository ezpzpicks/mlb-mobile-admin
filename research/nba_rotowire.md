# RotoWire NBA availability

The default builder availability mode is `rotowire_html`. It reads only the
public NBA daily lineup HTML, once per pending slate. It does not call ESPN's
injury endpoint, a subscriber minutes endpoint, or RotoWire's keyed API. ESPN
continues to supply game identities/status, current rosters, checked past-game
minutes and final scores. ScoresAndOdds supplies the original spread/total.

The parser checks the visible slate date, ET tipoff, home/away team codes,
expected/confirmed lineup status, five full player names and RotoWire's own
namespaced IDs. An abbreviated display name is never used for fuzzy matching.
Starters and non-OUT entries must uniquely match the checked current roster.
An omitted Jr./Sr./II/III/IV/V suffix may match one full roster name; multiple
candidates or conflicting explicit suffixes still block. Variant matches retain
both source and roster names in the audit.
Off-roster nonstarter OUT entries are retained in an explicit ignored audit;
they already receive zero minutes because roster membership takes precedence.
Ambiguous identities always block. The response hash,
observation time and normalized matchup are sealed with each prediction.

OUT and out-for-season players get zero minutes. DOUBTFUL is out in the primary
rotation; QUESTIONABLE/PROBABLE remain explicit conditional IN assumptions with
single-player sensitivity checks. The 'May Not Play' heading alone never means
OUT. Bench players stay in the rotation and unlisted availability stays UNKNOWN.
Minutes retain the existing prior-game/historical evidence and capped 240-minute
allocation. Only a starter whose ordinary weight is zero can receive a recovery
weight. The builder checks the latest positive appearance for the same ESPN
athlete on the same team in a completed regular-season game, searching up to
24 team games within 45 days. The scheduled event and final must agree, and
that team's points and minutes must reconcile. The original zero weight,
prior box and source clocks remain in the forecast. When all played minutes predate the ordinary window, the scheduled builder
requires at least two recent, positive, checked same-team appearances. Its
early-only return version takes the median of up to four such weights and
applies the ordinary capped 240-minute allocator. It labels the resulting
minutes as conditional on playing. The scenario and original box proofs are
retained with the lock. This version expires 45 minutes before tip and cannot
supply a final grade. A new normal pregame rotation needs fresh evidence.
A team-announced numerical limit may be registered in VERIFIED_RETURN_LIMITS
with exact game, ESPN athlete and team IDs, tipoff, source URL and statement,
publication and verification clocks. Such a limit takes precedence and is
audited. The default reviewed list is empty.

Expected and confirmed starters remain distinct. A hypothetical starter-OUT
scenario cannot claim that its replacement five is confirmed. These public
cards are not a complete official injury report, so report_complete stays false.

Stale or mismatched dates, changed tipoffs, bad player identities, incomplete
starting fives, login/subscriber walls, HTTP errors and unknown injury labels
block the affected new forecast. They never create an empty healthy report.
Existing forecasts and pending result settlement continue. No source failure
silently switches the forecast into an unchecked mode.

RotoWire automatic records use `nba-auto-rotowire-html-v1-early/pregame`, separate
from ESPN, manual research and expected-rotation bypass records. No historical
locks are overwritten or retroactively changed. NBA public posting remains off.

`python scripts/run_nba_builder.py --check-rotowire` checks the public source and
prints a bounded diagnostic without any database reads or writes. The temporary
`NBA_ROTOWIRE_DIAGNOSTIC=1` environment setting invokes the same check from the
existing Render cron, including outside the normal 9 AM–midnight build window;
reset it to `0` after runtime verification. Normal source reads occur only when
an eligible game still needs a forecast. The cron schedule is unchanged.

For supervised deployment checks, prefer `NBA_ROTOWIRE_DIAGNOSTIC_UNTIL` with
an ISO timestamp. Before that time the existing run checks only the HTML source;
the setting expires automatically so it cannot replace subsequent normal builds.

For a scheduled near-tip build, a returning starter still missing a checked
current workload may use his immediately preceding NBA regular-season minutes
per appearance. The current RotoWire five, ESPN roster identity and a fresh,
explicit Available row on the NBA injury report must agree. Current checked
minutes and reviewed current caps take precedence. The existing current-minute
window is ten completed team games. A verified positive player appearance in
that window restores current-minute handling, including a separately checked
team box when the opposing box was rejected. If the previous season had no appearances, use the immediately preceding
played season only with a verified league-wide zero-games total or a dated,
reviewed NBA/team confirmation of the entire missed season. A missing year
or a zero for one team alone cannot establish this. Keep the absence receipt
with the played season and sample. Never search an additional year. The builder assigns the prior MPG to that player and
allocates the other regulation minutes under the existing caps. Inputs and
builder logs retain the season, games, MPG and source receipts. The ordinary
pregame model version, public presentation and grading policies apply.

Cross-repo regression (public site dependencies installed):
`node research/check_nba_missed_season_display.cjs /path/to/ezpz-public`.
It uses synthetic data and the ordinary site normalization, overlay validation and display.
