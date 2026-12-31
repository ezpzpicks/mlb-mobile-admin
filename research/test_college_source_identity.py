from datetime import datetime, timezone
import json
from pathlib import Path
from shared.college_source_identity import college_source_id, college_aliases_for_id, matches_college_source_id
from shared.ncaaf_auto_builder import MarketGame, team_key, match_schedule
from scripts.run_ncaam_builder import bind_market

def test_all_school_crosswalks():
    registry=json.loads((Path(__file__).parents[1]/'shared/data/collegeSourceIdentity.json').read_text())
    for sport,count in [('NCAAM',365),('NCAAF',138)]:
        assert len(registry[sport])==count
        for school_id,row in registry[sport].items():
            assert row['scoresAndOdds'] and row['covers']
            for name in [row['name'],*row['aliases'],*row['scoresAndOdds'],*row['covers']]:
                assert college_source_id(sport,name)==school_id, (sport,school_id,name)
            assert college_aliases_for_id(sport,school_id)==row['aliases']

def test_source_aliases_bind_correct_game_and_reject_wrong_identity():
    now=datetime(2026,12,31,18,30,tzinfo=timezone.utc)
    tip=datetime(2026,12,31,19,0,tzinfo=timezone.utc)
    market=MarketGame('2026-12-31','Louisiana-Monroe','Old Dominion',tip,now,-13.5,139.5,None,None,'source')
    game={'away_id':'2433','home_id':'295','away_aliases':['UL Monroe Warhawks'],'home_aliases':['Old Dominion Monarchs'],
          'tipoff':tip.isoformat(),'neutral_site':False}
    assert bind_market(game,[market])['home_spread']==-13.5
    assert bind_market({**game,'away_id':'309'},[market]) is None
    assert bind_market(game,[market,market]) is None
    assert not matches_college_source_id('NCAAM','Louisiana','2433',['Louisiana'])
    assert team_key('App State Mountaineers')==team_key('Appalachian State')
    assert team_key('Louisiana-Monroe')==team_key('UL Monroe Warhawks')
    assert team_key('Miami OH')!=team_key('Miami FL')
    assert team_key('Virginia')!=team_key('West Virginia')
    assert team_key('Utah')!=team_key('Utah State')
