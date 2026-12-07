"""Direct offense/opposing-defense/tempo scores in basketball's own units.

This is EZPZ's provisional additive construction, not Torvik's proprietary
projection. The existing projector remains available for historical replay.
"""
from copy import deepcopy
import math

from builders.ncaam_model import project as legacy_project, team_key
from builders.ncaam_matchup_grades import number, policy_digest, population_benchmark, stamp
from builders.ncaam_rebounding import matchup_transfer, percentage_matchup_transfer
from builders.ncaam_overtime import overtime_allowance
from builders.ncaam_spread_calibration import calibrated_spread, SPREAD_MODEL_VERSION
from builders.ncaam_base_revision import ACTIVE_FROM, MODEL_VERSION as REVISED_MODEL_VERSION, revise_projection

LEGACY_POINT_MODEL_VERSION = "ncaam-v0.7-matchup-projection-2026-11-14"
ADJUSTED_TEMPO_MODEL_VERSION = "ncaam-v0.8-adjusted-tempo-2026-11-15"
INITIAL_OFFENSE_BONUS_MODEL_VERSION = "ncaam-v0.9-progressive-offense-2026-11-15"
PRE_REBOUND_MODEL_VERSION = "ncaam-v0.10-progressive-offense-2026-11-16"
CAPPED_REBOUND_MODEL_VERSION = "ncaam-v0.11-rebound-transfer-2026-11-16"
PERCENTAGE_REBOUND_MODEL_VERSION = "ncaam-v0.12-rebound-percentage-2026-11-17"
OFFENSE_ONLY_MODEL_VERSION = "ncaam-v0.13-offense-only-2026-11-17"
MIRRORED_DEFENSE_MODEL_VERSION = "ncaam-v0.14-mirrored-defense-2026-11-18"
INDEPENDENT_MODEL_VERSION = "ncaam-v0.15-independent-markets-2026-11-21"
MODEL_VERSION = "ncaam-v0.16-calibrated-b-spreads-2026-11-22"
INDEPENDENT_MARKET_POLICY = "ncaam-independent-total-spread-2026-11-21-v1"
TOTAL_MODEL_VERSION = "ncaam-total-core-overtime-2026-11-21-v1"
POINT_MODEL_VERSIONS = (LEGACY_POINT_MODEL_VERSION, ADJUSTED_TEMPO_MODEL_VERSION,
                        INITIAL_OFFENSE_BONUS_MODEL_VERSION, PRE_REBOUND_MODEL_VERSION,
                        CAPPED_REBOUND_MODEL_VERSION, PERCENTAGE_REBOUND_MODEL_VERSION,
                        OFFENSE_ONLY_MODEL_VERSION, MIRRORED_DEFENSE_MODEL_VERSION, INDEPENDENT_MODEL_VERSION,
                        MODEL_VERSION, REVISED_MODEL_VERSION)
GRADE_POLICY = "ncaam-point-edge-2026-11-14-v1"
OFFENSE_BONUS_POLICY = "ncaam-very-strong-offense-progressive-2026-11-16-v2"
VERY_STRONG_OFFENSE_Z = 1.5
OFFENSE_BONUS_POINTS = {'very_strong': 1., 'strong': 3., 'above_average': 5.,
                        'below_average': 5., 'weak': 8., 'very_weak': 15.}
DEFENSE_DEDUCTION_POLICY = "ncaam-very-strong-defense-mirrored-2026-11-18-v1"
VERY_STRONG_DEFENSE_Z = -1.5
DEFENSE_DEDUCTION_POINTS = dict(OFFENSE_BONUS_POINTS)
# Keep the original construction available for saved forecasts and replays.
OFFENSE_BONUS_POLICIES = {
    INITIAL_OFFENSE_BONUS_MODEL_VERSION: {
        'version': 'ncaam-very-strong-offense-progressive-2026-11-15-v1',
        'points': {'very_strong': 1., 'strong': 3., 'above_average': 5.,
                   'below_average': 8., 'weak': 9., 'very_weak': 10.}},
    PRE_REBOUND_MODEL_VERSION: {'version': OFFENSE_BONUS_POLICY, 'points': OFFENSE_BONUS_POINTS},
    CAPPED_REBOUND_MODEL_VERSION: {'version': OFFENSE_BONUS_POLICY, 'points': OFFENSE_BONUS_POINTS},
    PERCENTAGE_REBOUND_MODEL_VERSION: {'version': OFFENSE_BONUS_POLICY, 'points': OFFENSE_BONUS_POINTS},
    OFFENSE_ONLY_MODEL_VERSION: {'version': OFFENSE_BONUS_POLICY, 'points': OFFENSE_BONUS_POINTS},
    MIRRORED_DEFENSE_MODEL_VERSION: {'version': OFFENSE_BONUS_POLICY, 'points': OFFENSE_BONUS_POINTS},
    INDEPENDENT_MODEL_VERSION: {'version': OFFENSE_BONUS_POLICY, 'points': OFFENSE_BONUS_POINTS},
    MODEL_VERSION: {'version': OFFENSE_BONUS_POLICY, 'points': OFFENSE_BONUS_POINTS},
}


def progressive_offense_bonus(offense_z, opponent_defense_z, *, model_version=MODEL_VERSION):
    """User-selected trial points; lower adjusted defense means better defense.

    Apply only to a very strong offense. Weak offenses receive no extra
    deduction. These are final score points, not efficiency or pace changes.
    """
    points = OFFENSE_BONUS_POLICIES[model_version]['points']
    offense_z, defense_z = number(offense_z), number(opponent_defense_z)
    band = ('very_strong' if defense_z <= -1.5 else 'strong' if defense_z <= -1.
            else 'above_average' if defense_z < 0. else 'below_average' if defense_z < 1.
            else 'weak' if defense_z < 1.5 else 'very_weak')
    qualified = offense_z >= VERY_STRONG_OFFENSE_Z
    return {'qualified': qualified, 'offense_z': offense_z,
            'opponent_defense_z': defense_z, 'opponent_defense_band': band,
            'points': points[band] if qualified else 0.}


def mirrored_defense_deduction(defense_z, opponent_offense_z):
    """Extra points prevented by an elite defense, beyond baseline ratings.

    These experimental final-score deductions mirror the offense bonus scale.
    Lower defensive ratings are better; stronger opposing offenses get smaller
    deductions. No points are transferred to the defending team's score.
    """
    defense_z, offense_z = number(defense_z), number(opponent_offense_z)
    band = ('very_strong' if offense_z >= 1.5 else 'strong' if offense_z >= 1.
            else 'above_average' if offense_z > 0. else 'below_average' if offense_z > -1.
            else 'weak' if offense_z > -1.5 else 'very_weak')
    qualified = defense_z <= VERY_STRONG_DEFENSE_Z
    return {'qualified': qualified, 'defense_z': defense_z,
            'opponent_offense_z': offense_z, 'opponent_offense_band': band,
            'points': DEFENSE_DEDUCTION_POINTS[band] if qualified else 0.}


def from_captured_inputs(away, home, benchmark, *, as_of, tipoff, source_url,
                         home_court_points, neutral_site, lineup_adjustment=None,
                         model_version=MODEL_VERSION, team_history=None):
    if model_version not in POINT_MODEL_VERSIONS:
        raise ValueError('Unknown captured point model.')
    if model_version == REVISED_MODEL_VERSION:
        if team_history is None:
            raise ValueError('The revised base requires captured team response inputs.')
        reference = independent_market_projection(away,home,benchmark,as_of=as_of,tipoff=tipoff,
            source_url=source_url,home_court_points=home_court_points,neutral_site=neutral_site,
            lineup_adjustment=lineup_adjustment)
        return revise_projection(reference, team_history, home_court_points, neutral_site)
    if model_version in (INDEPENDENT_MODEL_VERSION, MODEL_VERSION):
        return independent_market_projection(away,home,benchmark,as_of=as_of,tipoff=tipoff,
            source_url=source_url,home_court_points=home_court_points,neutral_site=neutral_site,
            lineup_adjustment=lineup_adjustment, model_version=model_version)
    observed, clock, start = map(stamp, (benchmark['observed_at'], as_of, tipoff))
    season = int(benchmark['season'])
    if (not observed <= clock < start or (clock-observed).total_seconds() > 30*3600
        or int(benchmark['team_count']) < 300
        or source_url != f"https://barttorvik.com/{season}_team_results.csv"):
        raise ValueError('A fresh, captured Division I Torvik benchmark is required.')
    if type(neutral_site) is not bool:
        raise ValueError('Venue must be verified.')
    court = number(home_court_points)
    if not 0 <= court <= 8 or (neutral_site and court != 0):
        raise ValueError('Invalid home-court adjustment.')
    metrics = benchmark['metrics']
    for metric in ('offense', 'defense', 'tempo'):
        if number(metrics[metric]['sd']) <= 0:
            raise ValueError('Invalid national benchmark variability.')
        value = number(metrics[metric]['mean'])
        if not (45 < value < 95 if metric == 'tempo' else 60 < value < 150):
            raise ValueError('Invalid national benchmark scale.')
    ratings = {'away': away, 'home': home}
    if not team_key(away.get('team','')) or team_key(away['team']) == team_key(home.get('team','')):
        raise ValueError('Two distinct rated teams are required.')
    for rating in ratings.values():
        for metric in ('offense', 'defense', 'tempo'):
            value = number(rating[metric])
            if not (45 < value < 95 if metric == 'tempo' else 60 < value < 150):
                raise ValueError('Team rating outside its basketball scale.')
    center = (number(metrics['offense']['mean'])+number(metrics['defense']['mean']))/2
    national_tempo = number(metrics['tempo']['mean'])
    # Adjusted tempo describes a team's pace against an average opponent.
    # Combine both relative pace effects; averaging halves their departures
    # from the national baseline. Keep v0.7 reproducible for saved captures.
    possessions = ((number(away['tempo'])+number(home['tempo']))/2
        if model_version == LEGACY_POINT_MODEL_VERSION else
        number(away['tempo'])*number(home['tempo'])/national_tempo)
    if not 45 < possessions < 95:
        raise ValueError('Combined matchup pace outside the supported range.')
    pairings, points, adjustments = {}, {}, {}
    bonus_policy = OFFENSE_BONUS_POLICIES.get(model_version)
    impact = lineup_adjustment or {}
    for side, opponent in (('away','home'), ('home','away')):
        offense = number(ratings[side]['offense'])-number(metrics['offense']['mean'])
        defense = number(ratings[opponent]['defense'])-number(metrics['defense']['mean'])
        efficiency = center+offense+defense
        offense_change = number(impact.get(side,{}).get('offense_change_per_100',0))
        defense_change = -number(impact.get(opponent,{}).get('defense_improvement_per_100',0))
        player_points = possessions*(offense_change+defense_change)/100
        venue_points = court/2*(1 if side == 'home' else -1)
        baseline = possessions*efficiency/100
        bonus = progressive_offense_bonus(offense/number(metrics['offense']['sd']),
            defense/number(metrics['defense']['sd']), model_version=model_version) if bonus_policy else None
        deduction = (mirrored_defense_deduction(defense/number(metrics['defense']['sd']),
            offense/number(metrics['offense']['sd'])) if model_version == MIRRORED_DEFENSE_MODEL_VERSION else None)
        points[side] = (baseline+player_points+venue_points+(bonus['points'] if bonus else 0.)
                        -(deduction['points'] if deduction else 0.))
        if not 0 < points[side] < 200:
            raise ValueError('Implausible expected team score.')
        pairings[side] = {'baseline_efficiency':center, 'offense_deviation':offense,
            'opponent_defense_deviation':defense, 'expected_efficiency':efficiency,
            'neutral_points':baseline}
        adjustments[side] = {'player_offense_per_100':offense_change,
            'opponent_defense_per_100':defense_change, 'player_points':player_points,
            'home_court_points':venue_points}
        if bonus is not None:
            adjustments[side]['offense_bonus'] = bonus
        if deduction is not None:
            # Stored on the scoring side: this is suppression by its opponent.
            adjustments[side]['opponent_defense_deduction'] = deduction
    # Carry the pre-transfer total exactly. Equal-and-opposite score changes
    # must never manufacture a total edge or change a total's grade.
    total = points['home']+points['away']
    rebounding = None
    if model_version in (CAPPED_REBOUND_MODEL_VERSION, PERCENTAGE_REBOUND_MODEL_VERSION):
        rebounding = (matchup_transfer(away, home, season, as_of)
            if model_version == CAPPED_REBOUND_MODEL_VERSION else
            percentage_matchup_transfer(away, home, season, as_of,
                away_points=points['away'], home_points=points['home']))
        rebounding['before_away_points'] = points['away']
        rebounding['before_home_points'] = points['home']
        for side in ('away', 'home'):
            points[side] += rebounding[side+'_points']
            adjustments[side]['rebounding_points'] = rebounding[side+'_points']
            supported = (0 < points[side] < 200 if model_version == CAPPED_REBOUND_MODEL_VERSION else
                math.isfinite(points[side]) and 0 <= points[side] <= total+1e-10)
            if not supported:
                raise ValueError('Rebounding transfer produced an unsupported team score.')
        if not math.isclose(points['home']+points['away'], total, abs_tol=1e-10, rel_tol=0):
            raise ValueError('Rebounding transfer must preserve the game total.')
    payload = {'model_version':model_version, 'status':'provisional', 'as_of':clock.isoformat(),
        'tipoff':start.isoformat(), 'season':season, 'ratings_source_url':source_url,
        'ratings_observed_at':observed.isoformat(), 'benchmark_sha256':policy_digest(benchmark),
        'national_benchmark':deepcopy(benchmark), 'team_inputs':{side:{k:ratings[side][k]
            for k in ('team','offense','defense','tempo')} for side in ('away','home')},
        'possessions':possessions, 'pairings':pairings, 'adjustments':adjustments,
        'away_points':points['away'], 'home_points':points['home'],
        'margin':points['home']-points['away'], 'total':total,
        'calibrated_probabilities':False}
    if model_version != LEGACY_POINT_MODEL_VERSION:
        payload['tempo_model'] = {'method':'adjusted-tempo-ratios-v1',
            'national_tempo':national_tempo,
            'away_ratio':number(away['tempo'])/national_tempo,
            'home_ratio':number(home['tempo'])/national_tempo}
    if bonus_policy:
        payload['offense_bonus_policy'] = {'version': bonus_policy['version'], 'status': 'experimental',
            'qualifying_offense_z': VERY_STRONG_OFFENSE_Z,
            'points_by_opponent_defense': deepcopy(bonus_policy['points'])}
    if model_version == MIRRORED_DEFENSE_MODEL_VERSION:
        payload['defense_deduction_policy'] = {'version': DEFENSE_DEDUCTION_POLICY,
            'status': 'experimental', 'qualifying_defense_z': VERY_STRONG_DEFENSE_Z,
            'points_by_opponent_offense': deepcopy(DEFENSE_DEDUCTION_POINTS)}
    if rebounding is not None:
        payload['rebounding_adjustment'] = rebounding
    payload['sha256'] = policy_digest(payload)
    return payload


def independent_market_projection(away, home, benchmark, *, as_of, tipoff, source_url,
                                  home_court_points, neutral_site, lineup_adjustment=None,
                                  model_version=MODEL_VERSION):
    """Version each margin independently of the unchanged core-plus-OT total."""
    kwargs=dict(as_of=as_of,tipoff=tipoff,source_url=source_url,
        home_court_points=home_court_points,neutral_site=neutral_site,lineup_adjustment=lineup_adjustment)
    spread=from_captured_inputs(away,home,benchmark,model_version=MIRRORED_DEFENSE_MODEL_VERSION,**kwargs)
    core=from_captured_inputs(away,home,benchmark,model_version=ADJUSTED_TEMPO_MODEL_VERSION,**kwargs)
    overtime=overtime_allowance(core['total'],core['margin'],home_court=home_court_points,neutral_site=neutral_site)
    total=overtime['total_including_expected_overtime']
    spread_component=(calibrated_spread(spread) if model_version == MODEL_VERSION else
        {'model_version':MIRRORED_DEFENSE_MODEL_VERSION,'margin':spread['margin'],
         'away_points':spread['away_points'],'home_points':spread['home_points']})
    margin=spread_component['margin']
    payload=deepcopy(spread)
    payload.update(model_version=model_version,total=total,margin=margin,
        away_points=(total-margin)/2,home_points=(total+margin)/2,
        market_models={'policy':INDEPENDENT_MARKET_POLICY,
            'spread':spread_component,
            'total':{'model_version':TOTAL_MODEL_VERSION,'regulation_total':core['total'],
                'base_home_margin':core['margin'],'offense_extras_applied':False,
                'defense_extras_applied':False,'overtime':overtime,'total':total}})
    if not all(0<payload[s+'_points']<200 for s in ('away','home')):
        raise ValueError('Independent market components produced unsupported team scores.')
    payload['sha256']=policy_digest({k:v for k,v in payload.items() if k!='sha256'})
    return payload


def project(game, bundle, market, now, *, lineup_adjustment=None, home_court=None, team_history=None):
    # Reuse the established venue, source-clock, alias and availability checks.
    # Its previous scores are comparison metadata, not terms in the new score.
    legacy = legacy_project(game,bundle,market,now,lineup_adjustment=lineup_adjustment,home_court=home_court)
    benchmark = population_benchmark(bundle)
    revised = team_history is not None
    if revised and game['date'] < ACTIVE_FROM:
        raise ValueError('The revised base applies to slates from December 7, 2026.')
    model = REVISED_MODEL_VERSION if revised else MODEL_VERSION
    capture = dict(as_of=now,tipoff=game['tipoff'],source_url=bundle['source_url'],
        home_court_points=legacy['home_court_points'],neutral_site=game['neutral_site'],
        model_version=model,team_history=team_history)
    p = from_captured_inputs(legacy['away_rating'],legacy['home_rating'],benchmark,
        lineup_adjustment=lineup_adjustment,**capture)
    result = deepcopy(legacy)
    # An availability change also affects expected OT. Capture its actual
    # combined-score impact instead of subtracting only regulation points.
    baseline=p
    if any(p['adjustments'][s]['player_points']!=0 for s in ('away','home')):
        baseline=from_captured_inputs(legacy['away_rating'],legacy['home_rating'],benchmark,**capture)
    result['legacy_forecast'] = {k:legacy[k] for k in
        ('away_score','home_score','fair_home_spread','total','margin_calibration')}
    margin, total = p['margin'], p['total']
    reference = p['base_revision']['reference'] if revised else p
    spread_gap, total_gap = margin+number(market['home_spread']), total-number(market['total'])
    signed = lambda n:f'{n:+g}' if n else '0'
    result.update(away_score=round(p['away_points'],1),home_score=round(p['home_points'],1),
        possessions=p['possessions'],fair_home_spread=-margin,total=total,
        home_spread_edge=spread_gap,total_edge=total_gap,
        spread_pick=f"{game['home']} {signed(market['home_spread'])}" if spread_gap>=0 else f"{game['away']} {signed(-market['home_spread'])}",
        total_pick=f"{'Over' if total_gap>=0 else 'Under'} {market['total']:g}",
        spread_grade='Research',total_grade='Research',grade_policy=GRADE_POLICY,
        projection_engine=model,matchup_projection=p,
        baseline_away_score=baseline['away_points'],baseline_home_score=baseline['home_points'],
        lineup_margin_change=p['margin']-baseline['margin'],lineup_total_change=p['total']-baseline['total'],
        margin_calibration={'policy':SPREAD_MODEL_VERSION,'active':True,
            'neutral_margin_scale':reference['market_models']['spread']['calibration']['parameters']['scale'],
            'home_court_points':legacy['home_court_points'],'calibrated_home_margin':reference['margin'],
            'reason':'Prior-calibrated strength margin; captured court and personnel effects preserved'},
        model_status='Prior-calibrated B-only spreads; core-plus-overtime totals')
    if revised:
        result.update(away_id=game['away_id'], home_id=game['home_id'],
            model_status='Opponent-strength and pace response spreads; fitted possessions plus expected overtime totals')
    return result
