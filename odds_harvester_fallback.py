#!/usr/bin/env python3
"""
OddsHarvester 自动兜底网页爬虫（GitHub Actions + 本地通用）
==============================================================
当免费 CSV / 常规通道未采集到完整的皇冠（Crown）+ 平博（Pinnacle）初赔数据时，
自动调用 OddsHarvester（若已安装） 抓取 OddsPortal 公开赔率页，
输出标准 JSON 至 data/oddsportal_auto.json 供 backfill_odds_crawler.py 合并入库。
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BJ_TZ = timezone(timedelta(hours=8))


def count_missing_crown_pin(snap_db: Path) -> Tuple[int, List[str]]:
    """统计 SQLite 中尚未采集到皇冠或平博初赔的未开赛/采集中场次数量。"""
    if not snap_db.exists():
        return 0, []
    conn = sqlite3.connect(snap_db)
    missing_keys: List[str] = []
    try:
        rows = conn.execute(
            "SELECT match_key, lifecycle_state, latest_payload_json FROM prematch_snapshots WHERE lifecycle_state IN ('REGISTERED', 'COLLECTING')"
        ).fetchall()
        for mk, lc, pjson in rows:
            if lc == "REGISTERED":
                missing_keys.append(mk)
                continue
            try:
                pl = json.loads(pjson or "{}")
            except Exception:
                pl = {}
            has_crown = pl.get("CROWN_INIT_H") is not None and pl.get("CROWN_INIT_T") is not None
            has_pin = pl.get("PIN_OPEN_AH") is not None and pl.get("PIN_MAIN_OU_LINE") is not None
            if not (has_crown and has_pin):
                missing_keys.append(mk)
    finally:
        conn.close()
    return len(missing_keys), missing_keys

import math, os, time, tempfile, unicodedata
from urllib.parse import urlsplit
from collections import defaultdict
UTC=timezone.utc

def stamp(value):
    s=str(value).replace(' UTC','+00:00').replace('Z','+00:00')
    dt=datetime.fromisoformat(s)
    return int((dt if dt.tzinfo else dt.replace(tzinfo=UTC)).timestamp())

def name(value):
    return ' '.join(re.findall(r'[a-z0-9]+',unicodedata.normalize('NFKD',value.casefold()).encode('ascii','ignore').decode()))

def team(value):
    parts=name(value).split()
    return ' '.join(p for p in parts if p not in {'fc','afc','sc','nk','fk','tc','ac'}) or name(value)

def extract(item,now):
    """Read only dated opening outcomes from UTC full-time history, never substitute current prices."""
    ko=stamp(item['match_date'])
    captured=stamp(item['scraped_date'])
    if not now-900<=captured<=now<ko or any(item.get(k) not in (None,'','-') for k in ('home_score','away_score')): return {}
    pairs=defaultdict(list)
    for k,rows in item.items():
        m=re.fullmatch(r'(asian_handicap|over_under)_([+-]?\d+(?:_\d+)?)_market',k)
        if not m or not isinstance(rows,list): continue
        line=float(m[2].replace('_','.'))
        if not (line*4).is_integer() or (m[1]=='over_under' and line<=0): continue
        for row in rows:
            book=str(row.get('bookmaker_name','')).strip().lower()
            if book not in ('crown','pinnacle') or row.get('period')!='FullTime': continue
            try:
                a,b=row['odds_history_data']
                legs=[x['opening_odds'] for x in (a,b)]
                odds=[float(x['odds']) for x in legs]
                times=[stamp(x['timestamp']) for x in legs]
                if min(times)<=0 or max(times)>captured or any(not math.isfinite(x) or x<=1 for x in odds): continue
            except (ValueError,KeyError,TypeError,OverflowError): continue
            market=('crown' if book=='crown' else 'pin')+('_h' if m[1]=='asian_handicap' else '_t')
            pairs[market].append(dict(line=line,decimal=odds,times=times))
    out={}
    for market,options in pairs.items():
        # Earliest complete pair. Concurrent alternative lines cannot prove which was main.
        first=min(max(x['times']) for x in options)
        initial=[x for x in options if max(x['times'])==first]
        if len(initial)==1: out[market]=initial[0]
    return out

def call(args,timeout):
    with tempfile.TemporaryDirectory() as d:
        path=Path(d)/'batch.json'
        cmd=[sys.executable,'-m','oddsharvester','upcoming','-s','football','--headless','--timezone','UTC','--format','json','--output',str(path),*args]
        env={k:v for k,v in os.environ.items() if k in ('PATH','HOME','LANG','TZ','PYTHONPATH','PLAYWRIGHT_BROWSERS_PATH','SYSTEMROOT','TEMP','TMP','LOCALAPPDATA','USERPROFILE')}
        try:
            res=subprocess.run(cmd,cwd=d,env=env,timeout=timeout,capture_output=True,text=True)
            if res.returncode or not path.exists():
                print('[V47] CLI failed',res.returncode, (res.stderr or res.stdout)[-1600:])
                return []
            data=json.loads(path.read_text('utf8'))
            return data if isinstance(data,list) else []
        except (OSError,ValueError,subprocess.TimeoutExpired) as e:
            print('[V47] CLI error',type(e).__name__)
            return []

def targets(db,now):
    if not db.exists(): return []
    with sqlite3.connect(db) as c:
        c.row_factory=sqlite3.Row
        return [dict(r) for r in c.execute("""SELECT r.fixture_id,r.kickoff_ts,f.home_team,f.away_team,r.bet_signal,r.rule_reason
          FROM radar_24h_snapshots r JOIN fixtures_catalog f USING(fixture_id)
          WHERE r.status_short='NS' AND f.status_short='NS' AND r.is_locked=0 AND r.kickoff_ts=f.kickoff_ts
          AND r.kickoff_ts>? AND (r.rule_reason LIKE '%缺皇冠%' OR r.rule_reason LIKE '%缺平博%')
          ORDER BY r.kickoff_ts,r.fixture_id""",(now+300,))]

def run(db,out):
    now=int(time.time())
    fixtures=targets(db,now)
    print('[V47] live pending targets:',len(fixtures),flush=True)
    status=out.with_name('harvest_status.json')
    def summary(urls,n):
        status.write_text(json.dumps(dict(targets=len(fixtures),matched=urls,records=n,ts=int(time.time()))),encoding='utf8')
    if not fixtures:
        summary(0,0)
        return 0
    bykey=defaultdict(list)
    for f in fixtures:
        h,a=team(f['home_team']),team(f['away_team'])
        if h and a and h!=a: bykey[f['kickoff_ts'],h,a].append(f)
    days=sorted({datetime.fromtimestamp(k[0],UTC).strftime('%Y%m%d') for k in bykey})
    candidates={}
    ranks={}
    listed=0
    for day in days[:3]:
        links=call(['-d',day,'--links-only'],60)
        listed+=len(links)
        print('[V47] listing',day,len(links),flush=True)
        print('[V47] sample:',[(str(x.get('match_link','')).split('?')[0][:150], x.get('kickoff_utc')) for x in links[:2]])
        for x in links:
            url=x.get('match_link','')
            if not isinstance(url,str) or not url.startswith(('https://www.oddsportal.com/football/','https://www.oddsportal.com/match/','https://oddsportal.com/football/')) or ',' in url: continue
            try: ko=stamp(x['kickoff_utc'])
            except (ValueError,KeyError,TypeError): ko=None
            tokens=set(name(urlsplit(url).path).split())
            # Links are discovery only. Require both ordered teams and exact UTC on the detail page.
            scores=[]
            for k,fs in bykey.items():
                if len(fs)!=1: continue
                left,right=[set(s.split())-{'al','city','united','club','sport','u21','u22','u23','women','w'} for s in k[1:]]
                hits=[len(v & tokens) for v in (left,right)]
                if (not ko or ko==k[0]) and all(hits):
                    scores.append((sum(hits)+int(ko==k[0]),k))
            scores.sort(reverse=True)
            if scores and (len(scores)==1 or scores[0][0]>scores[1][0]):
                f=bykey[scores[0][1]][0]
                fid=f['fixture_id']
                if scores[0][0]>ranks.get(fid,0):
                    ranks[fid]=scores[0][0]
                    candidates[fid]=(url,f)
    print('[V47] matched listing URLs:',len(candidates),flush=True)
    found=[]
    ids=list(candidates)
    batches=defaultdict(dict)
    if ids:
        i=(now//3600*4)%len(ids)
        for fid in (ids[i:]+ids[:i])[:4]:
            url,f=candidates[fid]
            book='Crown' if '皇冠' in f['rule_reason'] else 'Pinnacle'
            batches[book][url]=f
        for book,batch in batches.items():
            market='over_under' if book=='Pinnacle' else 'asian_handicap,over_under'
            records=call(['--match-link',','.join(batch),'--market',market,'--target-bookmaker',book,'--concurrency','1','--odds-history'],min(240,90*len(batch)))
            print('[V47] details',book,len(batch),'returned',len(records),flush=True)
            for x in records:
                try:
                    k=(stamp(x['match_date']),team(x['home_team']),team(x['away_team']))
                    if len(bykey.get(k,()))!=1: continue
                    f=bykey[k][0]
                    pair=candidates.get(f['fixture_id'])
                    if not pair: continue
                    url=pair[0]
                    if batch.get(url)!=f:
                        print('[V47] identity mismatch',k,flush=True)
                        continue
                    result=extract(x,int(time.time()))
                    print('[V47] accepted markets',list(result),flush=True)
                    if result:
                        found.append(dict(fixture_id=f['fixture_id'],kickoff=k[0],captured=int(time.time()),source=url,markets=result))
                except (KeyError,TypeError,ValueError,AttributeError): continue
    out.parent.mkdir(exist_ok=True,parents=True)
    history=out.parent/'harvester_history'
    history.mkdir(exist_ok=True)
    if found:
        (history/f'{now}.json').write_text(json.dumps(found,ensure_ascii=False),encoding='utf8')
    tmp=out.with_suffix('.tmp')
    tmp.write_text(json.dumps(found,ensure_ascii=False),encoding='utf8')
    tmp.replace(out)
    print('[V47] new evidence records:',len(found),flush=True)
    summary(len(candidates),len(found))
    return 0 if listed else 2

def index(data_dir):
    result=defaultdict(list)
    for path in sorted((data_dir/'harvester_history').glob('*.json')):
        if not path.stem.isdigit() or int(path.stem)<time.time()-7*86400: continue
        try:
            for row in json.loads(path.read_text(encoding='utf8')):
                if row['source'].startswith(('https://www.oddsportal.com/football/','https://www.oddsportal.com/match/','https://oddsportal.com/football/')):
                    result[(row['fixture_id'],row['kickoff'])].append(row)
        except (OSError,ValueError,TypeError,AttributeError,KeyError): continue
    return result

def opening(records,now,ko,cutoff,lead):
    found={}
    conflicts=set()
    for row in records:
        captured=row['captured']
        if not captured<=now<ko or captured>ko-cutoff*60: continue
        for key,x in row['markets'].items():
            if max(x['times'])>min(captured,ko-3600*lead): continue
            if key in found and found[key][0]!=str(x['line']): conflicts.add(key)
            found.setdefault(key,(str(x['line']),datetime.fromtimestamp(captured,UTC).isoformat(),x['decimal']))
    return {k:v for k,v in found.items() if k not in conflicts}

if __name__=='__main__':
    ap=argparse.ArgumentParser()
    ap.add_argument('--snapshot-db',type=Path,default=Path('data/football_auto.sqlite'))
    ap.add_argument('--output',type=Path,default=Path('data/oddsportal_auto.json'))
    args=ap.parse_args()
    raise SystemExit(run(args.snapshot_db,args.output))
