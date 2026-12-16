"""Read exact saved quote-only lines from the public NCAAM collector."""
from datetime import timedelta
import re

from shared.ncaaf_auto_builder import number, timestamp

DATASET = 'ncaam_scoreboard_lines'
SOURCE = 'ScoresAndOdds scoreboard (lines only)'
MAXIMUM_AGE = timedelta(minutes=90)


def scoreboard_market(game, rows, now):
    game_id = game['game_id']
    tip = timestamp(game['tipoff'])
    if game['status'] != 'STATUS_SCHEDULED' or not tip or tip <= now:
        return None
    expected = {
        'Date': game['date'], 'Game ID': game_id, 'Game Key': f"{game['date']}|ncaam|{game_id}",
        'Away Team': game['away'], 'Home Team': game['home'],
        'Away Team ID': game['away_id'], 'Home Team ID': game['home_id'], 'Source': SOURCE,
    }
    selected = {}
    for market, selection in (('Spread', game['home']), ('Total', 'O/U')):
        candidates = [r for r in rows if r.get('Game ID') == game_id and r.get('Market') == market]
        if len(candidates) != 1:
            return None
        row = candidates[0]
        observed = timestamp(row.get('Updated At'))
        source_url, sid = row.get('Source URL', ''), row.get('Provider Event ID', '')
        if (not all(row.get(k) == v for k, v in expected.items()) or row.get('Selection') != selection
            or timestamp(row.get('Game Time')) != tip or not observed
            or not timedelta(0) <= now-observed <= MAXIMUM_AGE
            or not re.fullmatch(r'https://www\.scoresandodds\.com/ncaab/[a-z0-9-]+', source_url)
            or not sid.isdigit()):
            return None
        selected[market] = (number(row.get('Line')), observed, source_url, sid)
    home, observed, url, sid = selected['Spread']
    total, *proof = selected['Total']
    if home is None or abs(home)>100 or total is None or not 0<total<300 or proof != [observed,url,sid]:
        return None
    return {'home_spread':home,'total':total,'as_of':observed.isoformat(),'source':SOURCE,
            'source_url':url,'provider_id':f'scoresandodds:ncaab:{sid}','quote_kind':'scoreboard_lines_only'}
