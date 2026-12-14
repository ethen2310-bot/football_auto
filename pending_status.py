"""Describe the first blocker reported by the frozen engine, including old records."""
def blocker(reason, h=None, t=None):
    reason=reason or ''
    if '缺少 M0 强队胜率' in reason: return 'P','缺强队胜率 P'
    if '缺少 M0 直接2.5' in reason: return 'O','缺大球概率 O'
    if '缺平博' in reason: return 'PIN','平博初盘不合格或缺失'
    if '缺皇冠' in reason:
        missing=[]
        if h in (None,'','—'): missing.append('让球')
        if 'T1' not in reason and t in (None,'','—'): missing.append('大小')
        return 'CROWN','缺皇冠'+('及'.join(missing) or '初盘')
    return 'OTHER','其他证据待复核'

def pending(reason,h=None,t=None):
    return '待核·'+blocker(reason,h,t)[1]

def describe(rows,conn,lead):
    for r in rows:
        if '待核' not in (r.get('bet_signal') or ''): continue
        kind,label=blocker(r.get('rule_reason'),r.get('crown_init_h'),r.get('crown_init_t'))
        if kind=='PIN':
            q=conn.execute("""SELECT captured_utc_iso FROM odds_snapshots_raw WHERE
              fixture_id=? AND bookmaker='Pinnacle' AND market='OU' AND is_main_line=1
              ORDER BY captured_utc_iso, snapshot_id LIMIT 1""",(r['fixture_id'],)).fetchone()
            if q:
                from datetime import datetime
                try:
                    hours=(r['kickoff_ts']-datetime.fromisoformat(q[0].replace('Z','+00:00')).timestamp())/3600
                    if 0<hours<lead:
                        label='平博首采过晚'
                        r['detail']=f'首采距开赛 {hours:.2f} 小时，要求至少 {lead:g} 小时'
                except (ValueError,TypeError,AttributeError): pass
        r['blocker']=kind
        r['bet_signal']='待核·'+label
        stage='已封存，不回填' if r.get('is_locked') else ('非赛前状态' if r.get('status_short')!='NS' else '未封存，下轮复查')
        r['detail']=' · '.join(filter(None,[stage,r.get('detail')]))
