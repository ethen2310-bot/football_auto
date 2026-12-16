"""Public HTML only. Beijing times. Never turn masked labels into named books."""
import concurrent.futures as cf, csv, datetime as dt, hashlib, html, json, os, re, time, urllib.request
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
HERE=ROOT/'field'
DATA=ROOT/'data'/'field'
BASE='https://m.dongdianqiu.com/'
TZ=dt.timezone(dt.timedelta(hours=8))
def now():return dt.datetime.now(TZ)
def stamp():return now().strftime('%Y-%m-%d %H:%M:%S')
def elements(tag,s):return re.findall(fr'<{tag}\b[^>]*>(.*?)</{tag}>',s,re.S|re.I)
def clean(s):return ' '.join(html.unescape(re.sub('<[^>]*>','',s)).split())
def digest(b):return hashlib.sha256(b).hexdigest()
def get(path):
    if os.getenv('FIELD_CACHE'):
        file=Path(os.environ['FIELD_CACHE'])/path.replace('/','_')
        if not file.exists():file=file.with_suffix('.html')
        b=file.read_bytes()
    else:
        time.sleep(1)
        with urllib.request.urlopen(urllib.request.Request(BASE+path,headers={'User-Agent':'FootballResearch/5.0 (public pre-match tables)'}),timeout=25) as r:
            if not r.geturl().startswith(BASE):raise ValueError('不同来源')
            b=r.read(3000000)
    return b.decode(),digest(b)
def schedule(day):
    s,_=get('zhishu/daxiao/'+day)
    if now().strptime(day,'%Y-%m-%d').strftime('%m月%d日').replace('月0','月').lstrip('0') not in clean(elements('h1',s)[0]):raise ValueError('日期不匹配')
    rows=[]
    for tr in elements('tr',s):
        m=re.search(r'href="/yapan/(\d+)"[^>]*>(.*?)</a>',tr)
        if not m:continue
        tm=clean(elements('td',tr)[0]);pair=re.split(r'\s+vs\s+',clean(m[2]),flags=re.I)
        if len(pair)!=2 or not re.fullmatch(r'\d\d:\d\d',tm):continue
        rows.append(dict(id=m[1],kick=day+' '+tm,home=pair[0],away=pair[1]))
    return rows
def parse(s,x,kind):
    title=clean(elements('title',s)[0])
    if not re.sub(r'^周.\d+\s*','',title).startswith(x['home']+'vs'+x['away']) or 'datetime="'+x['kick'].replace(' ','T')+':00+08:00"' not in s:raise ValueError('对阵或时间冲突')
    tabs=elements('table',s);raw={}
    for j,k in enumerate(['W'] if kind=='peilv' else ['H','T']):
        tab=tabs[j];head=clean(elements('tr',tab)[0])
        if '初盘' not in head or '即时' not in head or ('大/盘/小' in head)!=(k=='T') or ('胜/平/负' in head)!=(k=='W'):raise ValueError('列名变化')
        raw[k]={}
        for row in elements('tr',tab):
            cells=list(map(clean,elements('td',row)))
            if len(cells)<3:continue
            if cells[0] in raw[k]:raise ValueError('公司重名')
            raw[k][cells[0]]=cells[1:3]
        if not raw[k]:raise ValueError('缺报价')
    return raw,title.split('｜')[-1].split('_')[0] if '｜' in title else '足球'
def collect(x):
    record=dict(x,at=stamp(),raw={},hashes={},errors=[])
    for k in ('peilv','yapan'):
        try:
            s,h=get(k+'/'+x['id'])
            raw,league=parse(s,x,k)
            record['raw'].update(raw);record['league']=league;record['hashes'][k]=h
        except Exception as exc:record['errors'].append(k+' '+str(exc)[:70])
    record['at']=stamp()
    return record
def save(path,obj):
    tmp=path.with_suffix('.tmp')
    tmp.write_text(json.dumps(obj,ensure_ascii=False,separators=(',',':')),encoding='utf8')
    tmp.replace(path)
def secondary():
    """Independent public download. No Asian opening evidence or strict signals."""
    import io
    if os.getenv('FIELD_CACHE'):
        b=(Path(os.environ['FIELD_CACHE'])/'fixtures.csv').read_bytes()
    else:
        with urllib.request.urlopen('https://www.football-data.co.uk/fixtures.csv',timeout=20) as resp:
            b=resp.read(2000000)
    games=[]
    for row in csv.DictReader(io.StringIO(b.decode('utf-8-sig',errors='replace'))):
        if not row.get('Time'):continue
        # UK publication time, using the last Sundays in March and October
        t=dt.datetime.strptime(row['Date']+' '+row['Time'],'%d/%m/%Y %H:%M')
        def sunday(month):
            d=dt.datetime(t.year,month,31,1)
            return d-dt.timedelta(days=(d.weekday()+1)%7)
        t=t.replace(tzinfo=dt.timezone(dt.timedelta(hours=int(sunday(3)<=t<sunday(10))))).astimezone(TZ)
        if t<=now() or t>now()+dt.timedelta(days=4):continue
        home,away=row['HomeTeam'],row['AwayTeam']
        odds={}
        for k,label in [('B365','Bet365'),('BV','BetVictor'),('BFD','Betfair')]:
            z=[row.get(k+i,'') for i in 'HDA']
            if all(re.fullmatch(r'[0-9.]+',a or '') and float(a)>1 for a in z):
                odds[label]=[' / '.join(z),'']
        games.append(dict(kick=t.strftime('%Y-%m-%d %H:%M'),home=home,away=away,league=row['Div'],raw=dict(W=odds),at=stamp(),id='FD'+digest((t.isoformat()+home+away).encode())[:14],active=False,errors=[],secondary=True))
    return games

def build():
    DATA.mkdir(parents=True,exist_ok=True)
    file=DATA/'board.json'
    old=json.loads(file.read_text(encoding='utf8')) if file.exists() else {'rows':[]}
    rows={x['id']:x for x in old['rows'] if x['kick']>(now()-dt.timedelta(days=2)).strftime('%Y-%m-%d %H:%M')}
    errors=[];active={};conflicts=set()
    for n in range(3):
        day=str(now().date()+dt.timedelta(days=n))
        try:
            found=schedule(day)
            if not found:errors.append(day+' 无有效赛程')
            for x in found:
                if x['kick']<=stamp():continue
                key=x['id']
                if key in rows and any(rows[key][k]!=x[k] for k in x):
                    conflicts.add(key);errors.append(key+' 赛程变化');continue
                active[key]=x
                rows.setdefault(key,dict(x,raw={},errors=[]))
        except Exception as exc:errors.append(day+' '+str(exc)[:70])
    for k,v in rows.items():v['active']=k in active and k not in conflicts
    todo=[x for x in active.values() if rows[x['id']]['active']]
    todo.sort(key=lambda x:(rows[x['id']].get('attempt',''),x['kick']))
    # Reserve slots for matches approaching kickoff while rotating the rest.
    near=[x for x in todo if x['kick']<=(now()+dt.timedelta(hours=2)).strftime('%Y-%m-%d %H:%M')][:12]
    todo=near+[x for x in todo if x not in near]
    count=0
    with cf.ThreadPoolExecutor(3) as pool:
        for r in pool.map(collect,todo[:36]):
            x=rows[r['id']];x.update(attempt=r['at'],errors=r['errors'])
            if r['at']>=x['kick'] or r['errors']:continue
            if 'raw' in x and x['raw'] and any(v[0]!=r['raw'].get(k,{}).get(b,[None])[0] for k,t in x['raw'].items() for b,v in t.items() if b in r['raw'].get(k,{})):
                x['changed']=True
            if not x['raw'] or x['raw']!=r['raw']:
                with (DATA/(r['kick'][:10]+'.jsonl')).open('a',encoding='utf8') as f:f.write(json.dumps(r,ensure_ascii=False)+'\n')
            x.update(r);count+=1
    if not count:
        try:
            fallback=secondary()
            if not fallback:errors.append('备用 CSV 无未来赛事')
            for v in fallback:rows[v['id']]=v
        except Exception as exc:errors.append('备用 CSV '+str(exc)[:65])
        errors.append('本轮未取得新双页数据，原记录仅供查阅')
    else:
        rows={k:x for k,x in rows.items() if not x.get('secondary')}
    board=dict(at=stamp(),ok=count,total=len(todo),errors=errors,rows=sorted(rows.values(),key=lambda x:x['kick']))
    if not board['rows'] and old['rows']:
        board['rows']=old['rows'];errors.append('显示上次留档')
        for x in board['rows']:x['active']=False
    save(file,board)
    text=(HERE/'board.html').read_text(encoding='utf8').replace('__BOARD__',json.dumps(board,ensure_ascii=False,separators=(',',':')).replace('<',r'\u003c'))
    (ROOT/'index.html').write_text(text,encoding='utf8')
    print(board['at'],count,len(todo),errors)
    if not count and os.getenv('GITHUB_ACTIONS'):print('::warning::No new paired HTML evidence. Read-only archive retained.')
if __name__=='__main__':build()
