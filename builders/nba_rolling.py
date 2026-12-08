"""Pregame opponent-adjusted NBA scoring, using only earlier Eastern dates."""
from datetime import date
import json
from math import asin, cos, exp, radians, sin, sqrt
from pathlib import Path

import numpy as np

from builders.nba_model import InputError

VERSION = "nba-rolling-ratings-v1"
COEFFICIENTS = json.loads(Path(__file__).with_name("nba_rolling_coefficients.json").read_text())
TEAMS = {
    "Atlanta Hawks": (37, 33.76, -84.40, -5), "Boston Celtics": (38, 42.37, -71.06, -5),
    "Cleveland Cavaliers": (39, 41.50, -81.69, -5), "New Orleans Pelicans": (40, 29.95, -90.08, -6),
    "Chicago Bulls": (41, 41.88, -87.67, -6), "Dallas Mavericks": (42, 32.79, -96.81, -6),
    "Denver Nuggets": (43, 39.75, -105.01, -7), "Golden State Warriors": (44, 37.77, -122.39, -8),
    "Houston Rockets": (45, 29.75, -95.36, -6), "Los Angeles Clippers": (46, 33.95, -118.34, -8),
    "Los Angeles Lakers": (47, 34.04, -118.27, -8), "Miami Heat": (48, 25.78, -80.19, -5),
    "Milwaukee Bucks": (49, 43.05, -87.92, -6), "Minnesota Timberwolves": (50, 44.98, -93.28, -6),
    "Brooklyn Nets": (51, 40.68, -73.98, -5), "New York Knicks": (52, 40.75, -73.99, -5),
    "Orlando Magic": (53, 28.54, -81.38, -5), "Indiana Pacers": (54, 39.76, -86.16, -5),
    "Philadelphia 76ers": (55, 39.90, -75.17, -5), "Phoenix Suns": (56, 33.45, -112.07, -7),
    "Portland Trail Blazers": (57, 45.53, -122.67, -8), "Sacramento Kings": (58, 38.58, -121.50, -8),
    "San Antonio Spurs": (59, 29.43, -98.44, -6), "Oklahoma City Thunder": (60, 35.46, -97.52, -6),
    "Toronto Raptors": (61, 43.64, -79.38, -5), "Utah Jazz": (62, 40.77, -111.90, -7),
    "Memphis Grizzlies": (63, 35.14, -90.05, -6), "Washington Wizards": (64, 38.90, -77.02, -5),
    "Detroit Pistons": (65, 42.34, -83.06, -5), "Charlotte Hornets": (66, 35.23, -80.84, -5),
}
LOCATIONS = {str(1610612700 + number): loc for number, *loc in TEAMS.values()}
FACTORS = ("3rate", "3pct", "2pct", "ftr", "orb", "tov", "rim", "corner", "rim_pct", "above_pct")
PRIORS = np.array([.38, .36, .53, .25, .25, .136, .32, .09, .64, .35])


def team_id(name):
    name = name.replace("LA Clippers", "Los Angeles Clippers")
    result = TEAMS.get(name)
    if not result:
        raise InputError(f"Unknown NBA team: {name}")
    return str(1610612700 + result[0])


def travel(old, new):
    if old is None or new is None:
        return 0., 0.
    a, b = LOCATIONS[old], LOCATIONS[new]
    x1, y1, x2, y2 = map(radians, (a[0], a[1], b[0], b[1]))
    z = sin((x2 - x1) / 2) ** 2 + cos(x1) * cos(x2) * sin((y2 - y1) / 2) ** 2
    return 7.918 * asin(sqrt(min(1, z))), max(0, b[2] - a[2])


def ridge(x, y, w, penalty):
    weighted = x * w[:, None]
    return np.linalg.solve(x.T @ weighted + np.diag(penalty), weighted.T @ y)


def smooth(values, weights, prior):
    count = np.isfinite(values).T @ weights
    return (np.nan_to_num(values, nan=0).T @ weights + 6 * prior) / (count + 6)


def linear(spec, values):
    return spec["intercept"] + sum(values[key] * weight for key, weight in spec["weights"].items())


class RollingRatings:
    def __init__(self, games, date_key, season, opener):
        before = np.datetime64(date_key)
        history = games[games.date.lt(before)].sort_values(["date", "tip", "game_id"])
        window = history[history.date.ge(before - np.timedelta64(810, "D")) & history.season.ge(season - 2)]
        if len(window) < 61 or len(set(window.home) | set(window.away)) != len(LOCATIONS):
            raise InputError("NBA rolling season history is incomplete.")
        ids = {team: i for i, team in enumerate(LOCATIONS)}
        n = len(ids)
        self.ids = ids
        self.date = date.fromisoformat(date_key)
        self.season_progress = min(180, (self.date - opener).days) / 180.
        h, a = window.home.map(ids).to_numpy(), window.away.map(ids).to_numpy()
        m = len(window)
        ix = 2 * np.arange(m)
        matrix = np.zeros((2 * m, 2 * n + 2))
        matrix[ix, h] = matrix[ix + 1, a] = 1
        matrix[ix, a + n] = matrix[ix + 1, h + n] = -1
        matrix[:, -2] = 1
        matrix[ix, -1] = ~window.neutral.to_numpy() / 2
        matrix[ix + 1, -1] = -matrix[ix, -1]
        efficiency = window[["h_eff", "a_eff"]].to_numpy()
        observed = window.pace.to_numpy()
        days = (before - window.date.to_numpy(dtype="datetime64[D]")).astype(int)
        seasonal = np.where(window.season.eq(season), 1., .39)
        weight = lambda half_life: np.exp2(-days / half_life) * seasonal
        slow, fast = weight(85), weight(26)
        self.slow = ridge(matrix, efficiency.ravel(), slow.repeat(2), np.r_[np.repeat(7., 2 * n), 0., 1.5])
        self.fast = ridge(matrix, efficiency.ravel(), fast.repeat(2), np.r_[np.repeat(9., 2 * n), 0., 2.])
        pace_x = np.zeros((m, n + 1))
        pace_x[np.arange(m), h] = pace_x[np.arange(m), a] = pace_x[:, -1] = 1
        self.pace = ridge(pace_x, observed, weight(45), np.r_[np.repeat(6., n), 0.])
        self.league_efficiency = np.average(efficiency.mean(axis=1), weights=weight(18))
        self.league_pace = np.average(observed, weights=weight(19))
        self.slow[-2] = .6 * self.slow[-2] + .4 * self.league_efficiency
        self.fast[-2] = .65 * self.fast[-2] + .35 * self.league_efficiency
        hf, af = (window[[f"{side}_{factor}" for factor in FACTORS]].to_numpy() for side in ("h", "a"))
        both = np.r_[slow, slow]
        self.league_factors = smooth(np.vstack((hf, af)), both, PRIORS)
        self.factors = {}
        self.previous = {}
        for team, index in ids.items():
            at_home, away = h == index, a == index
            w = np.r_[slow[at_home], slow[away]]
            self.factors[team] = (smooth(np.vstack((hf[at_home], af[away])), w, self.league_factors),
                                  smooth(np.vstack((af[at_home], hf[away])), w, self.league_factors))
            self.previous[team] = tuple(history[history.home.eq(team) | history.away.eq(team)].tail(2).itertuples())
        self.history_through = history.date.max().date().isoformat()
        self.history_games = m

    def project(self, game):
        home, away = (team_id(game[side]["name"]) for side in ("home", "away"))
        h, a = self.ids[home], self.ids[away]
        n = len(self.ids)
        neutral = game["neutral_site"]
        def rates(beta):
            court = 0. if neutral else beta[-1] / 2
            return beta[h] - beta[a+n] + beta[-2] + court, beta[a] - beta[h+n] + beta[-2] - court
        hr, ar = rates(self.slow)
        hq, aq = rates(self.fast)
        factors = dict(rate_h=hr, rate_a=ar, rate_diff=hr-ar, rate_sum=hr+ar, quick_h=hq, quick_a=aq,
                       pace_team=self.pace[-1]+self.pace[h]+self.pace[a], pace_gap=abs(self.pace[h]-self.pace[a]),
                       league_ppp=self.league_efficiency, last_league_pace=self.league_pace,
                       neutral=neutral, season_progress=self.season_progress)
        for side, team in (("h", home), ("a", away)):
            history = self.previous[team]
            rest = min(7, (self.date-history[-1].date.date()).days) if history else 7
            km, east = travel(None if history[-1].neutral else history[-1].home, None if neutral else home) if history and rest <= 4 else (0., 0.)
            factors.update({f"{side}_rest": rest, f"{side}_b2b": int(rest == 1), f"{side}_travel": km,
                            f"{side}_east": east, f"{side}_b2b_travel": km * int(rest == 1),
                            f"{side}_3in4": int(len(history) == 2 and (self.date - history[0].date.date()).days <= 3)})
        ho, hd = self.factors[home]
        ao, ad = self.factors[away]
        hm, am = ho + ad - self.league_factors, ao + hd - self.league_factors
        for name, x, y in zip(FACTORS, hm, am):
            factors[f"mix_sum_{name}"] = x+y
            factors[f"mix_diff_{name}"] = x-y
        factors["pace_core"] = linear(COEFFICIENTS["pace"], factors)
        pace = factors["pace_core"]
        margin = linear(COEFFICIENTS["margin"], factors) * pace / 100
        factors["abs_estim_margin"] = abs(linear(COEFFICIENTS["overtime_margin"], factors) * pace / 100)
        expected_overtime = COEFFICIENTS["overtime_points"]/(1+exp(-linear(COEFFICIENTS["overtime"], factors)))
        total = (hr+ar)*factors["pace_team"]/100 + expected_overtime
        if not 80 <= pace <= 120 or not 170 <= total <= 290 or abs(margin) > 40:
            raise InputError("NBA rolling projection is out of range.")
        return {"margin":float(margin), "total":float(total), "pace":float(pace), "seasonProgress":float(self.season_progress),
                "historyThrough":self.history_through, "historyGames":self.history_games}
