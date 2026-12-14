from odds_harvester_fallback import extract,opening,run,index
from unittest.mock import patch
from datetime import datetime,timezone
from pathlib import Path
import tempfile,time,sqlite3
def test_history():
    now=int(time.time())
    iso=lambda t:datetime.fromtimestamp(t,timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
    item=dict(home_team='Home',away_team='Away',match_date=iso(now+86400),scraped_date=iso(now))
    row=dict(bookmaker_name='Crown',period='FullTime',odds_history_data=[{'opening_odds':dict(timestamp=iso(now-100),odds=v)} for v in (1.95,1.88)])
    item['asian_handicap_-0_75_market']=[row]
    item['over_under_2_75_market']=[dict(row,bookmaker_name='Pinnacle')]
    assert extract(item,now)['crown_h']['line']==-.75
    for changes in [dict(period='1stHalf'),dict(bookmaker_name='CrownBet'),dict(odds_history_data=[{}]),dict(odds_history_data=[{'opening_odds':dict(timestamp=iso(now+1),odds=2)}]*2)]:
        assert 'crown_h' not in extract(dict(item,**{'asian_handicap_-0_75_market':[dict(row,**changes)]}),now)
    with tempfile.TemporaryDirectory() as d:
        db=Path(d)/'fixture.db'
        out=Path(d)/'batch.json'
        f=dict(fixture_id=7,kickoff_ts=now+86400,home_team='Home',away_team='Away',rule_reason='缺皇冠初盘')
        with patch('odds_harvester_fallback.targets',return_value=[f]),patch('odds_harvester_fallback.call',side_effect=[[dict(match_link='https://www.oddsportal.com/football/home-away/',kickoff_utc=item['match_date'])],[item]]):
            assert run(db,out)==0
        rows=index(Path(d))[(7,now+86400)]
        assert opening(rows,now+5,now+86400,5,12)['crown_h'][0]=='-0.75'
        assert not opening(rows,now-1,now+86400,5,12)
        assert not opening(rows,now+5,now+86400,5,25)
if __name__=='__main__':
    test_history()
