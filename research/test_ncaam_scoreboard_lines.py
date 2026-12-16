from datetime import datetime, timezone, timedelta
from shared.ncaam_scoreboard_lines import SOURCE, scoreboard_market

NOW = datetime(2026, 12, 16, 17, 30, tzinfo=timezone.utc)
GAME = dict(game_id='401906788', date='2026-12-16', tipoff='2026-12-16T23:00:00Z',
            away='West Georgia Wolves', home='Georgia Bulldogs', away_id='2698', home_id='61',
            status='STATUS_SCHEDULED')
COMMON = {'Date':GAME['date'],'Game ID':GAME['game_id'],'Game Key':f"{GAME['date']}|ncaam|{GAME['game_id']}",
          'Game Time':GAME['tipoff'],'Away Team':GAME['away'],'Home Team':GAME['home'],
          'Away Team ID':GAME['away_id'],'Home Team ID':GAME['home_id'],'Updated At':NOW.isoformat(),
          'Source':SOURCE,'Source URL':'https://www.scoresandodds.com/ncaab/georgia-vs-west-georgia',
          'Provider Event ID':'236970190'}
SPREAD = {**COMMON,'Market':'Spread','Selection':GAME['home'],'Line':'-29.5'}
TOTAL = {**COMMON,'Market':'Total','Selection':'O/U','Line':'161.5'}


def test_native_builder_uses_the_verified_scoreboard_pair_as_lines_only():
    market = scoreboard_market(GAME, [SPREAD,TOTAL], NOW)
    assert (market['home_spread'], market['total']) == (-29.5,161.5)
    assert market['source'] == SOURCE and market['quote_kind'] == 'scoreboard_lines_only'
    assert set(market) == {'home_spread','total','as_of','source','source_url','provider_id','quote_kind'}


def test_rejects_partial_conflicting_or_stale_pairs_and_started_games():
    for bad in ([SPREAD], [SPREAD,TOTAL,TOTAL],
        [SPREAD,{**TOTAL,'Game Time':'2026-12-16T23:00:01Z'}],
        [SPREAD,{**TOTAL,'Updated At':(NOW-timedelta(minutes=1)).isoformat()}],
        [SPREAD,{**TOTAL,'Provider Event ID':'11'}],
        [SPREAD,{**TOTAL,'Home Team ID':'1'}], [SPREAD,{**TOTAL,'Source':'ScoresAndOdds'}]):
        assert scoreboard_market(GAME, bad, NOW) is None
    assert scoreboard_market(GAME, [SPREAD,TOTAL], NOW+timedelta(minutes=91)) is None
    assert scoreboard_market(GAME, [SPREAD,TOTAL], NOW-timedelta(seconds=1)) is None
    assert scoreboard_market({**GAME,'status':'STATUS_IN_PROGRESS'}, [SPREAD,TOTAL], NOW) is None
