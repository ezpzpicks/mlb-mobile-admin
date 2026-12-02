// Read-only cross-repository regression. The NBA builder test checks the native fixture.
const assert = require("node:assert/strict");
const path = require("node:path");
const fs = require("node:fs");
const site = path.resolve(process.argv[2]);
const ts = require(path.join(site, "node_modules/typescript"));
require.extensions[".ts"] = (module, filename) => {
  const source = fs.readFileSync(filename, "utf8");
  const options = { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, esModuleInterop: true };
  module._compile(ts.transpileModule(source, { compilerOptions: options }).outputText, filename);
};
const siteLib = name => require(path.join(site, "lib", name + ".ts"));
const core = siteLib("marketProjectionTracking");
const policy = siteLib("marketProjectionPolicy");
const store = siteLib("marketProjectionStore");
const { nbaNormalDisplay } = siteLib("normalMarketDisplay");
const native = require("./fixtures/nba_missed_season_display.json");
const lock = Date.parse(native.lockedAt), now = lock + 5 * 60000;
const iso = t => new Date(t).toISOString();
const game = { Date: native.tipoff.slice(0, 10), "Away Team": native.away_team, "Home Team": native.home_team,
  "Game Time": native.tipoff, "Game ID": native.gameId };
const quotes = [
  ["Spread", native.home_team, -2, -3], ["Spread", native.away_team, 2, 3],
  ["Total", "Over", 228, 230], ["Total", "Under", 228, 230]
].map(([market, selection, opening, line]) => ({
  ...game, Source: "ScoresAndOdds", Market: market, Selection: selection, Side: market === "Total" ? selection : "",
  Line: String(line), "Current Bets %": "50", "Current Handle %": "50", "Updated At": iso(now), "Snapshot Status": "LIVE",
  "Details JSON": JSON.stringify({ movementHistory: [[lock, opening], [now, line]].map(([t, value]) =>
    ({ line: value, betsPct: 50, moneyPct: 50, snapshotTime: iso(t) })) })
}));
const base = core.normalizeProjectionBaseline("NBA", native, game.Date, native.tipoff);
const inputs = core.projectionTrackingInputs(base, quotes, now);
const activation = {sport: "NBA", policy: policy.MARKET_PROJECTION_POLICY, modelVersion: policy.trackingModelVersion("NBA"),
  activatedAt: iso(lock - 3600000), gradingStatus: "ungraded"};
const cap = "uncapped-v1";
const digest = store.projectionDigest(core.projectionFingerprint(base, inputs, cap));
const saved = core.buildMarketTrackedProjection(base, inputs, activation, now, digest, cap, true);
assert.equal(store.verifiedMarketProjections([saved], activation, now).length, 1);
const display = nbaNormalDisplay(saved, game);
assert.notEqual(display, saved);
assert.equal(display.market_tracking.spread_adjustment, 2);
assert.equal(display.market_tracking.total_adjustment, 4);
assert.ok(Math.abs(display.fair_home_spread - (native.fair_home_spread - 2)) < 1e-7);
assert.ok(Math.abs(display.total - (native.total + 4)) < 1e-7);
assert.equal(saved.official_pick_eligible, false);
console.log("Verified second-season NBA native fixture, both normal display adjustments, and posting isolation.");
