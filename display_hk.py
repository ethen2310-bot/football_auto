"""Presentation only. Never change the model input, raw feed or settlement ledger."""
from pathlib import Path
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json

from datetime import datetime

ROOT = Path(__file__).resolve().parent
LABELS = json.loads((ROOT/'display_zh.json').read_text('utf-8'))
ALIASES = {v.casefold():k for k,v in json.loads((ROOT/'team_name_map.json').read_text('utf-8-sig')).items() if isinstance(v,str) and any('\u4e00'<=ch<='\u9fff' for ch in k)}
STATUS = dict(NS='未开赛',TBD='时间待定',HT='中场',FT='完场',ET='加时',P='点球大战',AET='加时完场',PEN='点球完场',PST='延期',SUSP='暂停',INT='中断',CANC='取消',ABD='腰斩',AWD='判定结果',WO='弃权',BT='短休',LIVE='进行中',scheduled='未开赛')
STATUS.update({'1H':'上半场','2H':'下半场'})
def line_cn(line, total=False):
    if line in (None,'','—','-'): return '—'
    try:
        x=float(line)
        n=abs(x)
        if n>30 or not (n*4).is_integer(): return str(line)
    except (ValueError,TypeError): return str(line)
    if total:
        return (f'{n-.25:g}/{n+.25:g}' if int(n*4)%2 else f'{n:g}')+'球'
    if not x: return '平手'
    names=['平手','平/半','半球','半/一','一球','一球/球半','球半','球半/两球','两球','两球/两球半','两球半','两球半/三球','三球','三球/三球半','三球半','三球半/四球','四球']
    return ('主让' if x<0 else '主受让')+(names[int(n*4)] if n<=4 else line_cn(n,True))

def direction(side,line):
    if line in (None,'','—'): return side or '—'
    if side in ('主队','客队','主','客'): return side+' · '+line_cn(line)
    if side in ('大球','小球','大','小'): return side[0]+' '+line_cn(line,True)
    return (side or '')+' '+str(line)

def water(snap,line,row):
    if not snap or line in (None,'','—'): return '—'
    try:
        if Decimal(str(line))!=Decimal(snap['line']): return '—'
        captured=datetime.fromisoformat(snap['captured_utc_iso'].replace('Z','+00:00'))
        if captured>=datetime.fromisoformat(row['kickoff_iso'].replace('Z','+00:00')) or captured>datetime.fromisoformat(row['updated_utc_iso'].replace('Z','+00:00')): return '—'
        vals=[Decimal(str(snap[k])) for k in ('home_or_over','away_or_under')]
        if any(not v.is_finite() or v<=1 for v in vals): return '—'
        return '  '.join(k+str((v-1).quantize(Decimal('0.01'),rounding=ROUND_HALF_UP)) for k,v in zip(('主','客') if snap['market']=='AH' else ('大','小'),vals))
    except (KeyError,ValueError,TypeError,InvalidOperation,AttributeError): return '—'

def enrich(conn,radar,locked):
    fixtures={}
    quotes={}
    import odds_harvester_fallback as hv
    web={}
    if conn:
        db_file=conn.execute('PRAGMA database_list').fetchone()[2]
        if db_file: web=hv.index(Path(db_file).parent)
    if conn:
        tables={r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'fixtures_catalog' in tables:
            fixtures={r['fixture_id']:dict(r) for r in conn.execute('SELECT fixture_id, country, league_id FROM fixtures_catalog')}
        if 'odds_snapshots_raw' in tables:
            for q in conn.execute("""SELECT s.* FROM odds_snapshots_raw s JOIN radar_24h_snapshots r USING(fixture_id)
            WHERE s.is_main_line=1 AND ((s.bookmaker='Pinnacle' AND s.market='OU') OR
            (s.bookmaker='Crown' AND s.market IN ('AH','OU'))) ORDER BY s.captured_utc_iso,s.snapshot_id"""):
                quotes.setdefault((q['fixture_id'],q['bookmaker'],q['market']),dict(q))
    for r in radar+locked:
        fid=r['fixture_id']
        f=fixtures.get(fid,{})
        country=f.get('country','')
        teams=(r.get('match_name') or '').split(' vs ')
        r['cn_match']=' 对 '.join(LABELS['teams'].get(country+'|'+t,ALIASES.get(t.casefold(),t)) for t in teams)
        r['cn_league']=LABELS['leagues'].get(str(f.get('league_id')),r.get('league_name',''))
    for r in radar:
        for key,book,market in [('pin_init_t','Pinnacle','OU'),('crown_init_t','Crown','OU'),('crown_init_h','Crown','AH')]:
            r[key+'_hk']=water(quotes.get((r['fixture_id'],book,market)),r.get(key),r)

            records=web.get((r['fixture_id'],r['kickoff_ts']),[])
            if not records or r.get('is_locked'): continue
            match=hv.opening(records,hv.stamp(r['updated_utc_iso']),r['kickoff_ts'],0,0).get(key.replace('_init',''))
            if not match or match[0]!=str(r.get(key)): continue
            if book=='Crown' and 'ODDSPORTAL_CROWN_OPEN' not in (r.get('asian_source_tag') or ''): continue
            if book=='Pinnacle' and 'ODDSPORTAL_PIN_OPEN' not in (r.get('asian_source_tag') or ''): continue
            r[key+'_hk']='  '.join(k+str((Decimal(str(v))-1).quantize(Decimal('0.01'),rounding=ROUND_HALF_UP)) for k,v in zip(('主','客') if market=='AH' else ('大','小'),match[2]))+' · 网页'
