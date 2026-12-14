"""Optional iSports main FT initial prices. Do not use these as execution odds."""
import json, math, os, time, unicodedata
from collections import defaultdict
from datetime import datetime, timezone
from urllib.parse import urlencode
from urllib.request import build_opener, HTTPRedirectHandler

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None

def request(path, **params):
    query=urlencode(dict(params,api_key=os.environ['ISPORTS_API_KEY']))
    with build_opener(NoRedirect()).open('https://api.isportsapi.com/sport/football/'+path+'?'+query,timeout=18) as resp:
        body=json.load(resp)
    if str(body.get('code'))!='0' or not body.get('data'):
        raise ValueError('Empty or invalid feed')
    return body['data']

def identity(ts,home,away):
    def norm(s):
        return ' '.join(unicodedata.normalize('NFC',s).casefold().split())
    return int(ts),norm(home),norm(away)

def parse(fixtures,schedule,odds,captured,cutoff):
    local=defaultdict(list)
    external=defaultdict(list)
    for f in fixtures:
        local[identity(f['kickoff_ts'],f['home_team'],f['away_team'])].append(f['fixture_id'])
    for x in schedule:
        if str(x.get('status'))=='0' and str(x.get('matchId')).isdigit():
            external[identity(x['matchTime'],x['homeName'],x['awayName'])].append(str(x['matchId']))
    prices=defaultdict(lambda:defaultdict(list))
    for market in ('handicap','overUnder'):
        for raw in odds.get(market,[]):
            if not isinstance(raw,str): continue
            a=[v.strip() for v in raw.split(',')]
            ts=10 if market=='handicap' else 8
            if len(a)<ts+2 or a[1]!='3': continue
            if market=='handicap' and a[8].lower() not in ('false','0'): continue
            try:
                line,u,v=map(float,a[2:5])
                if not all(map(math.isfinite,(line,u,v))) or min(u,v)<=0 or not (line*4).is_integer(): continue
                if market=='overUnder' and line<=0: continue
                if not 0<int(a[ts])<=captured: continue
            except ValueError:
                continue
            prices[a[0]][market].append((line,raw))
    for key,ids in local.items():
        if len(ids)!=1 or len(external[key])!=1 or captured>=key[0]-60*cutoff: continue
        mid=external[key][0]
        markets=prices[mid]
        if any(len(v)>1 for v in markets.values()): continue
        if not markets: continue
        h=markets.get('handicap',[(None,None)])[0]
        t=markets.get('overUnder',[(None,None)])[0]
        yield (ids[0],key[0],mid,captured,None if h[0] is None else -h[0],t[0],h[1],t[1])

def sync(store,cutoff):
    if not os.getenv('ISPORTS_API_KEY','').strip(): return
    try:
        fixtures=[f for f in store.get_fixtures_in_window(now_ts=int(time.time()),hours_back=0,hours_ahead=48) if f['status_short']=='NS']
        days=sorted({datetime.fromtimestamp(f['kickoff_ts'],timezone.utc).date().isoformat() for f in fixtures})
        if not days: return
        schedule=[]
        for i,day in enumerate(days):
            if i: time.sleep(61)
            schedule.extend(request('schedule',date=day))
        odds=request('odds/main',companyId='3')
        rows=list(parse(fixtures,schedule,odds,int(time.time()),cutoff))
        with store._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS crown_initial_isports(
            fid INTEGER,ko INTEGER,provider_id TEXT,downloaded INTEGER,h REAL,t REAL,
            ah_raw TEXT,ou_raw TEXT,PRIMARY KEY(fid,ko,downloaded))""")
            db.executemany('INSERT OR IGNORE INTO crown_initial_isports VALUES(?,?,?,?,?,?,?,?)',rows)
        print('[Crown] verified identity and initial prices:',len(rows))
    except Exception as exc:
        print('[Crown] unavailable:',type(exc).__name__)

def read(store,fid,ko,now,cutoff):
    if not os.getenv('ISPORTS_API_KEY','').strip() or not ko or now>=ko: return None
    with store._connect() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='crown_initial_isports'").fetchone(): return None
        rows=db.execute('SELECT * FROM crown_initial_isports WHERE fid=? AND ko=? AND downloaded<=? AND downloaded<? ORDER BY downloaded DESC',(fid,ko,now,ko-60*cutoff)).fetchall()
    if not rows or any(len({r[k] for r in rows if r[k] is not None})>1 for k in ('provider_id','h','t')): return None
    return rows[0]
