#!/usr/bin/env python3
"""
足球赔率自动采集与 T-15 分钟临盘守护脚本 v4.6（双边最晚/未来时间戳拦截 + UTC对象比较 + G3/P2重启一致性 + 旧版A级降级同步 + 版本入库）
================================================================================
完整落实 V3.2 审计全部 12 项 P0/P1 修复：
  [01/02] 严格时间上下界校验：provider_quote_utc 必须存在且满足
          provider_quote_utc <= downloaded_utc <= checked_utc < kickoff_utc 且 0 <= age <= max_t15_quote_age_min
          （彻底拒绝未来时间戳、负数年龄、缺少供应商时间戳）
  [03/04/05/06] 五大盘口独立核验标记，严禁跨市场借用权限：
          crown_init_ah_verified / crown_init_ou_verified / crown_t15_ah_verified / crown_t15_ou_verified / pin_init_ou_verified
          （M1严 强制要求平博初大小具备 >=12h 早盘证据或独立核验，绝不拿临近盘口冒充初盘）
  [07] 全球扫描与 T-15m 临盘巡检彻底分离：全球扫描默认每 60 分钟一次，每 60 秒仅对进入 T-15m 窗口的场次发起单场精准请求（平时 0 消耗）
  [08] 历史比分冲突不再静默丢弃，独立输出至「比分冲突审计」工作表
  [09] PersistentAPIQuotaGuard 采用 SQLite BEGIN IMMEDIATE + busy_timeout 并发安全事务
  [10/11] 明确区分「T-15m固定观察临盘」与「官方收盘」，旧库迁移保留原计数不虚增
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

USER_AGENT = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
BJ_TZ = timezone(timedelta(hours=8))
SCRIPT_VERSION = "V4.7"
MODEL_VERSION = "V1.0_FROZEN"
PROB_ENGINE_VERSION = "M0_V1.1"
RULE_ENGINE_VERSION = "STRICT4_G3P2_V1.5"
DB_SCHEMA_VERSION = "V4.7"

EURO_LEAGUES = [
    "E0", "E1", "E2", "E3", "EC",
    "SC0", "SC1", "SC2", "SC3",
    "D1", "D2", "I1", "I2", "SP1", "SP2", "F1", "F2",
    "N1", "B1", "P1", "T1", "G1",
]
EXTRA_LEAGUES = [
    "BRA", "JPN", "NOR", "SWE", "DNK", "AUT", "SWZ", "FIN",
    "POL", "ARG", "MEX", "USA", "CHN", "IRL", "ROU", "RUS",
]
M0_SIX_BOOKS = ("Bet365", "BetVictor", "Interwetten", "Ladbrokes", "Pinnacle", "William Hill")

LEAGUE_CN_TO_FD: Dict[str, Tuple[str, ...]] = {
    "英超": ("E0",), "英冠": ("E1",), "英甲": ("E2",), "英乙": ("E3",),
    "德甲": ("D1",), "德乙": ("D2",), "意甲": ("I1",), "意乙": ("I2",),
    "西甲": ("SP1",), "西乙": ("SP2",), "法甲": ("F1",), "法乙": ("F2",),
    "荷甲": ("N1",), "比甲": ("B1",), "葡超": ("P1",), "土超": ("T1",),
    "希腊超": ("G1",), "苏超": ("SC0",), "巴甲": ("BRA", "Serie A"),
    "日职": ("JPN", "J1 League"), "挪超": ("NOR", "Eliteserien"),
    "瑞超": ("SWE", "Allsvenskan"), "丹超": ("DNK", "Superliga"),
    "波兰超": ("POL", "Ekstraklasa"), "罗甲": ("ROU", "Superliga", "Liga 1"),
    "芬超": ("FIN", "Veikkausliiga"), "奥甲": ("AUT", "Bundesliga"),
    "阿甲": ("ARG", "Liga Profesional"),
}

SEED_CN_TO_EN: Dict[str, str] = {
    "基菲萨": "Kifisia", "OFI克里特": "OFI Crete",
    "加济安泰普": "Gaziantep", "加济安泰普大都会": "Gaziantep", "贝西克塔斯": "Besiktas",
    "亚特兰大": "Atalanta", "热那亚": "Genoa",
    "加拉茨钢铁": "Otelul", "佩特罗鲁": "Petrolul",
    "皮亚斯特": "Piast Gliwice", "卢宾扎格勒比": "Zaglebie",
    "埃登斯": "Eldense", "安道尔FC": "Andorra",
    "尤文图斯": "Juventus", "蒙扎": "Monza",
    "赫尔城": "Hull", "热刺": "Tottenham", "托特纳姆热刺": "Tottenham",
    "西班牙人": "Espanol", "塞尔塔": "Celta",
    "本菲卡": "Benfica", "布拉加": "Sp Braga",
}

APPEND_COLUMNS = [
    ("比赛状态", "match_phase"),
    ("匹配数据源(多源合并)", "source_tag"),
    ("缓存新鲜度", "cache_freshness"),
    ("英文对阵(核验)", "en_match"),
    ("API场次ID", "apifb_fixture_id"),
    ("供应商报价时间(UTC)", "provider_quote_utc"),
    ("下载时间(UTC)", "downloaded_utc"),
    ("本轮检查时间(UTC)", "checked_utc"),
    ("赔率时效与快照次数", "odds_timing_label"),
    ("T-15m观察冻结时间(BJ)", "t15_captured_bj"),
    ("T-15m固定观察状态", "t15_status"),
    ("T-15m报价年龄(分)", "t15_quote_age_min"),
    # 五大盘口独立核验列
    ("皇冠初让核验", "crown_init_ah_verified"),
    ("皇冠初大小核验", "crown_init_ou_verified"),
    ("皇冠T15让球核验", "crown_t15_ah_verified"),
    ("皇冠T15大小核验", "crown_t15_ou_verified"),
    ("平博初大小核验", "pin_init_ou_verified"),
    ("平博初让核验", "pin_init_ah_verified"),
    # 1. 皇冠 Crown
    ("Singbet初_让球H", "SINGBET_INIT_H"),
    ("Singbet初_大小T", "SINGBET_INIT_T"),
    ("皇冠初_让球H", "CROWN_INIT_H"),
    ("皇冠初_亚主水", "CROWN_INIT_AHH"),
    ("皇冠初_亚客水", "CROWN_INIT_AHA"),
    ("皇冠初_大小T", "CROWN_INIT_T"),
    ("皇冠初_大水", "CROWN_INIT_OVER"),
    ("皇冠初_小水", "CROWN_INIT_UNDER"),
    ("皇冠T15观_让球H", "CROWN_T15_H"),
    ("皇冠T15观_亚主水", "CROWN_T15_AHH"),
    ("皇冠T15观_亚客水", "CROWN_T15_AHA"),
    ("皇冠T15观_大小T", "CROWN_T15_T"),
    ("皇冠T15观_大水", "CROWN_T15_OVER"),
    ("皇冠T15观_小水", "CROWN_T15_UNDER"),
    # 2. Bet365
    ("B365初/首观_主", "B365H"),
    ("B365初/首观_平", "B365D"),
    ("B365初/首观_客", "B365A"),
    ("B365初/首观_大2.5", "B365>2.5"),
    ("B365初/首观_小2.5", "B365<2.5"),
    ("B365初/首观_亚盘", "AHh"),
    ("B365初/首观_亚主水", "B365AHH"),
    ("B365初/首观_亚客水", "B365AHA"),
    ("B365T15观_主", "B365CH"),
    ("B365T15观_平", "B365CD"),
    ("B365T15观_客", "B365CA"),
    ("B365T15观_大2.5", "B365C>2.5"),
    ("B365T15观_小2.5", "B365C<2.5"),
    ("B365T15观_亚盘", "AHCh"),
    ("B365T15观_亚主水", "B365CAHH"),
    ("B365T15观_亚客水", "B365CAHA"),
    # 3. 平博 Pinnacle
    ("PIN初/首观_主", "PIN_OPEN_H"),
    ("PIN初/首观_平", "PIN_OPEN_D"),
    ("PIN初/首观_客", "PIN_OPEN_A"),
    ("PIN初/首观_大2.5", "PIN_OPEN_O25"),
    ("PIN初/首观_小2.5", "PIN_OPEN_U25"),
    ("PIN初大小主盘T", "PIN_MAIN_OU_LINE"),
    ("PIN初大小主盘大水", "PIN_MAIN_OU_OVER"),
    ("PIN初大小主盘小水", "PIN_MAIN_OU_UNDER"),
    ("PIN初亚盘H", "PIN_OPEN_AH"),
    ("PIN初亚主水", "PIN_OPEN_AHH"),
    ("PIN初亚客水", "PIN_OPEN_AHA"),
    ("PINT15观_主", "PIN_CLOSE_H"),
    ("PINT15观_平", "PIN_CLOSE_D"),
    ("PINT15观_客", "PIN_CLOSE_A"),
    ("PINT15观_大2.5", "PIN_CLOSE_O25"),
    ("PINT15观_小2.5", "PIN_CLOSE_U25"),
    ("PINT15观_大小主盘T", "PIN_CLOSE_OU_LINE"),
    ("PINT15观_大小主盘大水", "PIN_CLOSE_OU_OVER"),
    ("PINT15观_大小主盘小水", "PIN_CLOSE_OU_UNDER"),
    ("PINT15观_亚盘H", "PIN_CLOSE_AH"),
    ("PINT15观_亚主水", "PIN_CLOSE_AHH"),
    ("PINT15观_亚客水", "PIN_CLOSE_AHA"),
    # 变化追踪 + M0 分级 + 严格/代理分流
    ("首次→最新变化(主胜)", "delta_home_str"),
    ("M0质量分级", "m0_quality_grade"),
    ("去水概率口径", "prob_basis"),
    ("去水强队胜率 P", "devig_P"),
    ("去水强队方向", "devig_fav"),
    ("去水大2.5球率 O", "devig_O25"),
    ("严格四规则结果", "strict_rule_verdict"),
    ("规则条件命中观察", "rule_condition_note"),
    ("可结算正式样本", "settleable_sample"),
    ("独立研究组(G3/P2)", "research_group_verdict"),
    ("代理观察参考", "proxy_rule_note"),
    ("证据等级(PIN_OU|皇冠AH|皇冠OU)", "evidence_grades"),
    ("Track2首次可见盘四规则", "track2_first_seen_verdict"),
    ("初盘封存P_INIT", "P_INIT"),
    ("初盘封存O_INIT", "O_INIT"),
    ("初盘主胜概率", "HOME_PROB_INIT"),
    ("初盘平局概率", "DRAW_PROB_INIT"),
    ("初盘客胜概率", "AWAY_PROB_INIT"),
    ("最新P_LATEST", "P_LATEST"),
    ("最新O_LATEST", "O_LATEST"),
    ("M0初盘公司", "M0_BOOKMAKERS"),
    ("初盘来源SHA256", "SOURCE_SHA256"),
    ("初盘封存UTC", "CAPTURED_UTC"),
    ("预测生命周期状态", "lifecycle_state"),
    ("模型版本", "MODEL_VERSION"),
]

_OU_RE = re.compile(r"^(over|under)\s+([0-9]+(?:\.[0-9]+)?)$", re.IGNORECASE)
_AH_RE = re.compile(r"^(home|away)\s*([+-]?[0-9]+(?:\.[0-9]+)?)$", re.IGNORECASE)


def _to_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _is_valid_odd(val: Any) -> bool:
    x = _to_float(val)
    return x is not None and x > 1.0


def _is_valid_price(val: Any) -> bool:
    """双边水位校验：接受香港盘/马来盘水位(>0)与欧洲小数赔率(>1.0)，拒绝缺失、0或负数。"""
    x = _to_float(val)
    return x is not None and x > 0.0


def _is_quarter_step(line: float) -> bool:
    return abs(line * 4.0 - round(line * 4.0)) < 1e-6


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _parse_iso_utc(s: str) -> Optional[datetime]:
    txt = (s or "").strip()
    if not txt:
        return None
    try:
        if txt.endswith("Z"):
            txt = txt[:-1] + "+00:00"
        dt = datetime.fromisoformat(txt)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def validate_t15_temporal_integrity(
    provider_quote_utc: str,
    downloaded_utc: str,
    checked_utc: datetime,
    kickoff_bj: Optional[datetime],
    max_age_min: float = 30.0,
    provider_quote_max_utc: str = "",
) -> Tuple[bool, Optional[float], str]:
    """
    [V4.6 P0-1] 严格时间上下界校验（UTC datetime 对象比较）：
      1. 必须具备有效最早/最晚 provider_quote_utc（缺失直接拒绝）；
      2. 最晚报价时间必须满足 pq_max_dt <= downloaded_utc <= checked_utc < kickoff_utc（拦截双边中任一腿为未来时间）；
      3. 最早报价时间必须满足 0 <= quote_age_min <= max_age_min（拦截双边中任一腿过期）。
    """
    pq_dt = _parse_iso_utc(provider_quote_utc)
    if pq_dt is None:
        return False, None, "拒绝T15(缺少供应商报价时间戳)"
    pq_max_dt = _parse_iso_utc(provider_quote_max_utc) if provider_quote_max_utc else pq_dt
    if pq_max_dt is None:
        return False, None, "拒绝T15(最晚腿报价时间戳无效)"

    dl_dt = _parse_iso_utc(downloaded_utc)
    if dl_dt is None:
        return False, None, "拒绝T15(缺少实际下载时间戳)"
    if pq_max_dt > checked_utc:
        return False, round((checked_utc - pq_max_dt).total_seconds() / 60.0, 1), "拒绝T15(存在未来时间戳腿)"
    if pq_max_dt > dl_dt + timedelta(seconds=5):
        return False, round((checked_utc - pq_max_dt).total_seconds() / 60.0, 1), "拒绝T15(供应商时间晚于下载时间)"
    if dl_dt > checked_utc + timedelta(seconds=5):
        return False, round((checked_utc - pq_dt).total_seconds() / 60.0, 1), "拒绝T15(下载时间晚于检查时间)"

    if kickoff_bj is not None:
        ko_utc = kickoff_bj.replace(tzinfo=BJ_TZ).astimezone(timezone.utc)
        if checked_utc >= ko_utc or pq_max_dt >= ko_utc:
            return False, round((checked_utc - pq_max_dt).total_seconds() / 60.0, 1), "拒绝T15(已开赛或赛后时间戳)"

    age_min = round((checked_utc - pq_dt).total_seconds() / 60.0, 1)
    if age_min < 0:
        return False, age_min, f"拒绝T15(负数报价年龄 {age_min}m)"
    if age_min > max_age_min:
        return False, age_min, f"拒绝T15(报价超龄 {age_min}m > {max_age_min:g}m)"

    return True, age_min, "T15固定观察已锁(时间已核验)"


def _quote_fingerprint(payload: Dict[str, Any]) -> str:
    skip_keys = {
        "match_phase", "source_tag", "cache_freshness", "en_match", "odds_timing_label",
        "t15_captured_bj", "t15_status", "t15_quote_age_min", "delta_home_str", "prob_basis",
        "m0_quality_grade", "strict_rule_verdict", "proxy_rule_note", "apifb_fixture_id",
        "provider_quote_utc", "downloaded_utc", "checked_utc",
        "crown_init_ah_verified", "crown_init_ou_verified", "crown_t15_ah_verified",
        "crown_t15_ou_verified", "pin_init_ou_verified",
        "rule_condition_note", "settleable_sample", "research_group_verdict",
    }
    canon = {}
    for k, v in payload.items():
        if k in skip_keys:
            continue
        fv = _to_float(v)
        if fv is not None:
            canon[k] = round(fv, 4)
    return hashlib.sha256(json.dumps(canon, sort_keys=True).encode("utf-8")).hexdigest()


def clean_cn_team(name: str) -> str:
    return re.sub(r"[\(（](?:中|主|客|N|中立)[\)）]", "", (name or "").strip()).strip()


def _is_cache_fresh(path: Path, ttl_hours: float, force: bool) -> bool:
    if force or not path.exists() or path.stat().st_size < 50:
        return False
    return ((time.time() - path.stat().st_mtime) / 3600.0) <= ttl_hours


def _download_file(url: str, dest: Path, ttl_hours: float, force: bool) -> Tuple[Optional[Path], str, str, str]:
    if _is_cache_fresh(dest, ttl_hours=ttl_hours, force=force):
        mtime_iso = datetime.fromtimestamp(dest.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return dest, "VALID_CACHE", _sha256_bytes(dest.read_bytes()), mtime_iso
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = resp.read()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        dl_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return dest, "FRESH_DOWNLOAD", _sha256_bytes(data), dl_iso
    except Exception as exc:
        if dest.exists() and dest.stat().st_size > 50:
            mtime_iso = datetime.fromtimestamp(dest.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            print(f"  [WARN] 下载失败 {url} ({exc})，回退过期缓存 [STALE_CACHE]: {dest.name}", file=sys.stderr)
            return dest, "STALE_FALLBACK", _sha256_bytes(dest.read_bytes()), mtime_iso
        print(f"  [WARN] 下载失败 {url}: {exc}", file=sys.stderr)
        return None, "MISSING", "", ""


def download_prematch_files(cache_dir: Path, ttl_hours: float = 2.0, force: bool = False) -> Tuple[List[Dict[str, Any]], int]:
    specs = [
        ("prematch_euro", "FIXTURES", "https://www.football-data.co.uk/fixtures.csv", cache_dir / "prematch_fixtures.csv"),
        ("prematch_extra", "NEW_FIXTURES", "https://www.football-data.co.uk/new_league_fixtures.csv", cache_dir / "prematch_new_league_fixtures.csv"),
    ]
    out, fresh_dl = [], 0
    for kind, code, url, dest in specs:
        p, st, sha, dl_iso = _download_file(url, dest, ttl_hours=ttl_hours, force=force)
        if st == "FRESH_DOWNLOAD":
            fresh_dl += 1
        if p:
            out.append({"kind": kind, "code": code, "path": p, "status": st, "sha256": sha, "downloaded_utc": dl_iso})
    return out, fresh_dl


def download_history_files(cache_dir: Path, season_code: str = "2627", ttl_hours: float = 24.0, force: bool = False) -> Tuple[List[Dict[str, Any]], int]:
    tasks = [("euro", c) for c in EURO_LEAGUES] + [("extra", c) for c in EXTRA_LEAGUES]

    def _job(item: Tuple[str, str]) -> Optional[Dict[str, Any]]:
        kind, code = item
        url = f"https://www.football-data.co.uk/mmz4281/{season_code}/{code}.csv" if kind == "euro" else f"https://www.football-data.co.uk/new/{code}.csv"
        p, st, sha, dl_iso = _download_file(url, cache_dir / f"{kind}_{code}.csv", ttl_hours=ttl_hours, force=force)
        return {"kind": kind, "code": code, "path": p, "status": st, "sha256": sha, "downloaded_utc": dl_iso} if p else None

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = [r for r in pool.map(_job, tasks) if r is not None]
    return results, sum(1 for r in results if r["status"] == "FRESH_DOWNLOAD")


def _parse_uk_to_bj(dstr: str, tstr: str) -> Tuple[Optional[datetime], Optional[datetime]]:
    dt = None
    for fmt in ("%d/%m/%Y", "%d/%m/%y", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(dstr, fmt)
            break
        except ValueError:
            continue
    if not dt:
        return None, None
    dst_switch = datetime(2026, 10, 25, 2, 0)
    bj_dt = None
    if tstr and ":" in tstr:
        try:
            hh, mm = map(int, tstr.split(":")[:2])
            uk_dt = dt.replace(hour=hh, minute=mm)
            bj_dt = uk_dt + timedelta(hours=(7 if uk_dt < dst_switch else 8))
        except ValueError:
            pass
    return dt, bj_dt


def parse_fd_csv_files(file_metas: List[Dict[str, Any]], min_date: datetime, max_date: datetime) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    for fm in file_metas:
        kind, code, path, cache_st, sha, dl_iso = fm["kind"], fm["code"], fm["path"], fm["status"], fm["sha256"], fm["downloaded_utc"]
        with open(path, "r", encoding="utf-8-sig", errors="replace") as fp:
            for row in csv.DictReader(fp):
                dstr, tstr = (row.get("Date") or "").strip(), (row.get("Time") or "").strip()
                dt, bj_dt = _parse_uk_to_bj(dstr, tstr)
                if not dt or not (min_date <= dt <= max_date):
                    continue
                is_euro = kind in ("euro", "prematch_euro")
                if is_euro:
                    home, away = (row.get("HomeTeam") or "").strip(), (row.get("AwayTeam") or "").strip()
                    hg, ag = (row.get("FTHG") or "").strip(), (row.get("FTAG") or "").strip()
                    lg_code = (row.get("Div") or code).strip()
                else:
                    home, away = (row.get("Home") or "").strip(), (row.get("Away") or "").strip()
                    hg, ag = (row.get("HG") or "").strip(), (row.get("AG") or "").strip()
                    lg_code = (row.get("League") or row.get("Country") or code).strip()
                if not home or not away:
                    continue
                score = f"{hg}-{ag}" if hg.isdigit() and ag.isdigit() else None
                is_prematch = kind.startswith("prematch_")

                groups: Dict[str, Dict[str, Any]] = {}
                m0_1x2, m0_ou25 = {}, {}

                b_h, b_d, b_a = _to_float(row.get("B365H")), _to_float(row.get("B365D")), _to_float(row.get("B365A"))
                if _is_valid_odd(b_h) and _is_valid_odd(b_d) and _is_valid_odd(b_a):
                    groups["B365_OPEN_1X2"] = {"B365H": b_h, "B365D": b_d, "B365A": b_a}
                    m0_1x2["Bet365"] = (b_h, b_d, b_a)
                bc_h, bc_d, bc_a = _to_float(row.get("B365CH")), _to_float(row.get("B365CD")), _to_float(row.get("B365CA"))
                if _is_valid_odd(bc_h) and _is_valid_odd(bc_d) and _is_valid_odd(bc_a):
                    groups["B365_CLOSE_1X2"] = {"B365CH": bc_h, "B365CD": bc_d, "B365CA": bc_a}
                    if "Bet365" not in m0_1x2:
                        m0_1x2["Bet365"] = (bc_h, bc_d, bc_a)
                bo, bu = _to_float(row.get("B365>2.5")), _to_float(row.get("B365<2.5"))
                if _is_valid_odd(bo) and _is_valid_odd(bu):
                    groups["B365_OPEN_OU25"] = {"B365>2.5": bo, "B365<2.5": bu}
                    m0_ou25["Bet365"] = (bo, bu)
                bco, bcu = _to_float(row.get("B365C>2.5")), _to_float(row.get("B365C<2.5"))
                if _is_valid_odd(bco) and _is_valid_odd(bcu):
                    groups["B365_CLOSE_OU25"] = {"B365C>2.5": bco, "B365C<2.5": bcu}
                ah_l, ah_h, ah_a = _to_float(row.get("AHh")), _to_float(row.get("B365AHH")), _to_float(row.get("B365AHA"))
                if ah_l is not None and _is_valid_odd(ah_h) and _is_valid_odd(ah_a):
                    groups["B365_OPEN_AH"] = {"AHh": ah_l, "B365AHH": ah_h, "B365AHA": ah_a}
                ahc_l, ahc_h, ahc_a = _to_float(row.get("AHCh")), _to_float(row.get("B365CAHH")), _to_float(row.get("B365CAHA"))
                if ahc_l is not None and _is_valid_odd(ahc_h) and _is_valid_odd(ahc_a):
                    groups["B365_CLOSE_AH"] = {"AHCh": ahc_l, "B365CAHH": ahc_h, "B365CAHA": ahc_a}

                ph, pd, pa = _to_float(row.get("PSH")), _to_float(row.get("PSD")), _to_float(row.get("PSA"))
                if _is_valid_odd(ph) and _is_valid_odd(pd) and _is_valid_odd(pa):
                    groups["PIN_OPEN_1X2"] = {"PIN_OPEN_H": ph, "PIN_OPEN_D": pd, "PIN_OPEN_A": pa}
                    m0_1x2["Pinnacle"] = (ph, pd, pa)
                pch, pcd, pca = _to_float(row.get("PSCH")), _to_float(row.get("PSCD")), _to_float(row.get("PSCA"))
                if _is_valid_odd(pch) and _is_valid_odd(pcd) and _is_valid_odd(pca):
                    groups["PIN_CLOSE_1X2"] = {"PIN_CLOSE_H": pch, "PIN_CLOSE_D": pcd, "PIN_CLOSE_A": pca}

                for bm_name, cols in [
                    ("BetVictor", ("BVH", "BVD", "BVA")), ("William Hill", ("WHH", "WHD", "WHA")),
                    ("Interwetten", ("IWH", "IWD", "IWA")), ("Ladbrokes", ("LBH", "LBD", "LBA")),
                ]:
                    hv, dv, av = _to_float(row.get(cols[0])), _to_float(row.get(cols[1])), _to_float(row.get(cols[2]))
                    if _is_valid_odd(hv) and _is_valid_odd(dv) and _is_valid_odd(av):
                        m0_1x2[bm_name] = (hv, dv, av)

                records.append({
                    "kind": kind, "is_prematch": is_prematch, "is_euro": is_euro,
                    "code": lg_code, "date": dt.strftime("%Y-%m-%d"),
                    "bj_dt": bj_dt, "bj_key": bj_dt.strftime("%Y-%m-%d %H:%M") if bj_dt else None,
                    "home": home, "away": away, "score": score, "source_sha256": sha,
                    "provider_quote_utc": "", "downloaded_utc": dl_iso, "cache_status": cache_st,
                    "group_verifications": {},
                    "meta": {
                        "source_tag": f"FD-{'赛前' if is_prematch else '历史'}:{lg_code}",
                        "cache_freshness": "过期缓存(STALE)" if cache_st == "STALE_FALLBACK" else ("新下载" if cache_st == "FRESH_DOWNLOAD" else "有效缓存"),
                        "en_match": f"{home} vs {away}", "provider_quote_utc": "", "downloaded_utc": dl_iso,
                        "odds_timing_label": "赛前首次观察(非真实初赔)" if is_prematch else ("历史初盘+临盘" if is_euro else "历史临盘欧赔"),
                    },
                    "groups": groups, "m0_1x2": m0_1x2, "m0_ou25": m0_ou25,
                })
    return records


def _verify_timestamp_evidence(src_ev: str, cap_s: str, bj_dt: Optional[datetime], now_u: datetime, min_lead_hours: float = 0.0) -> Tuple[bool, str]:
    if not src_ev:
        return False, "未核验(缺source)"
    cap_dt = _parse_iso_utc(cap_s)
    if not cap_dt:
        return False, "未核验(缺captured_utc)"
    if cap_dt > now_u + timedelta(minutes=2):
        return False, "未核验(未来时间)"
    if bj_dt is not None:
        ko_utc = bj_dt.replace(tzinfo=BJ_TZ).astimezone(timezone.utc)
        if cap_dt > ko_utc:
            return False, "未核验(晚于开球)"
        if min_lead_hours > 0 and (ko_utc - cap_dt).total_seconds() < min_lead_hours * 3600.0:
            return False, f"未核验(距开球<{min_lead_hours:g}h)"
    return True, "已核验"



ODDSPORTAL_M0_ALIASES = {
    "bet365": "Bet365",
    "betvictor": "BetVictor",
    "interwetten": "Interwetten",
    "ladbrokes": "Ladbrokes",
    "pinnacle": "Pinnacle",
    "pinnacle sports": "Pinnacle",
    "william hill": "William Hill",
    "williamhill": "William Hill",
}


def load_oddsportal_json(
    json_path: Optional[Path],
    now_utc: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """[V3.6] 解析 OddsHarvester (OddsPortal.com 开源 Playwright 爬虫) 导出的免费 JSON 赔率文件。"""
    if not json_path or not json_path.exists():
        return []
    now_u = now_utc or datetime.now(timezone.utc)
    raw_bytes = json_path.read_bytes()
    sha = _sha256_bytes(raw_bytes)
    try:
        items = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        print(f"  [WARN] 读取 OddsPortal JSON 失败: {exc}", file=sys.stderr)
        return []
    if not isinstance(items, list):
        return []

    out: List[Dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        home = str(item.get("home_team") or "").strip()
        away = str(item.get("away_team") or "").strip()
        if not home or not away:
            continue
        md_s = str(item.get("match_date") or item.get("kickoff_utc") or "").strip()
        ko_utc = _parse_iso_utc(md_s)
        if not ko_utc:
            for fmt in ("%Y-%m-%d %H:%M:%S UTC", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                try:
                    ko_utc = datetime.strptime(md_s, fmt).replace(tzinfo=timezone.utc)
                    break
                except ValueError:
                    continue
        if not ko_utc:
            continue
        bj_dt = ko_utc.astimezone(BJ_TZ).replace(tzinfo=None)
        lg = str(item.get("league_name") or item.get("league") or "OddsPortal").strip()
        scraped_iso = str(item.get("scraped_at_utc") or item.get("scraped_at") or now_u.strftime("%Y-%m-%dT%H:%M:%SZ"))

        groups: Dict[str, Dict[str, Any]] = {}
        m0_1x2: Dict[str, Tuple[float, float, float]] = {}
        m0_ou25: Dict[str, Tuple[float, float]] = {}
        gver: Dict[str, Tuple[bool, str]] = {}
        group_quote_utc: Dict[str, str] = {}

        # 1. 1X2 market
        for row in (item.get("1x2_market") or []):
            bm_raw = str(row.get("bookmaker_name") or "").strip().lower()
            bm = ODDSPORTAL_M0_ALIASES.get(bm_raw)
            o1, ox, o2 = _to_float(row.get("1")), _to_float(row.get("X")), _to_float(row.get("2"))
            if bm and _is_valid_odd(o1) and _is_valid_odd(ox) and _is_valid_odd(o2):
                m0_1x2[bm] = (o1, ox, o2)
                if bm == "Bet365":
                    groups["B365_1X2"] = {"B365H": o1, "B365D": ox, "B365A": o2}

        # 2. Over/Under 2.5 & Pinnacle / Crown Main O/U
        pin_ou_cands: Dict[float, Dict[str, float]] = {}
        crown_ou_cands: Dict[float, Dict[str, float]] = {}
        pin_ou_has_open = False
        crown_ou_has_open = False
        for key, rows in item.items():
            if not key.startswith("over_under_") or not isinstance(rows, list):
                continue
            m_line = re.match(r"over_under_(\d+(?:_\d+)?)_market", key)
            if not m_line:
                continue
            t_val = _to_float(m_line.group(1).replace("_", "."))
            if t_val is None:
                continue
            for row in rows:
                bm_raw = str(row.get("bookmaker_name") or "").strip().lower()
                bm = ODDSPORTAL_M0_ALIASES.get(bm_raw)
                ov, un = _to_float(row.get("odds_over")), _to_float(row.get("odds_under"))
                if not (_is_valid_odd(ov) and _is_valid_odd(un)):
                    continue
                if abs(t_val - 2.5) < 1e-6 and bm:
                    m0_ou25[bm] = (ov, un)
                    if bm == "Bet365":
                        groups["B365_OU25"] = {"B365>2.5": ov, "B365<2.5": un}
                if bm == "Pinnacle" or bm_raw in ("crown",):
                    is_crown_bm = bm_raw in ("crown",)
                    # 若包含 --odds-history 且存在 opening_odds，优先取真实初盘
                    oh = row.get("odds_history_data")
                    got_open = False
                    if isinstance(oh, list) and len(oh) >= 2:
                        op0 = oh[0].get("opening_odds") if isinstance(oh[0], dict) else None
                        op1 = oh[1].get("opening_odds") if isinstance(oh[1], dict) else None
                        if isinstance(op0,dict): op0=op0.get("odds")
                        if isinstance(op1,dict): op1=op1.get("odds")
                        if _is_valid_odd(op0) and _is_valid_odd(op1):
                            if is_crown_bm:
                                crown_ou_cands[t_val] = {"Over": float(op0), "Under": float(op1)}
                                crown_ou_has_open = True
                            else:
                                pin_ou_cands[t_val] = {"Over": float(op0), "Under": float(op1)}
                                pin_ou_has_open = True
                            got_open = True
                    if not got_open:
                        if is_crown_bm:
                            crown_ou_cands[t_val] = {"Over": ov, "Under": un}
                        else:
                            pin_ou_cands[t_val] = {"Over": ov, "Under": un}

        pin_main_ou = _select_main_line(pin_ou_cands, "Over", "Under")
        if pin_main_ou:
            groups["PIN_OPEN_MAIN_OU"] = {
                "PIN_MAIN_OU_LINE": pin_main_ou[0],
                "PIN_MAIN_OU_OVER": pin_main_ou[1],
                "PIN_MAIN_OU_UNDER": pin_main_ou[2],
            }
            gver["pin_init_ou_verified"] = (pin_ou_has_open, "OddsPortal(--odds-history初盘)" if pin_ou_has_open else "OddsPortal实时盘(待连续监控)")

        crown_main_ou = _select_main_line(crown_ou_cands, "Over", "Under")
        if crown_main_ou:
            groups["CROWN_INIT_OU"] = {
                "CROWN_INIT_T": crown_main_ou[0],
                "CROWN_INIT_OVER": crown_main_ou[1],
                "CROWN_INIT_UNDER": crown_main_ou[2],
            }
            gver["crown_init_ou_verified"] = (crown_ou_has_open, "OddsPortal(--odds-history初盘)" if crown_ou_has_open else "OddsPortal实时盘(待连续监控)")

        # 3. Asian Handicap (Bet365 + Pinnacle + Crown)
        b365_ah_cands: Dict[float, Dict[str, float]] = {}
        pin_ah_cands: Dict[float, Dict[str, float]] = {}
        crown_ah_cands: Dict[float, Dict[str, float]] = {}
        pin_ah_has_open = False
        crown_ah_has_open = False
        for key, rows in item.items():
            if not key.startswith("asian_handicap_") or not isinstance(rows, list):
                continue
            m_line = re.match(r"asian_handicap_([+-]?\d+(?:_\d+)?)_market", key)
            if not m_line:
                continue
            h_val = _to_float(m_line.group(1).replace("_", "."))
            if h_val is None:
                continue
            for row in rows:
                bm_raw = str(row.get("bookmaker_name") or "").strip().lower()
                bm = ODDSPORTAL_M0_ALIASES.get(bm_raw)
                oh, oa = _to_float(row.get("team1_handicap") or row.get("1") or row.get("home")), _to_float(row.get("team2_handicap") or row.get("2") or row.get("away"))
                if not (_is_valid_odd(oh) and _is_valid_odd(oa)):
                    continue
                oh_hist = row.get("odds_history_data")
                op_h = op_a = None
                if isinstance(oh_hist, list) and len(oh_hist) >= 2:
                    t0 = oh_hist[0].get("opening_odds") if isinstance(oh_hist[0], dict) else None
                    t1 = oh_hist[1].get("opening_odds") if isinstance(oh_hist[1], dict) else None
                    if isinstance(t0,dict): t0=t0.get("odds")
                    if isinstance(t1,dict): t1=t1.get("odds")
                    if _is_valid_odd(t0) and _is_valid_odd(t1):
                        op_h, op_a = float(t0), float(t1)
                if bm == "Bet365":
                    b365_ah_cands[h_val] = {"Home": oh, "Away": oa}
                elif bm == "Pinnacle":
                    if op_h and op_a:
                        pin_ah_cands[h_val] = {"Home": op_h, "Away": op_a}
                        pin_ah_has_open = True
                    else:
                        pin_ah_cands[h_val] = {"Home": oh, "Away": oa}
                elif bm_raw in ("crown",):
                    if op_h and op_a:
                        crown_ah_cands[h_val] = {"Home": op_h, "Away": op_a}
                        crown_ah_has_open = True
                    else:
                        crown_ah_cands[h_val] = {"Home": oh, "Away": oa}

        b365_main_ah = _select_main_line(b365_ah_cands, "Home", "Away")
        if b365_main_ah:
            groups["B365_AH"] = {"AHh": b365_main_ah[0], "B365AHH": b365_main_ah[1], "B365AHA": b365_main_ah[2]}
        pin_main_ah = _select_main_line(pin_ah_cands, "Home", "Away")
        if pin_main_ah:
            groups["PIN_OPEN_AH"] = {"PIN_OPEN_AH": pin_main_ah[0], "PIN_OPEN_AHH": pin_main_ah[1], "PIN_OPEN_AHA": pin_main_ah[2]}
            if pin_ah_has_open:
                gver["pin_init_ah_verified"] = (True, "OddsPortal(--odds-history初盘)")
        crown_main_ah = _select_main_line(crown_ah_cands, "Home", "Away")
        if crown_main_ah:
            groups["CROWN_INIT_AH"] = {"CROWN_INIT_H": crown_main_ah[0], "CROWN_INIT_AHH": crown_main_ah[1], "CROWN_INIT_AHA": crown_main_ah[2]}
            gver["crown_init_ah_verified"] = (crown_ah_has_open, "OddsPortal(--odds-history初盘)" if crown_ah_has_open else "OddsPortal实时盘(待连续监控)")

        if not groups and not m0_1x2 and not m0_ou25:
            continue

        out.append({
            "kind": "oddsportal_json", "is_prematch": True, "is_euro": True, "code": lg,
            "date": bj_dt.strftime("%Y-%m-%d"), "bj_dt": bj_dt, "bj_key": bj_dt.strftime("%Y-%m-%d %H:%M"),
            "home": home, "away": away, "score": None,
            "groups": groups, "group_quote_utc": group_quote_utc, "group_verifications": gver, "m0_1x2": m0_1x2, "m0_ou25": m0_ou25,
            "source_file": str(json_path.name), "file_sha256": sha, "cache_status": "FRESH_DOWNLOAD",
            "downloaded_utc": scraped_iso, "provider_quote_utc": scraped_iso,
            "apifb_fixture_id": "", "oddspapi_fixture_id": "",
        })
    return out

def load_manual_crown_csv(
    crown_csv_path: Optional[Path],
    now_utc: Optional[datetime] = None,
    min_opening_lead_hours: float = 12.0,
) -> List[Dict[str, Any]]:
    """[P0-3/4/5/6] 独立核验皇冠初让、皇冠初大小、皇冠T15让球、皇冠T15大小、平博初大小五大市场证据。"""
    if not crown_csv_path or not crown_csv_path.exists():
        return []
    now_u = now_utc or datetime.now(timezone.utc)
    out: List[Dict[str, Any]] = []
    sha = _sha256_bytes(crown_csv_path.read_bytes())
    with open(crown_csv_path, "r", encoding="utf-8-sig", errors="replace") as fp:
        for row in csv.DictReader(fp):
            home, away = (row.get("home") or row.get("HomeTeam") or "").strip(), (row.get("away") or row.get("AwayTeam") or "").strip()
            match_s = (row.get("match") or "").strip()
            if (not home or not away) and " VS " in match_s.upper():
                home, away = [x.strip() for x in re.split(r"\s+VS\s+", match_s, maxsplit=1, flags=re.IGNORECASE)]
            if not home or not away:
                continue

            ko_s = (row.get("kickoff") or row.get("date") or "").strip()
            bj_dt = None
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
                try:
                    bj_dt = datetime.strptime(ko_s[:19], fmt)
                    break
                except ValueError:
                    continue

            src_ev = (row.get("source") or row.get("provenance") or "").strip()
            cap_s = (row.get("captured_utc") or "").strip()
            init_ok, init_msg = _verify_timestamp_evidence(src_ev, cap_s, bj_dt, now_u, min_lead_hours=0.0)
            # 初盘级严格核验（若列中明确标记 verified=0 或未达开赛前证据要求，可细分）
            t15_cap_s = (row.get("t15_captured_utc") or cap_s).strip()
            t15_src = (row.get("t15_source") or src_ev).strip()
            t15_ok, t15_msg = _verify_timestamp_evidence(t15_src, t15_cap_s, bj_dt, now_u, min_lead_hours=0.0)

            groups: Dict[str, Dict[str, Any]] = {}
            group_verifs: Dict[str, Tuple[bool, str]] = {}

            ch, ch_o, ch_a = _to_float(row.get("crown_init_h")), _to_float(row.get("crown_init_ahh")), _to_float(row.get("crown_init_aha"))
            if ch is not None:
                grp = {"CROWN_INIT_H": ch}
                if ch_o is not None: grp["CROWN_INIT_AHH"] = ch_o
                if ch_a is not None: grp["CROWN_INIT_AHA"] = ch_a
                groups["CROWN_INIT_AH"] = grp
                group_verifs["crown_init_ah_verified"] = (init_ok, init_msg)

            ct, ct_o, ct_u = _to_float(row.get("crown_init_t")), _to_float(row.get("crown_init_over")), _to_float(row.get("crown_init_under"))
            if ct is not None:
                grp = {"CROWN_INIT_T": ct}
                if ct_o is not None: grp["CROWN_INIT_OVER"] = ct_o
                if ct_u is not None: grp["CROWN_INIT_UNDER"] = ct_u
                groups["CROWN_INIT_OU"] = grp
                group_verifs["crown_init_ou_verified"] = (init_ok, init_msg)

            t15_h, t15_ho, t15_ha = _to_float(row.get("crown_t15_h")), _to_float(row.get("crown_t15_ahh")), _to_float(row.get("crown_t15_aha"))
            if t15_h is not None:
                grp = {"CROWN_T15_H": t15_h}
                if t15_ho is not None: grp["CROWN_T15_AHH"] = t15_ho
                if t15_ha is not None: grp["CROWN_T15_AHA"] = t15_ha
                groups["CROWN_T15_AH"] = grp
                group_verifs["crown_t15_ah_verified"] = (t15_ok, t15_msg)

            t15_t, t15_to, t15_tu = _to_float(row.get("crown_t15_t")), _to_float(row.get("crown_t15_over")), _to_float(row.get("crown_t15_under"))
            if t15_t is not None:
                grp = {"CROWN_T15_T": t15_t}
                if t15_to is not None: grp["CROWN_T15_OVER"] = t15_to
                if t15_tu is not None: grp["CROWN_T15_UNDER"] = t15_tu
                groups["CROWN_T15_OU"] = grp
                group_verifs["crown_t15_ou_verified"] = (t15_ok, t15_msg)

            pt = _to_float(row.get("pin_init_t"))
            if pt is not None:
                pin_ok, pin_msg = _verify_timestamp_evidence(src_ev, cap_s, bj_dt, now_u, min_lead_hours=min_opening_lead_hours)
                groups["PIN_INIT_MAIN_OU"] = {"PIN_MAIN_OU_LINE": pt}
                group_verifs["pin_init_ou_verified"] = (pin_ok, pin_msg)

            if not groups:
                continue

            out.append({
                "kind": "manual_crown", "is_prematch": True, "is_euro": True, "code": "CROWN",
                "date": bj_dt.strftime("%Y-%m-%d") if bj_dt else "", "bj_dt": bj_dt,
                "bj_key": bj_dt.strftime("%Y-%m-%d %H:%M") if bj_dt else None,
                "home": home, "away": away, "score": None, "source_sha256": sha,
                "provider_quote_utc": cap_s, "downloaded_utc": now_u.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "cache_status": "FRESH_DOWNLOAD" if (init_ok or t15_ok) else "UNVERIFIED",
                "group_verifications": group_verifs,
                "meta": {
                    "source_tag": f"独立CSV({src_ev or '无来源'})",
                    "cache_freshness": "本地独立文件",
                    "en_match": f"{home} vs {away}",
                    "provider_quote_utc": cap_s,
                    "downloaded_utc": now_u.strftime("%Y-%m-%dT%H:%M:%SZ"),
                },
                "groups": groups, "m0_1x2": {}, "m0_ou25": {},
            })
    return out


class PersistentAPIQuotaGuard:
    """[P1-9] SQLite BEGIN IMMEDIATE + busy_timeout 并发安全配额守护器。"""

    def __init__(self, conn: sqlite3.Connection, max_daily_requests: int = 7000, closing_reserve: int = 500):
        self.conn = conn
        self.conn.execute("PRAGMA busy_timeout = 5000")
        self.max_daily_requests = max_daily_requests
        self.closing_reserve = closing_reserve
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS api_quota_daily (
                utc_date TEXT PRIMARY KEY,
                calls_made INTEGER NOT NULL DEFAULT 0,
                failed_calls INTEGER NOT NULL DEFAULT 0,
                last_remaining INTEGER,
                updated_utc TEXT NOT NULL
            )
        """)
        self.conn.commit()

    def _today(self) -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def get_today_stats(self) -> Tuple[int, int, Optional[int]]:
        row = self.conn.execute(
            "SELECT calls_made, failed_calls, last_remaining FROM api_quota_daily WHERE utc_date = ?",
            (self._today(),),
        ).fetchone()
        return (row[0], row[1], row[2]) if row else (0, 0, None)

    def can_call(self, is_closing_task: bool = False) -> bool:
        calls, _, rem = self.get_today_stats()
        soft_cap = self.max_daily_requests if is_closing_task else max(1, self.max_daily_requests - self.closing_reserve)
        if calls >= soft_cap:
            return False
        min_rem = 100 if is_closing_task else self.closing_reserve
        if rem is not None and rem <= min_rem:
            return False
        return True

    def record(self, headers: Dict[str, str], failed: bool = False) -> None:
        today = self._today()
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        rem_s = headers.get("x-ratelimit-requests-remaining") or headers.get("X-RateLimit-Requests-Remaining")
        rem_val = int(rem_s) if (rem_s is not None and str(rem_s).isdigit()) else None

        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT calls_made, failed_calls, last_remaining FROM api_quota_daily WHERE utc_date = ?",
                (today,),
            ).fetchone()
            calls, fails, prev_rem = row if row else (0, 0, None)
            new_rem = rem_val if rem_val is not None else prev_rem
            self.conn.execute(
                """INSERT INTO api_quota_daily (utc_date, calls_made, failed_calls, last_remaining, updated_utc)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(utc_date) DO UPDATE SET
                     calls_made = excluded.calls_made,
                     failed_calls = excluded.failed_calls,
                     last_remaining = excluded.last_remaining,
                     updated_utc = excluded.updated_utc""",
                (today, calls + 1, fails + (1 if failed else 0), new_rem, now_iso),
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise


def _select_main_line(pairs: Dict[float, Dict[str, float]], side_a: str, side_b: str) -> Optional[Tuple[float, float, float]]:
    best = None
    for line, sides in pairs.items():
        if not _is_quarter_step(line):
            continue
        oa, ob = sides.get(side_a), sides.get(side_b)
        if oa and ob and oa > 1.0 and ob > 1.0:
            diff = abs(oa - ob)
            if best is None or diff < best[0]:
                best = (diff, line, oa, ob)
    return (best[1], best[2], best[3]) if best else None


def _parse_apifb_bookmakers_atomic(item: Dict[str, Any], phase: str = "OPEN") -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Tuple[float, float, float]], Dict[str, Tuple[float, float]]]:
    bm_aliases = {
        "bet365": "Bet365", "betvictor": "BetVictor", "interwetten": "Interwetten",
        "ladbrokes": "Ladbrokes", "pinnacle": "Pinnacle", "william hill": "William Hill",
        "crown": "Crown",
    }
    groups: Dict[str, Dict[str, Any]] = {}
    m0_1x2: Dict[str, Tuple[float, float, float]] = {}
    m0_ou25: Dict[str, Tuple[float, float]] = {}

    for bm in item.get("bookmakers", []):
        canon_bm = bm_aliases.get((bm.get("name") or "").strip().lower())
        if not canon_bm:
            continue
        ou_lines: Dict[float, Dict[str, float]] = defaultdict(dict)
        ah_lines: Dict[float, Dict[str, float]] = defaultdict(dict)
        x12: Dict[str, float] = {}

        for bet in bm.get("bets", []):
            bt = (bet.get("name") or "").strip().lower()
            raw_bid = bet.get("id")
            try:
                bid = int(raw_bid) if raw_bid is not None and str(raw_bid).strip() != "" else None
            except Exception:
                bid = None
            is_ft_1x2 = (bid == 1 and (not bt or bt in ("match winner", "1x2"))) or (bid is None and bt in ("match winner", "1x2"))
            is_ft_ou = (bid == 5 and (not bt or bt == "goals over/under")) or (bid is None and bt == "goals over/under")
            is_ft_ah = (bid == 4 and (not bt or bt == "asian handicap")) or (bid is None and bt == "asian handicap")
            if not (is_ft_1x2 or is_ft_ou or is_ft_ah):
                continue
            for v in bet.get("values", []):
                lb = str(v.get("value") or "").strip()
                od = _to_float(v.get("odd"))
                if not od or od <= 1.0:
                    continue
                if is_ft_1x2:
                    llow = lb.lower()
                    if llow in ("home", "draw", "away"):
                        x12[llow] = od
                elif is_ft_ou:
                    m_ou = _OU_RE.match(lb)
                    if m_ou:
                        ou_lines[float(m_ou.group(2))][m_ou.group(1).lower()] = od
                elif is_ft_ah:
                    m_ah = _AH_RE.match(lb)
                    if m_ah:
                        side = m_ah.group(1).lower()
                        val = float(m_ah.group(2))
                        ah_lines[val if side == "home" else -val][side] = od

        if all(k in x12 for k in ("home", "draw", "away")):
            m0_1x2[canon_bm] = (x12["home"], x12["draw"], x12["away"])
            if canon_bm == "Bet365":
                ks = ("B365H", "B365D", "B365A") if phase == "OPEN" else ("B365CH", "B365CD", "B365CA")
                groups[f"B365_{phase}_1X2"] = {ks[0]: x12["home"], ks[1]: x12["draw"], ks[2]: x12["away"]}
            elif canon_bm == "Pinnacle":
                ks = ("PIN_OPEN_H", "PIN_OPEN_D", "PIN_OPEN_A") if phase == "OPEN" else ("PIN_CLOSE_H", "PIN_CLOSE_D", "PIN_CLOSE_A")
                groups[f"PIN_{phase}_1X2"] = {ks[0]: x12["home"], ks[1]: x12["draw"], ks[2]: x12["away"]}

        if 2.5 in ou_lines and "over" in ou_lines[2.5] and "under" in ou_lines[2.5]:
            m0_ou25[canon_bm] = (ou_lines[2.5]["over"], ou_lines[2.5]["under"])
            if canon_bm == "Bet365":
                ks = ("B365>2.5", "B365<2.5") if phase == "OPEN" else ("B365C>2.5", "B365C<2.5")
                groups[f"B365_{phase}_OU25"] = {ks[0]: ou_lines[2.5]["over"], ks[1]: ou_lines[2.5]["under"]}
            elif canon_bm == "Pinnacle":
                ks = ("PIN_OPEN_O25", "PIN_OPEN_U25") if phase == "OPEN" else ("PIN_CLOSE_O25", "PIN_CLOSE_U25")
                groups[f"PIN_{phase}_OU25"] = {ks[0]: ou_lines[2.5]["over"], ks[1]: ou_lines[2.5]["under"]}

        if canon_bm == "Pinnacle":
            main_ou = _select_main_line(ou_lines, "over", "under")
            if main_ou:
                ks = ("PIN_MAIN_OU_LINE", "PIN_MAIN_OU_OVER", "PIN_MAIN_OU_UNDER") if phase == "OPEN" else ("PIN_CLOSE_OU_LINE", "PIN_CLOSE_OU_OVER", "PIN_CLOSE_OU_UNDER")
                groups[f"PIN_{phase}_MAIN_OU"] = {ks[0]: main_ou[0], ks[1]: main_ou[1], ks[2]: main_ou[2]}
            main_ah = _select_main_line(ah_lines, "home", "away")
            if main_ah:
                ks = ("PIN_OPEN_AH", "PIN_OPEN_AHH", "PIN_OPEN_AHA") if phase == "OPEN" else ("PIN_CLOSE_AH", "PIN_CLOSE_AHH", "PIN_CLOSE_AHA")
                groups[f"PIN_{phase}_AH"] = {ks[0]: main_ah[0], ks[1]: main_ah[1], ks[2]: main_ah[2]}
        elif canon_bm == "Bet365":
            main_ah = _select_main_line(ah_lines, "home", "away")
            if main_ah:
                ks = ("AHh", "B365AHH", "B365AHA") if phase == "OPEN" else ("AHCh", "B365CAHH", "B365CAHA")
                groups[f"B365_{phase}_AH"] = {ks[0]: main_ah[0], ks[1]: main_ah[1], ks[2]: main_ah[2]}
        elif canon_bm == "Crown":
            main_ou = _select_main_line(ou_lines, "over", "under")
            if main_ou:
                ks = ("CROWN_INIT_T", "CROWN_INIT_OVER", "CROWN_INIT_UNDER") if phase == "OPEN" else ("CROWN_T15_T", "CROWN_T15_OVER", "CROWN_T15_UNDER")
                gkey = "CROWN_INIT_OU" if phase == "OPEN" else "CROWN_T15_OU"
                groups[gkey] = {ks[0]: main_ou[0], ks[1]: main_ou[1], ks[2]: main_ou[2]}
            main_ah = _select_main_line(ah_lines, "home", "away")
            if main_ah:
                ks = ("CROWN_INIT_H", "CROWN_INIT_AHH", "CROWN_INIT_AHA") if phase == "OPEN" else ("CROWN_T15_H", "CROWN_T15_AHH", "CROWN_T15_AHA")
                gkey = "CROWN_INIT_AH" if phase == "OPEN" else "CROWN_T15_AH"
                groups[gkey] = {ks[0]: main_ah[0], ks[1]: main_ah[1], ks[2]: main_ah[2]}
    return groups, m0_1x2, m0_ou25



ODDSPAPI_BASE = "https://api.oddspapi.io/v4"
ODDSPAPI_M0_MAP = {
    "bet365": "Bet365",
    "betvictor": "BetVictor",
    "interwetten": "Interwetten",
    "ladbrokes": "Ladbrokes",
    "pinnacle": "Pinnacle",
    "williamhill": "William Hill",
}


def _oddspapi_get(path: str, params: Dict[str, Any], api_key: str, timeout: int = 30) -> Tuple[Optional[Any], bytes]:
    q = dict(params, apiKey=api_key)
    url = f"{ODDSPAPI_BASE}/{path}?{urllib.parse.urlencode(q)}"
    for attempt in range(3):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                return json.loads(raw.decode("utf-8")), raw
        except urllib.error.HTTPError as exc:
            body = exc.read()
            if exc.code == 404:
                return None, b""
            if exc.code == 429:
                wait_s = 2.5 * (attempt + 1)
                try:
                    j = json.loads(body.decode("utf-8"))
                    if isinstance(j, dict) and j.get("retryMs"):
                        wait_s = max(wait_s, float(j["retryMs"]) / 1000.0 + 0.2)
                except Exception:
                    pass
                time.sleep(wait_s)
                continue
            raise
    return None, b""


def load_oddspapi_markets(api_key: str, cache_dir: Path) -> Dict[str, Dict[str, Any]]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    cpath = cache_dir / "oddspapi_markets_10.json"
    if cpath.exists() and (time.time() - cpath.stat().st_mtime) < 86400:
        try:
            data = json.loads(cpath.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    try:
        data, _ = _oddspapi_get("markets", {"sportId": 10}, api_key)
    except Exception as exc:
        print(f"  [WARN] OddsPapi /markets 获取失败: {exc}", file=sys.stderr)
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    if isinstance(data, list):
        for m in data:
            mid = str(m.get("marketId") or "")
            if mid:
                out[mid] = m
        cpath.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    return out


def _oddspapi_is_excluded_market(text: str) -> bool:
    """[V4.5 P0-2] 严格排除半场、单队、角球、红黄牌、球员及特殊时段盘口。"""
    t = f" {text.lower()} "
    bad_terms = (
        "first half", "1st half", "2nd half", "second half", "half time", "halftime",
        " 1h ", " 2h ", " half ",
        "home team", "away team", "team total", "home goals", "away goals",
        "home total", "away total", "home over", "away over", "home under", "away under",
        "corner", "card", "booking", "yellow", "red card", "shot", "foul", "offside",
        "throw", "player", "goalscorer", "scorer", "interval", "10 min", "15 min",
        "odd/even", "even/odd", "both teams", "btts", "clean sheet", "win to nil",
        "penalty", "extra time", "overtime", "to qualify", "method of",
    )
    return any(b in t for b in bad_terms)


def _oddspapi_is_ft_ou_market(mid: str, mname: str, sides: List[Tuple[str, float, bool, Optional[float], str]]) -> bool:
    """[V4.5 P0-2] 仅允许全场进球大小球（market 1010 或规范全场进球盘口名；无meta时仅认纯over/under）。"""
    if str(mid) == "1010":
        return True
    mn = re.sub(r"\s+", " ", (mname or "").strip().lower())
    if _oddspapi_is_excluded_market(mn):
        return False
    if any(_oddspapi_is_excluded_market(s[0]) for s in sides):
        return False
    if mn:
        allowed_exact = {
            "total goals", "full time total goals", "fulltime total goals",
            "goals over/under", "over/under", "match goals",
            "goal line", "asian total", "asian total goals", "total goals over/under",
        }
        if mn in allowed_exact:
            return True
        if re.fullmatch(r"(?:full\s*time\s+)?(?:total\s+goals|goals\s+over/under|over/under|match\s+goals)(?:\s*\d+(?:\.\d+)?)?", mn):
            return True
        return False
    # 无 markets_meta 时，仅认 bookmakerOutcomeId 含 over/under 且不含任何黑名单关键词的纯二元大小盘
    s_txt = f"{sides[0][0]} {sides[1][0]}"
    return ("over" in s_txt and "under" in s_txt)


def _oddspapi_is_ft_ah_market(mname: str, sides: List[Tuple[str, float, bool, Optional[float], str]]) -> bool:
    """[V4.5 P0-2] 仅允许全场亚洲让球盘（规范全场亚盘名；无meta时仅认纯home/away）。"""
    mn = re.sub(r"\s+", " ", (mname or "").strip().lower())
    if _oddspapi_is_excluded_market(mn):
        return False
    # 注意：AH 的 sides[i][0] 含有 home/away，不能用含 "home"/"away" 单词的黑名单，只检查非 home/away 的黑名单
    side_txt = f" {sides[0][0]} {sides[1][0]} ".lower()
    ah_bad = ("half", "corner", "card", "booking", "shot", "foul", "offside", "player", "team", "extra time", "overtime")
    if any(b in side_txt for b in ah_bad):
        return False
    if mn:
        allowed_exact = {
            "asian handicap", "full time asian handicap", "fulltime asian handicap",
            "handicap", "match handicap", "asian handicap (0.0)",
        }
        if mn in allowed_exact or mn.startswith("asian handicap "):
            return True
        return False
    return (("home" in sides[0][0] and "away" in sides[1][0]) or ("away" in sides[0][0] and "home" in sides[1][0]))


def _dt_utc_pair(ts_list: List[str]) -> Tuple[str, str]:
    """将多条腿的 ISO 时间字符串全部解析为 UTC datetime，返回 (最早UTC, 最晚UTC)；任一无效则返回 ('', '')。"""
    if not ts_list or any(not t for t in ts_list):
        return "", ""
    dts: List[datetime] = []
    for t in ts_list:
        dt = _parse_iso_utc(t)
        if dt is None:
            return "", ""
        dts.append(dt)
    return min(dts).strftime("%Y-%m-%dT%H:%M:%SZ"), max(dts).strftime("%Y-%m-%dT%H:%M:%SZ")


def _oddspapi_extract_ou_ah_from_book(
    book_obj: Dict[str, Any],
    markets_meta: Dict[str, Dict[str, Any]],
) -> Tuple[
    Optional[Tuple[float, float, float]],
    Optional[Tuple[float, float]],
    Optional[Tuple[float, float, float]],
    Optional[Tuple[float, float, float]],
    str,
    Dict[str, str],
    Dict[str, str],
]:
    """[V4.6 P0-1/P0-2] 逐市场独立提取双边完整腿 UTC 最早与最晚时间戳 (ts_map, ts_max_map)。"""
    mkts = book_obj.get("markets") or {}
    ts_map: Dict[str, str] = {"1X2": "", "OU25": "", "MAIN_OU": "", "AH": ""}
    ts_max_map: Dict[str, str] = {"1X2": "", "OU25": "", "MAIN_OU": "", "AH": ""}
    all_leg_dts: List[datetime] = []

    def _leg_ts(p_obj: Dict[str, Any]) -> str:
        ts = str(p_obj.get("bookmakerChangedAt") or p_obj.get("changedAt") or "")
        dt = _parse_iso_utc(ts)
        if dt is not None:
            all_leg_dts.append(dt)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        return ""

    # 1. 1X2 (market 101) — 3 腿必须全部具备有效 UTC 时间戳
    m1x2 = None
    m101 = mkts.get("101")
    if isinstance(m101, dict) and m101.get("marketActive", True):
        oc = m101.get("outcomes") or {}
        legs = []
        leg_ts_list: List[str] = []
        for oid in ("101", "102", "103"):
            p0 = (oc.get(oid) or {}).get("players", {}).get("0", {})
            if p0.get("active") is not False and _to_float(p0.get("price")):
                legs.append(float(p0["price"]))
                leg_ts_list.append(_leg_ts(p0))
        if len(legs) == 3 and all(x > 1.0 for x in legs):
            m1x2 = (legs[0], legs[1], legs[2])
            t_min, t_max = _dt_utc_pair(leg_ts_list)
            ts_map["1X2"], ts_max_map["1X2"] = t_min, t_max

    # 2. O/U 2.5 (market 1010) — 双边腿必须同时具备有效 UTC 时间戳
    ou25 = None
    m1010 = mkts.get("1010")
    if isinstance(m1010, dict) and m1010.get("marketActive", True):
        oc = m1010.get("outcomes") or {}
        ov = (oc.get("1010") or {}).get("players", {}).get("0", {})
        un = (oc.get("1011") or {}).get("players", {}).get("0", {})
        ov_p, un_p = _to_float(ov.get("price")), _to_float(un.get("price"))
        if ov.get("active") is not False and un.get("active") is not False and ov_p and un_p and ov_p > 1.0 and un_p > 1.0:
            ou25 = (ov_p, un_p)
            t_min, t_max = _dt_utc_pair([_leg_ts(ov), _leg_ts(un)])
            ts_map["OU25"], ts_max_map["OU25"] = t_min, t_max

    # 3. 通用扫描所有全场大小球与亚盘（严格全场白名单 + 逐市场双边时间戳）
    ou_cands: List[Tuple[bool, float, float, float, float, str, str]] = []
    ah_cands: List[Tuple[bool, float, float, float, float, str, str]] = []
    for mid, mobj in mkts.items():
        if not isinstance(mobj, dict) or mobj.get("marketActive") is False:
            continue
        meta = markets_meta.get(str(mid), {})
        mname = str(meta.get("marketName") or "").lower()
        oc = mobj.get("outcomes") or {}
        if len(oc) != 2:
            continue
        sides: List[Tuple[str, float, bool, Optional[float], str]] = []
        for oid, oobj in oc.items():
            p0 = (oobj.get("players") or {}).get("0") or {}
            if p0.get("active") is False:
                continue
            pr = _to_float(p0.get("price"))
            if not pr or pr <= 1.0:
                continue
            boid = str(p0.get("bookmakerOutcomeId") or "").lower()
            oname = ""
            for mo in (meta.get("outcomes") or []):
                if str(mo.get("outcomeId")) == str(oid):
                    oname = str(mo.get("outcomeName") or "").lower()
                    break
            line_val = _to_float(meta.get("handicap"))
            if line_val is None and "/" in boid:
                line_val = _to_float(boid.split("/", 1)[0])
            if line_val is None:
                m_num = re.search(r"([+-]?\d+(?:\.\d+)?)", oname or mname)
                if m_num:
                    line_val = _to_float(m_num.group(1))
            sides.append((f"{boid} {oname}".strip(), pr, bool(p0.get("mainLine")), line_val, _leg_ts(p0)))
        if len(sides) != 2:
            continue

        is_ou = _oddspapi_is_ft_ou_market(str(mid), mname, sides)
        is_ah = _oddspapi_is_ft_ah_market(mname, sides)

        if is_ou and not is_ah:
            ov_s = next((s for s in sides if "over" in s[0] or "大" in s[0]), None)
            un_s = next((s for s in sides if "under" in s[0] or "小" in s[0]), None)
            if ov_s and un_s and ov_s[3] is not None:
                t_line = ov_s[3]
                if 0.5 <= t_line <= 6.5:
                    is_main = ov_s[2] or un_s[2]
                    t_min, t_max = _dt_utc_pair([ov_s[4], un_s[4]])
                    ou_cands.append((is_main, abs(ov_s[1] - un_s[1]), t_line, ov_s[1], un_s[1], t_min, t_max))
                    if abs(t_line - 2.5) < 1e-6 and ou25 is None:
                        ou25 = (ov_s[1], un_s[1])
                        ts_map["OU25"], ts_max_map["OU25"] = t_min, t_max
        elif is_ah and not is_ou:
            hm_s = next((s for s in sides if "home" in s[0] or "1" == s[0]), None)
            aw_s = next((s for s in sides if "away" in s[0] or "2" == s[0]), None)
            if hm_s and aw_s and hm_s[3] is not None:
                h_line = hm_s[3]
                is_main = hm_s[2] or aw_s[2]
                t_min, t_max = _dt_utc_pair([hm_s[4], aw_s[4]])
                ah_cands.append((is_main, abs(hm_s[1] - aw_s[1]), h_line, hm_s[1], aw_s[1], t_min, t_max))

    main_ou = None
    if ou_cands:
        ou_cands.sort(key=lambda x: (0 if x[0] else 1, x[1]))
        main_ou = (ou_cands[0][2], ou_cands[0][3], ou_cands[0][4])
        ts_map["MAIN_OU"], ts_max_map["MAIN_OU"] = ou_cands[0][5], ou_cands[0][6]

    main_ah = None
    if ah_cands:
        ah_cands.sort(key=lambda x: (0 if x[0] else 1, x[1]))
        main_ah = (ah_cands[0][2], ah_cands[0][3], ah_cands[0][4])
        ts_map["AH"], ts_max_map["AH"] = ah_cands[0][5], ah_cands[0][6]

    latest_ts = max(all_leg_dts).strftime("%Y-%m-%dT%H:%M:%SZ") if all_leg_dts else ""
    return m1x2, ou25, main_ou, main_ah, latest_ts, ts_map, ts_max_map


def _parse_oddspapi_odds_payload_v46(
    odds_json: Dict[str, Any],
    markets_meta: Dict[str, Dict[str, Any]],
    phase: str = "OPEN",
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Tuple[float, float, float]], Dict[str, Tuple[float, float]], str, Dict[str, str], Dict[str, str]]:
    """[V4.6 P0-1] 逐公司且逐市场独立提取最早/最晚 UTC 报价时间戳 (group_quote_utc, group_quote_max_utc)。"""
    groups: Dict[str, Dict[str, Any]] = {}
    group_quote_utc: Dict[str, str] = {}
    group_quote_max_utc: Dict[str, str] = {}
    m0_1x2: Dict[str, Tuple[float, float, float]] = {}
    m0_ou25: Dict[str, Tuple[float, float]] = {}
    best_dt: Optional[datetime] = None
    fallback_ts = str(odds_json.get("updatedAt") or "")

    book_odds = odds_json.get("bookmakerOdds") or {}
    for slug, bobj in book_odds.items():
        if not isinstance(bobj, dict) or "+" in slug or slug in {"demo", "singbet-b", "vertexv1"}:
            continue
        if bobj.get("suspended"):
            continue
        m1x2, ou25, main_ou, main_ah, ts, ts_map, ts_max_map = _oddspapi_extract_ou_ah_from_book(bobj, markets_meta)
        has_any_leg_ts = bool(ts)
        bm_level_ts = "" if has_any_leg_ts else str(bobj.get("changedAt") or bobj.get("updatedAt") or "")
        ts_dt = _parse_iso_utc(ts)
        if ts_dt is not None and (best_dt is None or ts_dt > best_dt):
            best_dt = ts_dt

        if slug in ODDSPAPI_M0_MAP:
            m0_name = ODDSPAPI_M0_MAP[slug]
            if m1x2:
                m0_1x2[m0_name] = m1x2
            if ou25:
                m0_ou25[m0_name] = ou25

        def _set_g(gkey: str, gval: Dict[str, Any], mkt_k: str) -> None:
            groups[gkey] = gval
            group_quote_utc[gkey] = ts_map.get(mkt_k) or bm_level_ts
            group_quote_max_utc[gkey] = ts_max_map.get(mkt_k) or bm_level_ts

        if slug == "bet365":
            if m1x2:
                k_h, k_d, k_a = ("B365H", "B365D", "B365A") if phase == "OPEN" else ("B365CH", "B365CD", "B365CA")
                _set_g("B365_1X2", {k_h: m1x2[0], k_d: m1x2[1], k_a: m1x2[2]}, "1X2")
            if ou25:
                k_o, k_u = ("B365>2.5", "B365<2.5") if phase == "OPEN" else ("B365C>2.5", "B365C<2.5")
                _set_g("B365_OU25", {k_o: ou25[0], k_u: ou25[1]}, "OU25")
            if main_ah:
                k_h, k_o, k_a = ("AHh", "B365AHH", "B365AHA") if phase == "OPEN" else ("AHCh", "B365CAHH", "B365CAHA")
                _set_g("B365_AH", {k_h: main_ah[0], k_o: main_ah[1], k_a: main_ah[2]}, "AH")
        elif slug == "pinnacle":
            if main_ou:
                k_t, k_o, k_u = ("PIN_MAIN_OU_LINE", "PIN_MAIN_OU_OVER", "PIN_MAIN_OU_UNDER") if phase == "OPEN" else ("PIN_CLOSE_OU_LINE", "PIN_CLOSE_OU_OVER", "PIN_CLOSE_OU_UNDER")
                gkey = "PIN_OPEN_MAIN_OU" if phase == "OPEN" else "PIN_CLOSE_MAIN_OU"
                _set_g(gkey, {k_t: main_ou[0], k_o: main_ou[1], k_u: main_ou[2]}, "MAIN_OU")
            if main_ah:
                k_h, k_o, k_a = ("PIN_OPEN_AH", "PIN_OPEN_AHH", "PIN_OPEN_AHA") if phase == "OPEN" else ("PIN_CLOSE_AH", "PIN_CLOSE_AHH", "PIN_CLOSE_AHA")
                gkey = "PIN_OPEN_AH" if phase == "OPEN" else "PIN_CLOSE_AH"
                _set_g(gkey, {k_h: main_ah[0], k_o: main_ah[1], k_a: main_ah[2]}, "AH")
        elif slug in ("crown",):
            if main_ah:
                k_h, k_o, k_a = ("CROWN_INIT_H", "CROWN_INIT_AHH", "CROWN_INIT_AHA") if phase == "OPEN" else ("CROWN_T15_H", "CROWN_T15_AHH", "CROWN_T15_AHA")
                gkey = "CROWN_INIT_AH" if phase == "OPEN" else "CROWN_T15_AH"
                _set_g(gkey, {k_h: main_ah[0], k_o: main_ah[1], k_a: main_ah[2]}, "AH")
            if main_ou:
                k_t, k_o, k_u = ("CROWN_INIT_T", "CROWN_INIT_OVER", "CROWN_INIT_UNDER") if phase == "OPEN" else ("CROWN_T15_T", "CROWN_T15_OVER", "CROWN_T15_UNDER")
                gkey = "CROWN_INIT_OU" if phase == "OPEN" else "CROWN_T15_OU"
                _set_g(gkey, {k_t: main_ou[0], k_o: main_ou[1], k_u: main_ou[2]}, "MAIN_OU")
        elif slug == "singbet":
            if main_ah:
                k_h, k_o, k_a = ("SINGBET_INIT_H", "SINGBET_INIT_AHH", "SINGBET_INIT_AHA") if phase == "OPEN" else ("SINGBET_T15_H", "SINGBET_T15_AHH", "SINGBET_T15_AHA")
                gkey = "SINGBET_INIT_AH" if phase == "OPEN" else "SINGBET_T15_AH"
                _set_g(gkey, {k_h: main_ah[0], k_o: main_ah[1], k_a: main_ah[2]}, "AH")
            if main_ou:
                k_t, k_o, k_u = ("SINGBET_INIT_T", "SINGBET_INIT_OVER", "SINGBET_INIT_UNDER") if phase == "OPEN" else ("SINGBET_T15_T", "SINGBET_T15_OVER", "SINGBET_T15_UNDER")
                gkey = "SINGBET_INIT_OU" if phase == "OPEN" else "SINGBET_T15_OU"
                _set_g(gkey, {k_t: main_ou[0], k_o: main_ou[1], k_u: main_ou[2]}, "MAIN_OU")

    best_ts_s = best_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if best_dt is not None else fallback_ts
    return groups, m0_1x2, m0_ou25, best_ts_s, group_quote_utc, group_quote_max_utc


def _parse_oddspapi_odds_payload_detailed(
    odds_json: Dict[str, Any],
    markets_meta: Dict[str, Dict[str, Any]],
    phase: str = "OPEN",
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Tuple[float, float, float]], Dict[str, Tuple[float, float]], str, Dict[str, str]]:
    groups, m0_1x2, m0_ou25, best_ts_s, group_quote_utc, _ = _parse_oddspapi_odds_payload_v46(odds_json, markets_meta, phase=phase)
    return groups, m0_1x2, m0_ou25, best_ts_s, group_quote_utc


def _parse_oddspapi_odds_payload(
    odds_json: Dict[str, Any],
    markets_meta: Dict[str, Dict[str, Any]],
    phase: str = "OPEN",
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Tuple[float, float, float]], Dict[str, Tuple[float, float]], str]:
    groups, m0_1x2, m0_ou25, ts, _ = _parse_oddspapi_odds_payload_detailed(odds_json, markets_meta, phase=phase)
    return groups, m0_1x2, m0_ou25, ts


def _oddspapi_parse_historical_opening(
    hist_json: Dict[str, Any],
    markets_meta: Dict[str, Dict[str, Any]],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Tuple[float, float, float]], Dict[str, Tuple[float, float]], Dict[str, str]]:
    """[V4.7] 从 OddsPapi /v4/historical-odds 提取各公司最早(createdAt最小)真实初盘。"""
    groups: Dict[str, Dict[str, Any]] = {}
    m0_1x2: Dict[str, Tuple[float, float, float]] = {}
    m0_ou25: Dict[str, Tuple[float, float]] = {}
    open_ts_map: Dict[str, str] = {}
    bms = hist_json.get("bookmakers") or {}

    def _earliest_entry(entries: Any) -> Optional[Tuple[datetime, float, str, bool]]:
        if not isinstance(entries, list):
            return None
        best_dt: Optional[datetime] = None
        best_val: Optional[Tuple[datetime, float, str, bool]] = None
        for ent in entries:
            if not isinstance(ent, dict):
                continue
            pr = _to_float(ent.get("price"))
            if not pr or pr <= 1.0:
                continue
            dt = _parse_iso_utc(str(ent.get("createdAt") or ent.get("bookmakerChangedAt") or ent.get("changedAt") or ""))
            if dt is None:
                continue
            if best_dt is None or dt < best_dt:
                best_dt = dt
                best_val = (dt, pr, str(ent.get("bookmakerOutcomeId") or "").lower(), bool(ent.get("mainLine")))
        return best_val

    for raw_slug, bobj in bms.items():
        if not isinstance(bobj, dict):
            continue
        slug = raw_slug.split("+", 1)[0].lower()
        mkts = bobj.get("markets") or {}

        # 1X2 (101)
        m101 = mkts.get("101")
        if isinstance(m101, dict):
            oc = m101.get("outcomes") or {}
            legs = []
            dts = []
            for oid in ("101", "102", "103"):
                e = _earliest_entry((oc.get(oid) or {}).get("players", {}).get("0"))
                if e:
                    legs.append(e[1])
                    dts.append(e[0])
            if len(legs) == 3:
                t_s = min(dts).strftime("%Y-%m-%dT%H:%M:%SZ")
                if slug in ODDSPAPI_M0_MAP:
                    m0_1x2[ODDSPAPI_M0_MAP[slug]] = (legs[0], legs[1], legs[2])
                if slug == "pinnacle":
                    groups["PIN_OPEN_1X2"] = {"PIN_OPEN_H": legs[0], "PIN_OPEN_D": legs[1], "PIN_OPEN_A": legs[2]}
                    open_ts_map["PIN_OPEN_1X2"] = t_s
                elif slug == "bet365":
                    groups["B365_1X2"] = {"B365H": legs[0], "B365D": legs[1], "B365A": legs[2]}
                    open_ts_map["B365_1X2"] = t_s

        # OU & AH full-time earliest legs
        ou_cands: List[Tuple[bool, float, float, float, float, str]] = []
        ah_cands: List[Tuple[bool, float, float, float, float, str]] = []
        for mid, mobj in mkts.items():
            if not isinstance(mobj, dict):
                continue
            meta = markets_meta.get(str(mid), {})
            mname = str(meta.get("marketName") or "").lower()
            oc = mobj.get("outcomes") or {}
            if len(oc) != 2:
                continue
            sides: List[Tuple[str, float, bool, Optional[float], str]] = []
            for oid, oobj in oc.items():
                e = _earliest_entry((oobj.get("players") or {}).get("0"))
                if not e:
                    continue
                boid = e[2]
                oname = ""
                for mo in (meta.get("outcomes") or []):
                    if str(mo.get("outcomeId")) == str(oid):
                        oname = str(mo.get("outcomeName") or "").lower()
                        break
                lv = _to_float(meta.get("handicap"))
                if lv is None and "/" in boid:
                    lv = _to_float(boid.split("/", 1)[0])
                sides.append((f"{boid} {oname}".strip(), e[1], e[3], lv, e[0].strftime("%Y-%m-%dT%H:%M:%SZ")))
            if len(sides) != 2:
                continue
            if _oddspapi_is_ft_ou_market(str(mid), mname, sides):
                ov_s = next((s for s in sides if "over" in s[0] or "大" in s[0]), None)
                un_s = next((s for s in sides if "under" in s[0] or "小" in s[0]), None)
                if ov_s and un_s and ov_s[3] is not None and 0.5 <= ov_s[3] <= 6.5:
                    t_min, _ = _dt_utc_pair([ov_s[4], un_s[4]])
                    ou_cands.append((ov_s[2] or un_s[2], abs(ov_s[1] - un_s[1]), ov_s[3], ov_s[1], un_s[1], t_min))
                    if abs(ov_s[3] - 2.5) < 1e-6 and slug in ODDSPAPI_M0_MAP:
                        m0_ou25[ODDSPAPI_M0_MAP[slug]] = (ov_s[1], un_s[1])
            elif _oddspapi_is_ft_ah_market(mname, sides):
                hm_s = next((s for s in sides if "home" in s[0] or "1" == s[0]), None)
                aw_s = next((s for s in sides if "away" in s[0] or "2" == s[0]), None)
                if hm_s and aw_s and hm_s[3] is not None:
                    t_min, _ = _dt_utc_pair([hm_s[4], aw_s[4]])
                    ah_cands.append((hm_s[2] or aw_s[2], abs(hm_s[1] - aw_s[1]), hm_s[3], hm_s[1], aw_s[1], t_min))

        if ou_cands:
            ou_cands.sort(key=lambda x: (0 if x[0] else 1, x[1]))
            _, _, tl, ov_p, un_p, t_ou = ou_cands[0]
            if slug == "pinnacle":
                groups["PIN_OPEN_MAIN_OU"] = {"PIN_MAIN_OU_LINE": tl, "PIN_MAIN_OU_OVER": ov_p, "PIN_MAIN_OU_UNDER": un_p}
                open_ts_map["PIN_OPEN_MAIN_OU"] = t_ou
            elif slug in ("crown",):
                groups["CROWN_INIT_OU"] = {"CROWN_INIT_T": tl, "CROWN_INIT_OVER": ov_p, "CROWN_INIT_UNDER": un_p}
                open_ts_map["CROWN_INIT_OU"] = t_ou
            elif slug == "singbet":
                groups["SINGBET_INIT_OU"] = {"SINGBET_INIT_T": tl, "SINGBET_INIT_OVER": ov_p, "SINGBET_INIT_UNDER": un_p}
                open_ts_map["SINGBET_INIT_OU"] = t_ou

        if ah_cands:
            ah_cands.sort(key=lambda x: (0 if x[0] else 1, x[1]))
            _, _, hl, hm_p, aw_p, t_ah = ah_cands[0]
            if slug == "pinnacle":
                groups["PIN_OPEN_AH"] = {"PIN_OPEN_AH": hl, "PIN_OPEN_AHH": hm_p, "PIN_OPEN_AHA": aw_p}
                open_ts_map["PIN_OPEN_AH"] = t_ah
            elif slug in ("crown",):
                groups["CROWN_INIT_AH"] = {"CROWN_INIT_H": hl, "CROWN_INIT_AHH": hm_p, "CROWN_INIT_AHA": aw_p}
                open_ts_map["CROWN_INIT_AH"] = t_ah
            elif slug == "singbet":
                groups["SINGBET_INIT_AH"] = {"SINGBET_INIT_H": hl, "SINGBET_INIT_AHH": hm_p, "SINGBET_INIT_AHA": aw_p}
                open_ts_map["SINGBET_INIT_AH"] = t_ah

    return groups, m0_1x2, m0_ou25, open_ts_map


def _oddspapi_fetch_historical_opening(
    api_key: str,
    fixture_id: str,
    markets_meta: Dict[str, Dict[str, Any]],
    bookmakers: str = "pinnacle,crown,singbet",
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Tuple[float, float, float]], Dict[str, Tuple[float, float]], Dict[str, str]]:
    """[V4.7] 免费调用 OddsPapi /v4/historical-odds（0额度消耗）获取真实历史初盘；若套餐受限则静默回退。"""
    try:
        hist_json, _ = _oddspapi_get("historical-odds", {"fixtureId": fixture_id, "bookmakers": bookmakers}, api_key)
    except Exception:
        return {}, {}, {}, {}
    if not isinstance(hist_json, dict):
        return {}, {}, {}, {}
    return _oddspapi_parse_historical_opening(hist_json, markets_meta)


def _parse_oddsapi_io_event_odds(
    ev_json: Dict[str, Any],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Tuple[float, float, float]], str]:
    """[V4.7] 解析 Odds-API.io 单场返回的 Crown / Pinnacle 盘口，提取 CROWN_INIT_AH/OU 与 PIN_OPEN_AH/MAIN_OU。"""
    groups: Dict[str, Dict[str, Any]] = {}
    m0_1x2: Dict[str, Tuple[float, float, float]] = {}
    bms = ev_json.get("bookmakers") or {}
    latest_upd = ""

    for bm_name, mkt_list in bms.items():
        bn = str(bm_name or "").strip().lower()
        if not isinstance(mkt_list, list):
            continue
        is_crown = bn in ("crown",)
        is_pin = bn == "pinnacle"
        if not (is_crown or is_pin):
            continue
        for m in mkt_list:
            if not isinstance(m, dict):
                continue
            mn = str(m.get("name") or "").strip().lower()
            upd = str(m.get("updatedAt") or "")
            if upd and upd > latest_upd:
                latest_upd = upd
            if any(bad in mn for bad in ("ht", "half", "1h", "2h", "corner", "card", "team")):
                continue
            odds_arr = m.get("odds") or []
            if not isinstance(odds_arr, list) or not odds_arr:
                continue
            q0 = odds_arr[0] if isinstance(odds_arr[0], dict) else {}
            if mn in ("ml", "moneyline", "1x2"):
                h, d, a = _to_float(q0.get("home")), _to_float(q0.get("draw")), _to_float(q0.get("away"))
                if h and d and a and h > 1.0 and d > 1.0 and a > 1.0 and is_pin:
                    m0_1x2["Pinnacle"] = (h, d, a)
                    groups["PIN_OPEN_1X2"] = {"PIN_OPEN_H": h, "PIN_OPEN_D": d, "PIN_OPEN_A": a}
            elif mn in ("spread", "asian handicap", "handicap"):
                lv = _to_float(q0.get("hdp"))
                ho, ao = _to_float(q0.get("home")), _to_float(q0.get("away"))
                if lv is not None and ho and ao and ho > 1.0 and ao > 1.0:
                    if is_crown:
                        groups["CROWN_INIT_AH"] = {"CROWN_INIT_H": lv, "CROWN_INIT_AHH": ho, "CROWN_INIT_AHA": ao}
                    elif is_pin:
                        groups["PIN_OPEN_AH"] = {"PIN_OPEN_AH": lv, "PIN_OPEN_AHH": ho, "PIN_OPEN_AHA": ao}
            elif mn in ("totals", "over/under", "total goals"):
                lv = _to_float(q0.get("hdp"))
                ov, un = _to_float(q0.get("over")), _to_float(q0.get("under"))
                if lv is not None and 0.5 <= lv <= 6.5 and ov and un and ov > 1.0 and un > 1.0:
                    if is_crown:
                        groups["CROWN_INIT_OU"] = {"CROWN_INIT_T": lv, "CROWN_INIT_OVER": ov, "CROWN_INIT_UNDER": un}
                    elif is_pin:
                        groups["PIN_OPEN_MAIN_OU"] = {"PIN_MAIN_OU_LINE": lv, "PIN_MAIN_OU_OVER": ov, "PIN_MAIN_OU_UNDER": un}
    return groups, m0_1x2, latest_upd


def fetch_oddsapi_io_crown_prematch(
    api_key: str,
    xl_rows: List[Dict[str, Any]],
    cn_to_en: Dict[str, str],
    time_tolerance_hours: float = 12.0,
    min_opening_lead_hours: float = 12.0,
) -> List[Dict[str, Any]]:
    """[V4.7] 可选皇冠+平博直连源 (Odds-API.io)：仅当配置 ODDS_API_IO_KEY 时自动拉取 Crown + Pinnacle 赛前初盘。"""
    if not api_key:
        return []
    base = "https://api.odds-api.io/v3"
    try:
        url = f"{base}/events?{urllib.parse.urlencode({'apiKey': api_key, 'sport': 'football'})}"
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=25) as r:
            ev_list = json.loads(r.read().decode("utf-8"))
    except Exception as exc:
        print(f"  [WARN] Odds-API.io /events 拉取失败: {exc}", file=sys.stderr)
        return []
    if not isinstance(ev_list, list):
        return []

    fx_by_pair: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    for ev in ev_list:
        h, a = str(ev.get("home") or ""), str(ev.get("away") or "")
        ko_s = str(ev.get("date") or "")
        if not (h and a and ko_s):
            continue
        ko_utc = _parse_iso_utc(ko_s)
        if ko_utc is None:
            continue
        bj_dt = ko_utc.astimezone(BJ_TZ).replace(tzinfo=None)
        fx_by_pair[(h.lower(), a.lower())].append({
            "id": ev.get("id"), "home": h, "away": a, "lg": str((ev.get("league") or {}).get("name") or ""),
            "ko_utc": ko_utc, "bj_dt": bj_dt, "bj_key": bj_dt.strftime("%Y-%m-%d %H:%M"),
        })

    records: List[Dict[str, Any]] = []
    seen_ids = set()
    for x in xl_rows:
        if x["phase"] == "已完赛":
            continue
        en_h, en_a = cn_to_en.get(x["ch_h_clean"]), cn_to_en.get(x["ch_a_clean"])
        cands = fx_by_pair.get((en_h.lower(), en_a.lower()), []) if (en_h and en_a) else []
        best = None
        best_dh = 1e9
        for c in cands:
            if x["bj_dt"]:
                dh = abs((c["bj_dt"] - x["bj_dt"]).total_seconds()) / 3600.0
                if dh <= time_tolerance_hours and dh < best_dh:
                    best, best_dh = c, dh
        if not best or best["id"] in seen_ids:
            continue
        seen_ids.add(best["id"])
        try:
            u2 = f"{base}/odds?{urllib.parse.urlencode({'apiKey': api_key, 'eventId': best['id'], 'bookmakers': 'Crown,Pinnacle'})}"
            req2 = urllib.request.Request(u2, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req2, timeout=25) as r2:
                raw_b = r2.read()
                ev_odds = json.loads(raw_b.decode("utf-8"))
        except Exception:
            continue
        dl_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        groups, m0_1x2, upd_iso = _parse_oddsapi_io_event_odds(ev_odds)
        if not groups:
            continue
        gver: Dict[str, Tuple[bool, str]] = {}
        upd_dt = _parse_iso_utc(upd_iso)
        lead_h = ((best["ko_utc"] - upd_dt).total_seconds() / 3600.0) if upd_dt else 0.0
        is_early = lead_h >= min_opening_lead_hours
        for gk, vk in [("CROWN_INIT_AH", "crown_init_ah_verified"), ("CROWN_INIT_OU", "crown_init_ou_verified"),
                       ("PIN_OPEN_MAIN_OU", "pin_init_ou_verified"), ("PIN_OPEN_AH", "pin_init_ah_verified")]:
            if gk in groups:
                gver[vk] = (is_early, f"{'B级早盘' if is_early else 'C级存量'}(Odds-API.io:{lead_h:.1f}h)")
        records.append({
            "kind": "oddsapi_io_prematch", "is_prematch": True, "is_euro": True, "code": best["lg"],
            "date": best["bj_dt"].strftime("%Y-%m-%d"), "bj_dt": best["bj_dt"], "bj_key": best["bj_key"],
            "home": best["home"], "away": best["away"], "score": None,
            "groups": groups, "group_verifications": gver, "m0_1x2": m0_1x2, "m0_ou25": {},
            "source_file": f"oddsapi_io:v3:{best['id']}", "file_sha256": _sha256_bytes(raw_b),
            "cache_status": "FRESH_DOWNLOAD", "downloaded_utc": dl_iso, "provider_quote_utc": upd_iso or dl_iso,
            "meta": {"source_tag": "OddsAPI-io:Crown+Pin", "provider_quote_utc": upd_iso or dl_iso, "downloaded_utc": dl_iso},
        })
    return records


def fetch_oddspapi_prematch(
    api_key: str,
    xl_rows: List[Dict[str, Any]],
    cn_to_en: Dict[str, str],
    cache_dir: Path,
    min_date: datetime,
    max_date: datetime,
    time_tolerance_hours: float = 12.0,
    min_opening_lead_hours: float = 12.0,
    health_out: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """通过 OddsPapi v4 先拉赛程、仅对匹配场次拉取 singbet(皇冠)/pinnacle(平博)/bet365+M0 赔率。"""
    markets_meta = load_oddspapi_markets(api_key, cache_dir)
    fixtures: List[Dict[str, Any]] = []
    op_ok = True
    op_matched_pairs = set()
    op_fixture_status: Dict[Tuple[str, str], str] = {}
    op_pair_by_fid: Dict[str, Tuple[str, str]] = {}
    cur = min_date
    while cur <= max_date:
        nxt = min(max_date, cur + timedelta(days=9))
        try:
            data, _ = _oddspapi_get("fixtures", {
                "sportId": 10,
                "from": cur.strftime("%Y-%m-%dT00:00:00Z"),
                "to": nxt.strftime("%Y-%m-%dT23:59:59Z"),
                "hasOdds": "true",
            }, api_key)
            if isinstance(data, list):
                fixtures.extend(data)
            else:
                op_ok = False
        except Exception as exc:
            op_ok = False
            print(f"  [WARN] OddsPapi /fixtures 失败: {exc}", file=sys.stderr)
        cur = nxt + timedelta(days=1)
        if cur <= max_date:
            time.sleep(2.1)

    if not fixtures:
        return []

    fx_by_pair: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    for f in fixtures:
        h = str(f.get("participant1Name") or "").strip()
        a = str(f.get("participant2Name") or "").strip()
        st = str(f.get("startTime") or "")
        ko_utc = _parse_iso_utc(st)
        if not h or not a or not ko_utc:
            continue
        bj_dt = ko_utc.astimezone(BJ_TZ).replace(tzinfo=None)
        fx_by_pair[(h.lower(), a.lower())].append({
            "fixtureId": str(f.get("fixtureId") or ""),
            "home": h, "away": a,
            "lg": str(f.get("tournamentName") or ""),
            "ko_utc": ko_utc, "bj_dt": bj_dt,
            "bj_key": bj_dt.strftime("%Y-%m-%d %H:%M"),
            "is_prematch": True,
        })

    # 仅对输入表里能匹配上的赛程调用 /v4/odds，节省免费额度
    target_fids: Dict[str, Dict[str, Any]] = {}
    for x in xl_rows:
        if x["phase"] == "已完赛":
            continue
        en_h, en_a = cn_to_en.get(x["ch_h_clean"]), cn_to_en.get(x["ch_a_clean"])
        cands = fx_by_pair.get((en_h.lower(), en_a.lower()), []) if (en_h and en_a) else []
        if not cands and x["bj_dt"]:
            for (fh, fa), lst in fx_by_pair.items():
                if (en_h and fuzzy_sim(en_h, fh) >= 0.85) or (en_a and fuzzy_sim(en_a, fa) >= 0.85):
                    cands.extend(lst)
        best = None
        best_diff = 1e9
        for c in cands:
            if x["bj_dt"]:
                dh = abs((c["bj_dt"] - x["bj_dt"]).total_seconds()) / 3600.0
                if dh <= time_tolerance_hours and dh < best_diff:
                    best, best_diff = c, dh
        if best and best["fixtureId"]:
            pk = (en_h.lower(), en_a.lower())
            target_fids[best["fixtureId"]] = best
            op_matched_pairs.add(pk)
            op_pair_by_fid[best["fixtureId"]] = pk
            op_fixture_status[pk] = "PENDING_REQUEST"

    records: List[Dict[str, Any]] = []
    books_param = "pinnacle,crown,singbet,bet365,williamhill,ladbrokes,betvictor,interwetten"
    for fid, fmeta in target_fids.items():
        time.sleep(0.55)
        pk = op_pair_by_fid.get(fid, (fmeta["home"].lower(), fmeta["away"].lower()))
        try:
            odds_json, raw_bytes = _oddspapi_get("odds", {"fixtureId": fid, "bookmakers": books_param}, api_key)
        except urllib.error.HTTPError as exc:
            op_fixture_status[pk] = "QUOTA_EXCEEDED" if exc.code == 429 else "HTTP_ERROR"
            print(f"  [WARN] OddsPapi /odds fixture={fid} HTTP失败: {exc}", file=sys.stderr)
            continue
        except TimeoutError as exc:
            op_fixture_status[pk] = "TIMEOUT"
            print(f"  [WARN] OddsPapi /odds fixture={fid} 超时: {exc}", file=sys.stderr)
            continue
        except Exception as exc:
            op_fixture_status[pk] = "TIMEOUT" if "timed out" in str(exc).lower() else "HTTP_ERROR"
            print(f"  [WARN] OddsPapi /odds fixture={fid} 失败: {exc}", file=sys.stderr)
            continue
        if not isinstance(odds_json, dict):
            op_fixture_status[pk] = "HTTP_ERROR"
            continue
        dl_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        sha = _sha256_bytes(raw_bytes)
        groups, m0_1x2, m0_ou25, quote_iso, group_quote_utc = _parse_oddspapi_odds_payload_detailed(odds_json, markets_meta, phase="OPEN")
        # [V4.7] 尝试用免费 /v4/historical-odds (0额度消耗) 补齐皇冠+平博最早历史初盘
        time.sleep(3.05)
        h_groups, h_m0_1x2, h_m0_ou25, h_ts_map = _oddspapi_fetch_historical_opening(api_key, fid, markets_meta)
        for hk, hv in h_groups.items():
            groups[hk] = hv
        for bmk, mv in h_m0_1x2.items():
            m0_1x2[bmk] = mv
        for bmk, mv in h_m0_ou25.items():
            m0_ou25[bmk] = mv
        if not groups and not m0_1x2 and not m0_ou25:
            op_fixture_status[pk] = "SUCCESS_NO_MARKET"
            continue
        op_fixture_status[pk] = "SUCCESS_WITH_ODDS"
        gver: Dict[str, Tuple[bool, str]] = {}
        for gk, vk in [("PIN_OPEN_MAIN_OU", "pin_init_ou_verified"), ("PIN_OPEN_AH", "pin_init_ah_verified"),
                       ("CROWN_INIT_AH", "crown_init_ah_verified"), ("CROWN_INIT_OU", "crown_init_ou_verified")]:
            if gk in groups:
                ht = _parse_iso_utc(h_ts_map.get(gk, ""))
                if ht is not None and fmeta.get("ko_utc") and ((fmeta["ko_utc"] - ht).total_seconds() / 3600.0) >= min_opening_lead_hours:
                    gver[vk] = (True, "A级真实初盘(OddsPapi历史首条)")
                else:
                    gver[vk] = (False, "C级存量待核(OddsPapi实时盘)")
        if "SINGBET_INIT_AH" in groups:
            gver["singbet_init_ah_verified"] = (False, "OddsPapi:singbet|独立存量待核")
        if "SINGBET_INIT_OU" in groups:
            gver["singbet_init_ou_verified"] = (False, "OddsPapi:singbet|独立存量待核")

        records.append({
            "kind": "oddspapi_prematch", "is_prematch": True, "is_euro": True, "code": fmeta["lg"],
            "date": fmeta["bj_dt"].strftime("%Y-%m-%d"), "bj_dt": fmeta["bj_dt"], "bj_key": fmeta["bj_key"],
            "home": fmeta["home"], "away": fmeta["away"], "score": None,
            "groups": groups, "group_verifications": gver, "m0_1x2": m0_1x2, "m0_ou25": m0_ou25,
            "source_file": f"oddspapi:v4:{fid}", "file_sha256": sha, "cache_status": "FRESH_DOWNLOAD",
            "downloaded_utc": dl_iso, "provider_quote_utc": quote_iso,
            "oddspapi_fixture_id": fid, "apifb_fixture_id": "",
        })
    if health_out is not None:
        health_out["oddspapi"] = {"ok": op_ok, "pagination_complete": op_ok, "matched_pairs": op_matched_pairs, "fixture_status": op_fixture_status}
    return records


def fetch_oddspapi_single_fixture_t15(api_key: str, fixture_id: str, cache_dir: Path) -> Optional[Tuple[Dict[str, Any], str, str, str, Dict[str, Dict[str, Any]], Dict[str, str], Dict[str, str]]]:
    if not api_key or not fixture_id:
        return None
    markets_meta = load_oddspapi_markets(api_key, cache_dir)
    try:
        odds_json, raw_bytes = _oddspapi_get("odds", {"fixtureId": fixture_id, "bookmakers": "pinnacle,singbet,bet365"}, api_key)
    except Exception as exc:
        print(f"  [WARN] OddsPapi T-15m fixture={fixture_id} 失败: {exc}", file=sys.stderr)
        return None
    if not isinstance(odds_json, dict):
        return None
    groups, _, _, quote_iso, group_quote_utc = _parse_oddspapi_odds_payload_detailed(odds_json, markets_meta, phase="T15")
    flat: Dict[str, Any] = {}
    for g in groups.values():
        flat.update(g)
    dl_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return flat, _sha256_bytes(raw_bytes), quote_iso, dl_iso, groups, group_quote_utc


def fetch_apifootball_prematch(
    api_key: str,
    target_dates: List[str],
    quota: PersistentAPIQuotaGuard,
    max_pages_per_date: int = 100,
    min_opening_lead_hours: float = 12.0,
    health_out: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    base = "https://v3.football.api-sports.io"
    headers = {"x-apisports-key": api_key, "User-Agent": USER_AGENT}
    fixtures_by_id: Dict[int, Dict[str, Any]] = {}
    for d in sorted(set(target_dates)):
        if not quota.can_call(is_closing_task=False):
            break
        try:
            with urllib.request.urlopen(urllib.request.Request(f"{base}/fixtures?date={d}", headers=headers), timeout=25) as r:
                quota.record(dict(r.headers))
                for item in json.loads(r.read().decode("utf-8")).get("response", []):
                    fixtures_by_id[item["fixture"]["id"]] = item
        except Exception as exc:
            quota.record({}, failed=True)
            print(f"  [WARN] API-Football /fixtures?date={d} 失败: {exc}", file=sys.stderr)

    records: List[Dict[str, Any]] = []
    apifb_date_status: Dict[str, str] = {}
    for d in sorted(set(target_dates)):
        page = 1
        date_status = "COMPLETE"
        while page <= max_pages_per_date:
            if not quota.can_call(is_closing_task=False):
                date_status = "QUOTA_EXCEEDED"
                break
            try:
                with urllib.request.urlopen(urllib.request.Request(f"{base}/odds?date={d}&page={page}", headers=headers), timeout=25) as r:
                    quota.record(dict(r.headers))
                    raw_bytes = r.read()
                    data = json.loads(raw_bytes.decode("utf-8"))
            except TimeoutError as exc:
                quota.record({}, failed=True)
                date_status = "TIMEOUT"
                print(f"  [WARN] API-Football /odds?date={d}&page={page} 超时: {exc}", file=sys.stderr)
                break
            except Exception as exc:
                quota.record({}, failed=True)
                date_status = "TIMEOUT" if "timed out" in str(exc).lower() else "HTTP_ERROR"
                print(f"  [WARN] API-Football /odds?date={d}&page={page} 失败: {exc}", file=sys.stderr)
                break
            dl_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            page_sha = _sha256_bytes(raw_bytes)
            for item in data.get("response", []):
                fid = item["fixture"]["id"]
                fx = fixtures_by_id.get(fid)
                if not fx:
                    continue
                try:
                    ko_utc = datetime.fromisoformat(fx["fixture"]["date"].replace("Z", "+00:00")).astimezone(timezone.utc)
                    bj_dt = ko_utc.astimezone(BJ_TZ).replace(tzinfo=None)
                except Exception:
                    continue
                home, away, lg = fx["teams"]["home"]["name"], fx["teams"]["away"]["name"], fx["league"]["name"]
                upd_iso = str(item.get("update") or "")
                upd_dt = _parse_iso_utc(upd_iso)
                # [V3.5 修正] >=12h 早盘不能证明未曾变盘！API 赛前首次抓到的赔率默认仅记为 C 级(未核验存量盘)，
                # 仅当 SQLite 14天连续监控台账证明此前曾记录过 NO_ODDS 时，才升级为 B 级(首次可见盘 FIRST_SEEN)。
                pin_init_ok = False
                pin_msg = "C级存量待核(API未提供真实初盘标识)"

                groups, m0_1x2, m0_ou25 = _parse_apifb_bookmakers_atomic(item, phase="OPEN")
                if not groups and not m0_1x2 and not m0_ou25:
                    continue
                gver: Dict[str, Tuple[bool, str]] = {}
                if "PIN_OPEN_MAIN_OU" in groups:
                    gver["pin_init_ou_verified"] = (pin_init_ok, pin_msg)
                if "PIN_OPEN_AH" in groups:
                    gver["pin_init_ah_verified"] = (pin_init_ok, pin_msg)
                if "CROWN_INIT_AH" in groups:
                    gver["crown_init_ah_verified"] = (False, "C级存量待核(API-FB实时皇冠)")
                if "CROWN_INIT_OU" in groups:
                    gver["crown_init_ou_verified"] = (False, "C级存量待核(API-FB实时皇冠)")
                records.append({
                    "kind": "apifb_prematch", "is_prematch": True, "is_euro": True, "code": lg,
                    "date": bj_dt.strftime("%Y-%m-%d"), "bj_dt": bj_dt, "bj_key": bj_dt.strftime("%Y-%m-%d %H:%M"),
                    "home": home, "away": away, "score": None, "apifb_fixture_id": str(fid),
                    "source_sha256": f"apifb:{upd_iso or page_sha[:16]}", "provider_quote_utc": upd_iso,
                    "downloaded_utc": dl_iso, "cache_status": "FRESH_DOWNLOAD",
                    "group_verifications": gver,
                    "meta": {
                        "source_tag": f"API-FB:{lg}", "cache_freshness": "API实时拉取",
                        "en_match": f"{home} vs {away}", "apifb_fixture_id": str(fid),
                        "provider_quote_utc": upd_iso, "downloaded_utc": dl_iso,
                        "odds_timing_label": f"API-FB赛前({upd_iso[:16]})",
                    },
                    "groups": groups, "m0_1x2": m0_1x2, "m0_ou25": m0_ou25,
                })
            if page >= int(data.get("paging", {}).get("total") or 1):
                break
            page += 1
        else:
            if page > max_pages_per_date:
                date_status = "INCOMPLETE_PAGE"
        apifb_date_status[d] = date_status
    if health_out is not None:
        all_complete = bool(apifb_date_status) and all(v == "COMPLETE" for v in apifb_date_status.values())
        health_out["apifootball"] = {"ok": all_complete, "date_status": apifb_date_status}
    return records


def fetch_apifootball_single_fixture_t15(api_key: str, fixture_id: str, quota: PersistentAPIQuotaGuard) -> Optional[Tuple[Dict[str, Any], str, str, str, Dict[str, Dict[str, Any]], Dict[str, str]]]:
    if not quota.can_call(is_closing_task=True) or not fixture_id:
        return None
    url = f"https://v3.football.api-sports.io/odds?fixture={fixture_id}"
    req = urllib.request.Request(url, headers={"x-apisports-key": api_key, "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            quota.record(dict(r.headers))
            raw_bytes = r.read()
            data = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        quota.record({}, failed=True)
        print(f"  [WARN] T-15m 单场拉取 fixture={fixture_id} 失败: {exc}", file=sys.stderr)
        return None
    resp = data.get("response", [])
    if not resp:
        return None
    item = resp[0]
    groups, _, _ = _parse_apifb_bookmakers_atomic(item, phase="T15")
    flat: Dict[str, Any] = {}
    for g in groups.values():
        flat.update(g)
    upd_iso = str(item.get("update") or "")
    group_quote_utc = {gname: upd_iso for gname in groups if upd_iso}
    dl_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return flat, _sha256_bytes(raw_bytes), upd_iso, dl_iso, groups, group_quote_utc


def load_team_map(map_path: Path) -> Dict[str, str]:
    merged = dict(SEED_CN_TO_EN)
    if map_path.exists():
        try:
            saved = json.loads(map_path.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                merged.update({str(k): str(v) for k, v in saved.items() if k and v})
        except Exception as exc:
            print(f"  [WARN] 读取队名映射失败 {map_path}: {exc}", file=sys.stderr)
    return merged


def save_team_map(map_path: Path, mapping: Dict[str, str]) -> None:
    map_path.parent.mkdir(parents=True, exist_ok=True)
    map_path.write_text(json.dumps(dict(sorted(mapping.items())), ensure_ascii=False, indent=2), encoding="utf-8")


def bootstrap_team_mapping(xl_rows: List[Dict[str, Any]], fd_records: List[Dict[str, Any]], existing_map: Dict[str, str]) -> Dict[str, str]:
    cn_to_en = dict(existing_map)
    by_dt_score, fd_by_team = defaultdict(list), defaultdict(list)
    for m in fd_records:
        if m["bj_key"] and m["score"]:
            by_dt_score[(m["bj_key"], m["score"])].append(m)
        fd_by_team[("H", m["home"])].append(m)
        fd_by_team[("A", m["away"])].append(m)

    votes: Dict[str, Counter] = defaultdict(Counter)
    for x in xl_rows:
        if not x["bj_key"] or not x["score"]:
            continue
        cands = list(by_dt_score.get((x["bj_key"], x["score"]), []))
        if not cands:
            try:
                dt0 = datetime.strptime(x["bj_key"], "%Y-%m-%d %H:%M")
                for delta in (-60, 60, -30, 30, -15, 15):
                    cands.extend(by_dt_score.get(((dt0 + timedelta(minutes=delta)).strftime("%Y-%m-%d %H:%M"), x["score"]), []))
            except ValueError:
                pass
        if len(cands) == 1:
            votes[x["ch_h_clean"]][cands[0]["home"]] += 1
            votes[x["ch_a_clean"]][cands[0]["away"]] += 1

    for cn, cnts in votes.items():
        if cn not in cn_to_en:
            en, top_v = cnts.most_common(1)[0]
            if top_v >= 2 and top_v / sum(cnts.values()) >= 0.70:
                cn_to_en[cn] = en

    for _ in range(5):
        added = 0
        for x in xl_rows:
            if not x["bj_dt"]:
                continue
            en_h, en_a = cn_to_en.get(x["ch_h_clean"]), cn_to_en.get(x["ch_a_clean"])
            if en_h and not en_a:
                cands = [m for m in fd_by_team[("H", en_h)] if m["bj_dt"] and abs((m["bj_dt"] - x["bj_dt"]).total_seconds()) <= 12 * 3600 and (not x["score"] or not m["score"] or m["score"] == x["score"])]
                if len(cands) == 1:
                    cn_to_en[x["ch_a_clean"]] = cands[0]["away"]
                    added += 1
            elif en_a and not en_h:
                cands = [m for m in fd_by_team[("A", en_a)] if m["bj_dt"] and abs((m["bj_dt"] - x["bj_dt"]).total_seconds()) <= 12 * 3600 and (not x["score"] or not m["score"] or m["score"] == x["score"])]
                if len(cands) == 1:
                    cn_to_en[x["ch_h_clean"]] = cands[0]["home"]
                    added += 1
        if added == 0:
            break
    return cn_to_en


class PrematchSnapshotLedger:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path))
        self.conn.execute("PRAGMA busy_timeout = 5000")
        self._init_and_migrate()

    def _ensure_column(self, table: str, col: str, col_def: str) -> None:
        existing = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if col not in existing:
            self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_def}")

    def _init_and_migrate(self) -> None:
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS prematch_snapshots (
                match_key TEXT PRIMARY KEY,
                en_match TEXT,
                source_tag TEXT,
                apifb_fixture_id TEXT DEFAULT '',
                first_seen_utc TEXT NOT NULL,
                first_source_sha256 TEXT NOT NULL DEFAULT '',
                first_quote_sha256 TEXT NOT NULL DEFAULT '',
                first_payload_json TEXT NOT NULL,
                latest_seen_utc TEXT NOT NULL,
                latest_source_sha256 TEXT NOT NULL DEFAULT '',
                latest_quote_sha256 TEXT NOT NULL DEFAULT '',
                latest_payload_json TEXT NOT NULL,
                t15_captured_utc TEXT DEFAULT '',
                t15_payload_json TEXT DEFAULT '',
                run_count INTEGER NOT NULL DEFAULT 1,
                independent_snapshot_count INTEGER NOT NULL DEFAULT 1,
                odds_change_count INTEGER NOT NULL DEFAULT 0
            )
        """)
        for col, cdef in [
            ("apifb_fixture_id", "TEXT DEFAULT ''"),
            ("oddspapi_fixture_id", "TEXT DEFAULT ''"),
            ("first_source_sha256", "TEXT NOT NULL DEFAULT ''"),
            ("first_quote_sha256", "TEXT NOT NULL DEFAULT ''"),
            ("latest_source_sha256", "TEXT NOT NULL DEFAULT ''"),
            ("latest_quote_sha256", "TEXT NOT NULL DEFAULT ''"),
            ("t15_captured_utc", "TEXT DEFAULT ''"),
            ("t15_payload_json", "TEXT DEFAULT ''"),
            ("run_count", "INTEGER NOT NULL DEFAULT 1"),
            ("independent_snapshot_count", "INTEGER NOT NULL DEFAULT 1"),
            ("odds_change_count", "INTEGER NOT NULL DEFAULT 0"),
        ]:
            self._ensure_column("prematch_snapshots", col, cdef)

        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(prematch_snapshots)").fetchall()}
        if "obs_count" in cols:
            self.conn.execute("UPDATE prematch_snapshots SET run_count = obs_count WHERE run_count = 1 AND obs_count > 1")
            # 为 v2.0 迁移过来的老记录补算 latest_quote_sha256，防止重跑同价数据时误加独立快照计数
            rows_no_sha = self.conn.execute(
                "SELECT match_key, latest_payload_json FROM prematch_snapshots WHERE latest_quote_sha256 = ''"
            ).fetchall()
            for mk, pjson in rows_no_sha:
                try:
                    qsha = _quote_fingerprint(json.loads(pjson))
                    self.conn.execute(
                        "UPDATE prematch_snapshots SET first_quote_sha256 = ?, latest_quote_sha256 = ? WHERE match_key = ?",
                        (qsha, qsha, mk),
                    )
                except Exception:
                    pass

        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS prematch_odds_history (
                history_id INTEGER PRIMARY KEY AUTOINCREMENT,
                match_key TEXT NOT NULL,
                observed_utc TEXT NOT NULL,
                phase_tag TEXT NOT NULL DEFAULT 'PREMATCH',
                source_tag TEXT NOT NULL,
                source_sha256 TEXT NOT NULL,
                quote_sha256 TEXT NOT NULL,
                api_update_iso TEXT DEFAULT '',
                is_odds_changed INTEGER NOT NULL DEFAULT 0,
                payload_json TEXT NOT NULL,
                UNIQUE(match_key, source_sha256, quote_sha256, phase_tag)
            )
        """)
        self._ensure_column("prematch_odds_history", "phase_tag", "TEXT NOT NULL DEFAULT 'PREMATCH'")
        self._ensure_column("prematch_odds_history", "api_update_iso", "TEXT DEFAULT ''")
        self._ensure_column("prematch_odds_history", "is_odds_changed", "INTEGER NOT NULL DEFAULT 0")
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS fixture_watch_registry (
                match_key TEXT PRIMARY KEY,
                kickoff_bj TEXT DEFAULT '',
                first_registered_utc TEXT NOT NULL,
                last_scanned_utc TEXT NOT NULL,
                scan_count INTEGER NOT NULL DEFAULT 1,
                had_no_odds_scan INTEGER NOT NULL DEFAULT 0
            )
        """)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS first_seen_locks (
                match_key TEXT NOT NULL,
                bookmaker TEXT NOT NULL,
                market TEXT NOT NULL,
                evidence_grade TEXT NOT NULL,
                is_verified INTEGER NOT NULL DEFAULT 0,
                line_val REAL,
                odd_1 REAL,
                odd_2 REAL,
                odd_3 REAL,
                provider_quote_utc TEXT DEFAULT '',
                locked_utc TEXT NOT NULL,
                source_sha256 TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (match_key, bookmaker, market)
            )
        """)
        self._ensure_column("first_seen_locks", "is_verified", "INTEGER NOT NULL DEFAULT 0")
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS market_watch_registry (
                match_key TEXT NOT NULL,
                bookmaker TEXT NOT NULL,
                market TEXT NOT NULL,
                first_registered_utc TEXT NOT NULL,
                last_scanned_utc TEXT NOT NULL,
                scan_count INTEGER NOT NULL DEFAULT 1,
                had_no_odds_scan INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (match_key, bookmaker, market)
            )
        """)
        self._ensure_column("prematch_snapshots", "lifecycle_state", "TEXT NOT NULL DEFAULT 'REGISTERED'")
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS frozen_initial_predictions (
                match_key TEXT PRIMARY KEY,
                p_init REAL,
                o_init REAL,
                home_prob_init REAL,
                draw_prob_init REAL,
                away_prob_init REAL,
                devig_fav_init TEXT DEFAULT '',
                n_1x2_init INTEGER NOT NULL DEFAULT 0,
                n_ou25_init INTEGER NOT NULL DEFAULT 0,
                m0_1x2_json TEXT DEFAULT '{}',
                m0_ou25_json TEXT DEFAULT '{}',
                m0_bookmakers TEXT DEFAULT '',
                crown_init_h REAL,
                crown_init_ahh REAL,
                crown_init_aha REAL,
                crown_init_t REAL,
                crown_init_over REAL,
                crown_init_under REAL,
                pin_init_h REAL,
                pin_init_ahh REAL,
                pin_init_aha REAL,
                pin_init_t REAL,
                pin_init_over REAL,
                pin_init_under REAL,
                b365_init_h REAL,
                b365_init_d REAL,
                b365_init_a REAL,
                b365_init_o25 REAL,
                b365_init_u25 REAL,
                b365_init_h_ah REAL,
                b365_init_ahh REAL,
                b365_init_aha REAL,
                crown_init_ah_verified INTEGER NOT NULL DEFAULT 0,
                crown_init_ou_verified INTEGER NOT NULL DEFAULT 0,
                pin_init_ou_verified INTEGER NOT NULL DEFAULT 0,
                source_sha256 TEXT NOT NULL DEFAULT '',
                provider_quote_utc TEXT DEFAULT '',
                captured_utc TEXT NOT NULL,
                model_version TEXT NOT NULL DEFAULT 'V1.0_FROZEN',
                prediction_state TEXT NOT NULL DEFAULT 'FROZEN',
                strict_rule_verdict TEXT DEFAULT '',
                track2_verdict TEXT DEFAULT '',
                verdict_cat TEXT DEFAULT '',
                usable_strict INTEGER NOT NULL DEFAULT 0
            )
        """)
        for col, cdef in [
            ("crown_init_ahh", "REAL"), ("crown_init_aha", "REAL"),
            ("crown_init_over", "REAL"), ("crown_init_under", "REAL"),
            ("pin_init_ahh", "REAL"), ("pin_init_aha", "REAL"),
            ("pin_init_over", "REAL"), ("pin_init_under", "REAL"),
            ("b365_init_h", "REAL"), ("b365_init_d", "REAL"), ("b365_init_a", "REAL"),
            ("b365_init_o25", "REAL"), ("b365_init_u25", "REAL"),
            ("b365_init_h_ah", "REAL"), ("b365_init_ahh", "REAL"), ("b365_init_aha", "REAL"),
            ("prediction_state", "TEXT NOT NULL DEFAULT 'FROZEN'"),
            ("rule_condition_note", "TEXT DEFAULT ''"),
            ("settleable_sample", "INTEGER NOT NULL DEFAULT 0"),
            ("pin_init_ah_verified", "INTEGER NOT NULL DEFAULT 0"),
            ("research_group_verdict", "TEXT DEFAULT ''"),
        ]:
            self._ensure_column("frozen_initial_predictions", col, cdef)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS t15_market_evidence (
                match_key TEXT NOT NULL,
                bookmaker TEXT NOT NULL,
                market TEXT NOT NULL,
                line_val REAL,
                odds_home REAL,
                odds_away REAL,
                odds_draw REAL,
                provider_quote_utc TEXT NOT NULL,
                downloaded_utc TEXT NOT NULL,
                source_sha256 TEXT NOT NULL,
                quote_age_min REAL,
                verified INTEGER NOT NULL DEFAULT 0,
                reject_reason TEXT DEFAULT '',
                recorded_utc TEXT NOT NULL,
                PRIMARY KEY (match_key, bookmaker, market)
            )
        """)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS fixture_request_status (
                match_key TEXT NOT NULL,
                source_name TEXT NOT NULL,
                bookmaker TEXT NOT NULL,
                market TEXT NOT NULL,
                request_status TEXT NOT NULL,
                checked_utc TEXT NOT NULL,
                PRIMARY KEY (match_key, source_name, bookmaker, market)
            )
        """)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS legacy_quarantined_predictions (
                match_key TEXT PRIMARY KEY,
                quarantined_utc TEXT NOT NULL,
                quarantine_reason TEXT NOT NULL,
                legacy_model_version TEXT DEFAULT '',
                p_init REAL,
                o_init REAL,
                strict_rule_verdict TEXT DEFAULT '',
                verdict_cat TEXT DEFAULT '',
                usable_strict INTEGER NOT NULL DEFAULT 0,
                raw_row_json TEXT NOT NULL
            )
        """)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS migration_audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                migrated_utc TEXT NOT NULL,
                match_key TEXT NOT NULL,
                action TEXT NOT NULL,
                reason TEXT NOT NULL,
                detail_json TEXT DEFAULT '{}'
            )
        """)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS research_group_observations (
                match_key TEXT PRIMARY KEY,
                observed_utc TEXT NOT NULL,
                p_val REAL,
                o_val REAL,
                crown_h REAL,
                crown_t REAL,
                pin_ah REAL,
                g3_verdict TEXT DEFAULT '',
                p2_verdict TEXT DEFAULT '',
                combined_verdict TEXT DEFAULT '',
                is_frozen INTEGER NOT NULL DEFAULT 0,
                frozen_utc TEXT DEFAULT '',
                source_sha256 TEXT DEFAULT '',
                model_version TEXT NOT NULL DEFAULT 'V4.1_RESEARCH'
            )
        """)
        for col, cdef in [
            ("is_frozen", "INTEGER NOT NULL DEFAULT 0"),
            ("frozen_utc", "TEXT DEFAULT ''"),
            ("source_sha256", "TEXT DEFAULT ''"),
        ]:
            self._ensure_column("research_group_observations", col, cdef)
        self._ensure_column("t15_market_evidence", "time_granularity", "TEXT DEFAULT ''")
        self._ensure_column("t15_market_evidence", "time_evidence_grade", "TEXT DEFAULT ''")
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS t15_market_conflicts (
                match_key TEXT NOT NULL,
                bookmaker TEXT NOT NULL,
                market TEXT NOT NULL,
                conflict_reason TEXT NOT NULL,
                quotes_json TEXT NOT NULL,
                recorded_utc TEXT NOT NULL,
                PRIMARY KEY (match_key, bookmaker, market)
            )
        """)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS research_rule_snapshots (
                match_key TEXT NOT NULL,
                rule_code TEXT NOT NULL,
                frozen_utc TEXT NOT NULL,
                p_val REAL,
                o_val REAL,
                line_val REAL,
                ah_line REAL,
                ou_line REAL,
                odd_1 REAL,
                odd_2 REAL,
                n_1x2_books INTEGER DEFAULT 0,
                m0_bookmakers TEXT DEFAULT '',
                prob_grade TEXT DEFAULT '',
                verdict TEXT NOT NULL,
                is_hit INTEGER NOT NULL DEFAULT 0,
                is_usable INTEGER NOT NULL DEFAULT 0,
                source_sha256 TEXT DEFAULT '',
                PRIMARY KEY (match_key, rule_code)
            )
        """)
        for col, cdef in [
            ("ah_line", "REAL"),
            ("ou_line", "REAL"),
            ("n_1x2_books", "INTEGER DEFAULT 0"),
            ("m0_bookmakers", "TEXT DEFAULT ''"),
            ("prob_grade", "TEXT DEFAULT ''"),
        ]:
            self._ensure_column("research_rule_snapshots", col, cdef)
        for tbl in ("frozen_initial_predictions", "research_rule_snapshots", "t15_market_evidence"):
            for vcol, vdef in [
                ("script_version", "TEXT DEFAULT ''"),
                ("prob_engine_version", "TEXT DEFAULT ''"),
                ("rule_engine_version", "TEXT DEFAULT ''"),
                ("db_schema_version", "TEXT DEFAULT ''"),
            ]:
                self._ensure_column(tbl, vcol, vdef)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS legacy_quarantined_research_rules (
                match_key TEXT NOT NULL,
                rule_code TEXT NOT NULL,
                quarantined_utc TEXT NOT NULL,
                quarantine_reason TEXT NOT NULL,
                p_val REAL,
                o_val REAL,
                n_1x2_books INTEGER DEFAULT 0,
                verdict TEXT DEFAULT '',
                raw_row_json TEXT NOT NULL,
                PRIMARY KEY (match_key, rule_code)
            )
        """)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS legacy_quarantined_t15_evidence (
                match_key TEXT NOT NULL,
                bookmaker TEXT NOT NULL,
                market TEXT NOT NULL,
                quarantined_utc TEXT NOT NULL,
                quarantine_reason TEXT NOT NULL,
                raw_row_json TEXT NOT NULL,
                PRIMARY KEY (match_key, bookmaker, market)
            )
        """)
        self._migrate_legacy_frozen_predictions()
        self.conn.commit()

    @staticmethod
    def _is_frozen_row_complete(row_dict: Dict[str, Any]) -> Tuple[bool, str]:
        cat = str(row_dict.get("verdict_cat") or "")
        verdict = str(row_dict.get("strict_rule_verdict") or "")
        usable = int(row_dict.get("usable_strict") or 0)
        p_init = _to_float(row_dict.get("p_init"))
        o_init = _to_float(row_dict.get("o_init"))
        n_1x2 = int(row_dict.get("n_1x2_init") or 0)
        n_ou = int(row_dict.get("n_ou25_init") or 0)
        if usable != 1 or cat not in ("STRICT_HIT", "STRICT_MISS"):
            return False, f"无效冻结类别或usable=0(cat={cat}, usable={usable})"
        if not verdict or verdict.startswith("待核") or "待核(" in verdict:
            return False, f"包含待核结论({verdict})"
        if p_init is None or n_1x2 < 2:
            return False, f"缺少有效P或1X2家数不足(n_1x2={n_1x2})"
        if cat == "STRICT_HIT":
            if "T1" in verdict:
                if not int(row_dict.get("crown_init_ah_verified") or 0) or _to_float(row_dict.get("crown_init_h")) is None:
                    return False, "T1缺少已核验皇冠初让"
                if not (_is_valid_price(row_dict.get("crown_init_ahh")) and _is_valid_price(row_dict.get("crown_init_aha"))):
                    return False, "T1缺少皇冠初盘双边水位"
            elif "M1严" in verdict:
                if o_init is None or n_ou < 2:
                    return False, f"M1严缺少有效O或OU家数不足(n_ou={n_ou})"
                if not int(row_dict.get("pin_init_ou_verified") or 0) or _to_float(row_dict.get("pin_init_t")) is None:
                    return False, "M1严缺少已核验平博初大小"
                if not (_is_valid_price(row_dict.get("pin_init_over")) and _is_valid_price(row_dict.get("pin_init_under"))):
                    return False, "M1严缺少平博初大小双边水位"
            elif "G1" in verdict or "G2新" in verdict:
                if o_init is None or n_ou < 2:
                    return False, f"G1/G2新缺少有效O或OU家数不足(n_ou={n_ou})"
                if not (int(row_dict.get("crown_init_ah_verified") or 0) and int(row_dict.get("crown_init_ou_verified") or 0)):
                    return False, "G1/G2新缺少已核验皇冠初盘"
                if not all(_is_valid_price(row_dict.get(k)) for k in ("crown_init_ahh", "crown_init_aha", "crown_init_over", "crown_init_under")):
                    return False, "G1/G2新缺少皇冠初盘双边水位"
        else:
            if o_init is None or n_ou < 2:
                return False, f"STRICT_MISS缺少有效O或OU家数不足(n_ou={n_ou})"
        return True, "OK"

    def _migrate_legacy_frozen_predictions(self, now_utc: Optional[datetime] = None) -> Dict[str, int]:
        now_u = now_utc or datetime.now(timezone.utc)
        now_s = now_u.strftime("%Y-%m-%dT%H:%M:%SZ")
        now_bj = now_u.astimezone(BJ_TZ).replace(tzinfo=None)
        cols = [r[1] for r in self.conn.execute("PRAGMA table_info(frozen_initial_predictions)").fetchall()]
        rows = self.conn.execute("SELECT * FROM frozen_initial_predictions").fetchall()
        stats = {"quarantined": 0, "synced": 0}
        for r in rows:
            rd = dict(zip(cols, r))
            mk = rd["match_key"]
            ok, reason = self._is_frozen_row_complete(rd)
            snap = self.conn.execute(
                "SELECT first_payload_json, lifecycle_state FROM prematch_snapshots WHERE match_key = ?", (mk,)
            ).fetchone()
            ko_bj = None
            if snap and snap[0]:
                try:
                    ko_s = str(json.loads(snap[0]).get("kickoff_bj") or "")
                    if ko_s:
                        ko_bj = datetime.strptime(ko_s[:16], "%Y-%m-%d %H:%M")
                except Exception:
                    ko_bj = None
            if ko_bj is None:
                fw = self.conn.execute("SELECT kickoff_bj FROM fixture_watch_registry WHERE match_key = ?", (mk,)).fetchone()
                if fw and fw[0]:
                    try:
                        ko_bj = datetime.strptime(str(fw[0])[:16], "%Y-%m-%d %H:%M")
                    except Exception:
                        ko_bj = None
            if not ok:
                self.conn.execute(
                    """INSERT OR IGNORE INTO legacy_quarantined_predictions
                       (match_key, quarantined_utc, quarantine_reason, legacy_model_version, p_init, o_init,
                        strict_rule_verdict, verdict_cat, usable_strict, raw_row_json)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        mk, now_s, reason, str(rd.get("model_version") or ""),
                        rd.get("p_init"), rd.get("o_init"),
                        str(rd.get("strict_rule_verdict") or ""), str(rd.get("verdict_cat") or ""),
                        int(rd.get("usable_strict") or 0), json.dumps(rd, ensure_ascii=False, default=str),
                    ),
                )
                self.conn.execute("DELETE FROM frozen_initial_predictions WHERE match_key = ?", (mk,))
                new_lc = "EXPIRED" if (ko_bj is not None and ko_bj <= now_bj) else "COLLECTING"
                self.conn.execute("UPDATE prematch_snapshots SET lifecycle_state = ? WHERE match_key = ?", (new_lc, mk))
                self.conn.execute(
                    "INSERT INTO migration_audit_log (migrated_utc, match_key, action, reason, detail_json) VALUES (?, ?, ?, ?, ?)",
                    (now_s, mk, "QUARANTINED_LEGACY_FROZEN", reason, json.dumps({"new_lifecycle_state": new_lc}, ensure_ascii=False)),
                )
                stats["quarantined"] += 1
            else:
                if snap and snap[1] != "FROZEN":
                    self.conn.execute("UPDATE prematch_snapshots SET lifecycle_state = 'FROZEN' WHERE match_key = ?", (mk,))
                    self.conn.execute(
                        "INSERT INTO migration_audit_log (migrated_utc, match_key, action, reason, detail_json) VALUES (?, ?, ?, ?, ?)",
                        (now_s, mk, "SYNCED_VALID_FROZEN", "同步旧库合法冻结状态为FROZEN", json.dumps({"prev_state": snap[1]}, ensure_ascii=False)),
                    )
                    stats["synced"] += 1
        # [V4.5 P0-3] 审计旧库 research_rule_snapshots（G3/P2 边界舍入、缺失家数或不可用冻结）
        rr_cols = [r[1] for r in self.conn.execute("PRAGMA table_info(research_rule_snapshots)").fetchall()]
        rr_rows = self.conn.execute("SELECT * FROM research_rule_snapshots").fetchall()
        for r in rr_rows:
            rd = dict(zip(rr_cols, r))
            mk = rd["match_key"]
            rc = str(rd.get("rule_code") or "")
            p_v = _to_float(rd.get("p_val"))
            o_v = _to_float(rd.get("o_val"))
            n_b = int(rd.get("n_1x2_books") or 0)
            is_usable = int(rd.get("is_usable") or 0)
            is_hit = int(rd.get("is_hit") or 0)
            bad_reason = ""
            row_sv = str(rd.get("script_version") or "").strip()
            if is_usable != 1:
                bad_reason = f"旧库研究组无效冻结(is_usable={is_usable})"
            elif n_b < 2:
                bad_reason = f"旧库研究组1X2家数不足(n_1x2_books={n_b}<2)"
            elif p_v is None:
                bad_reason = "旧库研究组缺少有效P"
            elif rc not in ("G3", "P2") and o_v is None:
                bad_reason = "旧库研究组缺少有效O"
            else:
                # 若 frozen_initial_predictions 中存在原始 m0_1x2_json，重算全精度未舍入 P_RAW
                fr_row = self.conn.execute(
                    "SELECT m0_1x2_json FROM frozen_initial_predictions WHERE match_key = ?", (mk,)
                ).fetchone()
                p_raw_check = p_v
                if fr_row and fr_row[0]:
                    try:
                        m0_raw = json.loads(fr_row[0])
                        if isinstance(m0_raw, dict):
                            ph_l, pa_l = [], []
                            for bm in M0_SIX_BOOKS:
                                v = m0_raw.get(bm)
                                if isinstance(v, (list, tuple)) and len(v) == 3:
                                    h, d, a = float(v[0]), float(v[1]), float(v[2])
                                    if h > 1.0 and d > 1.0 and a > 1.0:
                                        s = (1.0 / h) + (1.0 / d) + (1.0 / a)
                                        ph_l.append((1.0 / h) / s)
                                        pa_l.append((1.0 / a) / s)
                            if len(ph_l) >= 2:
                                p_raw_check = max(sum(ph_l) / len(ph_l), sum(pa_l) / len(pa_l))
                    except Exception:
                        pass
                if rc == "G3" and is_hit == 1 and p_raw_check < 0.70 - 1e-12:
                    bad_reason = f"旧库G3临界舍入误命中(P_RAW={p_raw_check:.6f}<0.70)"
                elif rc == "G3" and is_hit == 1 and abs(p_raw_check - 0.70) < 1e-6 and not (fr_row and fr_row[0]) and row_sv < "V4.4":
                    bad_reason = f"旧库G3疑似舍入边界0.7000且无原始1X2证据(P={p_raw_check:.6f})"
                elif rc == "P2" and is_hit == 1 and p_raw_check < 0.55 - 1e-12:
                    bad_reason = f"旧库P2临界舍入误命中(P_RAW={p_raw_check:.6f}<0.55)"
            if bad_reason:
                self.conn.execute(
                    """INSERT OR IGNORE INTO legacy_quarantined_research_rules
                       (match_key, rule_code, quarantined_utc, quarantine_reason, p_val, o_val, n_1x2_books, verdict, raw_row_json)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (mk, rc, now_s, bad_reason, p_v, o_v, n_b, str(rd.get("verdict") or ""), json.dumps(rd, ensure_ascii=False, default=str)),
                )
                self.conn.execute("DELETE FROM research_rule_snapshots WHERE match_key = ? AND rule_code = ?", (mk, rc))
                self.conn.execute(
                    "INSERT INTO migration_audit_log (migrated_utc, match_key, action, reason, detail_json) VALUES (?, ?, ?, ?, ?)",
                    (now_s, mk, "QUARANTINED_LEGACY_RESEARCH_RULE", bad_reason, json.dumps({"rule_code": rc}, ensure_ascii=False)),
                )
                stats["research_quarantined"] = stats.get("research_quarantined", 0) + 1

        # [V4.5 P0-3] 审计旧库 t15_market_evidence（缺下载时间/双边水位不完整/异常时效的虚假 verified=1）
        t15_cols = [r[1] for r in self.conn.execute("PRAGMA table_info(t15_market_evidence)").fetchall()]
        t15_rows = self.conn.execute("SELECT * FROM t15_market_evidence WHERE verified = 1").fetchall()
        for r in t15_rows:
            rd = dict(zip(t15_cols, r))
            mk = rd["match_key"]
            bm = str(rd.get("bookmaker") or "")
            mkt = str(rd.get("market") or "")
            dl_u = str(rd.get("downloaded_utc") or "").strip()
            pq_u = str(rd.get("provider_quote_utc") or "").strip()
            age_m = _to_float(rd.get("quote_age_min"))
            o1 = _to_float(rd.get("odds_home"))
            o2 = _to_float(rd.get("odds_away"))
            o3 = _to_float(rd.get("odds_draw"))
            t15_sv = str(rd.get("script_version") or "").strip()
            t15_bad = ""
            if not dl_u or not pq_u:
                t15_bad = "旧库T15缺少downloaded_utc或provider_quote_utc"
            elif not (_is_valid_price(o1) and _is_valid_price(o2)) or (mkt == "1X2" and not _is_valid_price(o3)):
                t15_bad = "旧库T15双边/三项水位不完整"
            elif age_m is None or age_m < 0:
                t15_bad = f"旧库T15报价时效异常(age={age_m})"
            elif t15_sv < "V4.5":
                t15_bad = f"旧版({t15_sv or 'V4.4及以前'})临盘证据缺少逐市场独立时间证明，禁止作A级统计"
            if t15_bad:
                self.conn.execute(
                    """INSERT OR IGNORE INTO legacy_quarantined_t15_evidence
                       (match_key, bookmaker, market, quarantined_utc, quarantine_reason, raw_row_json)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (mk, bm, mkt, now_s, t15_bad, json.dumps(rd, ensure_ascii=False, default=str)),
                )
                self.conn.execute(
                    """UPDATE t15_market_evidence
                       SET verified = 0, time_evidence_grade = 'D', reject_reason = ?
                       WHERE match_key = ? AND bookmaker = ? AND market = ?""",
                    (f"旧库迁移降级: {t15_bad}", mk, bm, mkt),
                )
                self.conn.execute(
                    "INSERT INTO migration_audit_log (migrated_utc, match_key, action, reason, detail_json) VALUES (?, ?, ?, ?, ?)",
                    (now_s, mk, "DOWNGRADED_LEGACY_T15_EVIDENCE", t15_bad, json.dumps({"bookmaker": bm, "market": mkt}, ensure_ascii=False)),
                )
                # [V4.6 Task 07] 同步清理 prematch_snapshots.t15_payload_json 中对应的旧核验锁定字段，确保后续导出一致
                ps_row = self.conn.execute(
                    "SELECT t15_payload_json FROM prematch_snapshots WHERE match_key = ?", (mk,)
                ).fetchone()
                if ps_row and ps_row[0]:
                    try:
                        t15_pl = json.loads(ps_row[0])
                        if isinstance(t15_pl, dict):
                            drop_map = {
                                ("Bet365", "1X2"): ("B365CH", "B365CD", "B365CA"),
                                ("Bet365", "OU25"): ("B365C>2.5", "B365C<2.5"),
                                ("Bet365", "AH"): ("AHCh", "B365CAHH", "B365CAHA"),
                                ("Pinnacle", "CLOSE_OU"): ("PIN_CLOSE_OU_LINE", "PIN_CLOSE_OU_OVER", "PIN_CLOSE_OU_UNDER"),
                                ("Pinnacle", "CLOSE_AH"): ("PIN_CLOSE_AH", "PIN_CLOSE_AHH", "PIN_CLOSE_AHA"),
                                ("Crown", "T15_AH"): ("CROWN_T15_H", "CROWN_T15_AHH", "CROWN_T15_AHA"),
                                ("Crown", "T15_OU"): ("CROWN_T15_T", "CROWN_T15_OVER", "CROWN_T15_UNDER"),
                                ("Singbet", "T15_AH"): ("SINGBET_T15_H", "SINGBET_T15_AHH", "SINGBET_T15_AHA"),
                                ("Singbet", "T15_OU"): ("SINGBET_T15_T", "SINGBET_T15_OVER", "SINGBET_T15_UNDER"),
                            }
                            for dk in drop_map.get((bm, mkt), ()):
                                t15_pl.pop(dk, None)
                            self.conn.execute(
                                "UPDATE prematch_snapshots SET t15_payload_json = ? WHERE match_key = ?",
                                (json.dumps(t15_pl, ensure_ascii=False), mk),
                            )
                    except Exception:
                        pass
                stats["t15_quarantined"] = stats.get("t15_quarantined", 0) + 1
        return stats

    def ensure_registered(
        self, match_key: str, en_match: str = "", kickoff_bj: str = "",
        initial_state: str = "REGISTERED", checked_utc: Optional[datetime] = None,
    ) -> None:
        now_s = (checked_utc or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
        cur = self.conn.execute("SELECT lifecycle_state FROM prematch_snapshots WHERE match_key = ?", (match_key,)).fetchone()
        if cur is None:
            empty_pl = json.dumps({"en_match": en_match, "kickoff_bj": kickoff_bj}, ensure_ascii=False)
            self.conn.execute(
                """INSERT INTO prematch_snapshots
                   (match_key, en_match, source_tag, first_seen_utc, first_source_sha256, first_quote_sha256,
                    first_payload_json, latest_seen_utc, latest_source_sha256, latest_quote_sha256,
                    latest_payload_json, run_count, independent_snapshot_count, odds_change_count, lifecycle_state)
                   VALUES (?, ?, 'REGISTERED_ONLY', ?, '', '', ?, ?, '', '', ?, 0, 0, 0, ?)""",
                (match_key, en_match, now_s, empty_pl, now_s, empty_pl, initial_state),
            )
            self.conn.commit()
        elif cur[0] == "REGISTERED" and initial_state == "EXPIRED":
            self.conn.execute("UPDATE prematch_snapshots SET lifecycle_state = 'EXPIRED' WHERE match_key = ?", (match_key,))
            self.conn.commit()

    def record_t15_market_evidence(
        self, match_key: str, bookmaker: str, market: str,
        line_val: Optional[float], odds_home: Optional[float], odds_away: Optional[float], odds_draw: Optional[float],
        provider_quote_utc: str, downloaded_utc: str, source_sha256: str,
        quote_age_min: Optional[float], verified: bool, reject_reason: str = "",
        checked_utc: Optional[datetime] = None, time_granularity: str = "",
    ) -> None:
        now_s = (checked_utc or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
        gran = time_granularity or ""
        if not verified:
            t_grade = "D"
        elif gran == "BOOKMAKER_QUOTE":
            t_grade = "A"
        elif gran == "PROVIDER_SNAPSHOT":
            t_grade = "B"
        else:
            t_grade = "C"
        self.conn.execute(
            """INSERT INTO t15_market_evidence
               (match_key, bookmaker, market, line_val, odds_home, odds_away, odds_draw,
                provider_quote_utc, downloaded_utc, source_sha256, quote_age_min, verified, reject_reason, recorded_utc,
                time_granularity, time_evidence_grade, script_version, prob_engine_version, rule_engine_version, db_schema_version)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(match_key, bookmaker, market) DO UPDATE SET
                 line_val = excluded.line_val, odds_home = excluded.odds_home, odds_away = excluded.odds_away,
                 odds_draw = excluded.odds_draw, provider_quote_utc = excluded.provider_quote_utc,
                 downloaded_utc = excluded.downloaded_utc, source_sha256 = excluded.source_sha256,
                 quote_age_min = excluded.quote_age_min, verified = excluded.verified,
                 reject_reason = excluded.reject_reason, recorded_utc = excluded.recorded_utc,
                 time_granularity = excluded.time_granularity,
                 time_evidence_grade = excluded.time_evidence_grade,
                 script_version = excluded.script_version,
                 prob_engine_version = excluded.prob_engine_version,
                 rule_engine_version = excluded.rule_engine_version,
                 db_schema_version = excluded.db_schema_version""",
            (match_key, bookmaker, market, line_val, odds_home, odds_away, odds_draw,
             provider_quote_utc or "", downloaded_utc or "", source_sha256 or "",
             quote_age_min, 1 if verified else 0, reject_reason or "", now_s, gran, t_grade,
             SCRIPT_VERSION, PROB_ENGINE_VERSION, RULE_ENGINE_VERSION, DB_SCHEMA_VERSION),
        )
        self.conn.commit()

    def record_t15_conflict(
        self, match_key: str, bookmaker: str, market: str, conflict_reason: str,
        quotes: List[Dict[str, Any]], checked_utc: Optional[datetime] = None,
    ) -> None:
        now_s = (checked_utc or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.conn.execute(
            """INSERT INTO t15_market_conflicts (match_key, bookmaker, market, conflict_reason, quotes_json, recorded_utc)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(match_key, bookmaker, market) DO UPDATE SET
                 conflict_reason = excluded.conflict_reason, quotes_json = excluded.quotes_json, recorded_utc = excluded.recorded_utc""",
            (match_key, bookmaker, market, conflict_reason, json.dumps(quotes, ensure_ascii=False), now_s),
        )
        self.conn.commit()

    def record_fixture_request_status(
        self, match_key: str, source_name: str, bookmaker: str, market: str,
        request_status: str, checked_utc: Optional[datetime] = None,
    ) -> None:
        now_s = (checked_utc or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.conn.execute(
            """INSERT INTO fixture_request_status (match_key, source_name, bookmaker, market, request_status, checked_utc)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(match_key, source_name, bookmaker, market) DO UPDATE SET
                 request_status = excluded.request_status, checked_utc = excluded.checked_utc""",
            (match_key, source_name, bookmaker, market, request_status, now_s),
        )
        self.conn.commit()

    def get_frozen_research_rule(self, match_key: str, rule_code: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            """SELECT verdict, is_hit, is_usable, frozen_utc, source_sha256
               FROM research_rule_snapshots WHERE match_key = ? AND rule_code = ?""",
            (match_key, rule_code),
        ).fetchone()
        if not row:
            return None
        return {"verdict": row[0], "is_hit": bool(row[1]), "is_usable": bool(row[2]), "frozen_utc": row[3], "source_sha256": row[4]}

    def freeze_research_rule(
        self, match_key: str, rule_code: str, verdict: str, is_hit: bool, is_usable: bool,
        p_val: Optional[float], o_val: Optional[float], line_val: Optional[float],
        odd_1: Optional[float], odd_2: Optional[float], source_sha256: str = "",
        checked_utc: Optional[datetime] = None,
        ah_line: Optional[float] = None, ou_line: Optional[float] = None,
        n_1x2_books: int = 0, m0_bookmakers: str = "", prob_grade: str = "",
    ) -> None:
        now_s = (checked_utc or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.conn.execute(
            """INSERT OR IGNORE INTO research_rule_snapshots
               (match_key, rule_code, frozen_utc, p_val, o_val, line_val, ah_line, ou_line, odd_1, odd_2, n_1x2_books, m0_bookmakers, prob_grade, verdict, is_hit, is_usable, source_sha256,
                script_version, prob_engine_version, rule_engine_version, db_schema_version)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (match_key, rule_code, now_s, p_val, o_val, line_val, ah_line, ou_line, odd_1, odd_2, n_1x2_books, m0_bookmakers or "", prob_grade or "", verdict,
             1 if is_hit else 0, 1 if is_usable else 0, source_sha256 or "",
             SCRIPT_VERSION, PROB_ENGINE_VERSION, RULE_ENGINE_VERSION, DB_SCHEMA_VERSION),
        )
        self.conn.commit()

    def get_frozen_research_observation(self, match_key: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            """SELECT p_val, o_val, crown_h, crown_t, pin_ah, g3_verdict, p2_verdict, combined_verdict, frozen_utc, source_sha256
               FROM research_group_observations WHERE match_key = ? AND is_frozen = 1""",
            (match_key,),
        ).fetchone()
        if not row:
            return None
        return {
            "p_val": row[0], "o_val": row[1], "crown_h": row[2], "crown_t": row[3], "pin_ah": row[4],
            "g3_verdict": row[5], "p2_verdict": row[6], "combined_verdict": row[7],
            "frozen_utc": row[8], "source_sha256": row[9], "is_frozen": True,
        }

    def record_research_observation(
        self, match_key: str, data: Dict[str, Any], freeze_now: bool = False,
        source_sha256: str = "", checked_utc: Optional[datetime] = None,
    ) -> None:
        existing = self.get_frozen_research_observation(match_key)
        if existing is not None:
            return  # [V4.1 Task 08] 已冻结的 G3/P2 研究结论禁止跨轮覆盖或重复统计
        now_s = (checked_utc or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.conn.execute(
            """INSERT INTO research_group_observations
               (match_key, observed_utc, p_val, o_val, crown_h, crown_t, pin_ah, g3_verdict, p2_verdict, combined_verdict,
                is_frozen, frozen_utc, source_sha256, model_version)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(match_key) DO UPDATE SET
                 observed_utc = excluded.observed_utc, p_val = excluded.p_val, o_val = excluded.o_val,
                 crown_h = excluded.crown_h, crown_t = excluded.crown_t, pin_ah = excluded.pin_ah,
                 g3_verdict = excluded.g3_verdict, p2_verdict = excluded.p2_verdict,
                 combined_verdict = excluded.combined_verdict,
                 is_frozen = excluded.is_frozen, frozen_utc = excluded.frozen_utc,
                 source_sha256 = excluded.source_sha256""",
            (match_key, now_s, data.get("p_val"), data.get("o_val"), data.get("crown_h"),
             data.get("crown_t"), data.get("pin_ah"), data.get("g3_verdict", ""),
             data.get("p2_verdict", ""), data.get("combined_verdict", ""),
             1 if freeze_now else 0, now_s if freeze_now else "", source_sha256 or "", "V4.1_RESEARCH"),
        )
        self.conn.commit()

    def get_locked_t15_markets(self, match_key: str) -> Dict[str, Dict[str, Any]]:
        rows = self.conn.execute(
            """SELECT bookmaker, market, line_val, odds_home, odds_away, odds_draw, provider_quote_utc, quote_age_min
               FROM t15_market_evidence WHERE match_key = ? AND verified = 1""",
            (match_key,),
        ).fetchall()
        out: Dict[str, Dict[str, Any]] = {}
        for bm, mk, lv, oh, oa, od, pq, age in rows:
            out[f"{bm}:{mk}"] = {
                "bookmaker": bm, "market": mk, "line_val": lv,
                "odds_home": oh, "odds_away": oa, "odds_draw": od,
                "provider_quote_utc": pq, "quote_age_min": age,
            }
        return out

    def register_fixture_scan(self, match_key: str, kickoff_bj: str, has_odds_now: bool, checked_utc: Optional[datetime] = None) -> int:
        now_s = (checked_utc or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
        no_odds_flag = 0 if has_odds_now else 1
        row = self.conn.execute(
            "SELECT scan_count, had_no_odds_scan FROM fixture_watch_registry WHERE match_key = ?", (match_key,)
        ).fetchone()
        if row is None:
            self.conn.execute(
                "INSERT INTO fixture_watch_registry (match_key, kickoff_bj, first_registered_utc, last_scanned_utc, scan_count, had_no_odds_scan) VALUES (?, ?, ?, ?, 1, ?)",
                (match_key, kickoff_bj, now_s, now_s, no_odds_flag),
            )
            self.conn.commit()
            return 0  # 首次登记本身没有“此前”的 NO_ODDS 记录
        prior_no_odds = int(row[1])
        new_no_odds = max(prior_no_odds, no_odds_flag)
        self.conn.execute(
            "UPDATE fixture_watch_registry SET last_scanned_utc = ?, scan_count = scan_count + 1, had_no_odds_scan = ? WHERE match_key = ?",
            (now_s, new_no_odds, match_key),
        )
        self.conn.commit()
        return prior_no_odds

    def register_market_scan(
        self, match_key: str, bookmaker: str, market: str, has_odds_now: bool,
        checked_utc: Optional[datetime] = None, no_odds_eligible: bool = True,
    ) -> int:
        """[V3.8 P0-5] 按 (match_key, bookmaker, market) 独立追踪 NO_ODDS 历史；仅当数据源具备能力且接口成功且全场无盘时才计为有效 NO_ODDS。"""
        now_s = (checked_utc or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
        no_odds_flag = 1 if ((not has_odds_now) and no_odds_eligible) else 0
        row = self.conn.execute(
            "SELECT scan_count, had_no_odds_scan FROM market_watch_registry WHERE match_key = ? AND bookmaker = ? AND market = ?",
            (match_key, bookmaker, market),
        ).fetchone()
        if row is None:
            self.conn.execute(
                """INSERT INTO market_watch_registry
                   (match_key, bookmaker, market, first_registered_utc, last_scanned_utc, scan_count, had_no_odds_scan)
                   VALUES (?, ?, ?, ?, ?, 1, ?)""",
                (match_key, bookmaker, market, now_s, now_s, no_odds_flag),
            )
            self.conn.commit()
            return 0
        prior_no_odds = int(row[1])
        new_no_odds = max(prior_no_odds, no_odds_flag)
        self.conn.execute(
            """UPDATE market_watch_registry
               SET last_scanned_utc = ?, scan_count = scan_count + 1, had_no_odds_scan = ?
               WHERE match_key = ? AND bookmaker = ? AND market = ?""",
            (now_s, new_no_odds, match_key, bookmaker, market),
        )
        self.conn.commit()
        return prior_no_odds

    def lock_first_seen_market(
        self, match_key: str, bookmaker: str, market: str,
        is_grade_a: bool, prior_had_no_odds: bool,
        line_val: Optional[float], odd_1: Optional[float], odd_2: Optional[float], odd_3: Optional[float],
        provider_quote_utc: str, source_sha256: str, checked_utc: Optional[datetime] = None,
    ) -> Tuple[str, Optional[float], Optional[float], Optional[float], Optional[float], bool, bool, str, str]:
        """[V3.9] 盘口、时间戳、来源、核验状态原子绑定锁存；同时返回 (is_existing_lock, existing_source_sha256, existing_locked_utc) 以防跨轮次拼接。"""
        existing = self.conn.execute(
            "SELECT evidence_grade, is_verified, line_val, odd_1, odd_2, odd_3, source_sha256, locked_utc FROM first_seen_locks WHERE match_key = ? AND bookmaker = ? AND market = ?",
            (match_key, bookmaker, market),
        ).fetchone()
        if existing:
            return str(existing[0]), existing[2], existing[3], existing[4], existing[5], bool(existing[1]), True, str(existing[6] or ""), str(existing[7] or "")

        if is_grade_a:
            grade, verified_int = "A", 1
        elif not provider_quote_utc:
            grade, verified_int = "D", 0
        elif prior_had_no_odds:
            grade, verified_int = "B", 0
        else:
            grade, verified_int = "C", 0

        now_s = (checked_utc or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.conn.execute(
            """INSERT OR IGNORE INTO first_seen_locks
               (match_key, bookmaker, market, evidence_grade, is_verified, line_val, odd_1, odd_2, odd_3, provider_quote_utc, locked_utc, source_sha256)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (match_key, bookmaker, market, grade, verified_int, line_val, odd_1, odd_2, odd_3, provider_quote_utc, now_s, source_sha256),
        )
        self.conn.commit()
        return grade, line_val, odd_1, odd_2, odd_3, bool(verified_int), False, source_sha256, now_s

    def set_lifecycle_state(self, match_key: str, state: str) -> None:
        self.conn.execute("UPDATE prematch_snapshots SET lifecycle_state = ? WHERE match_key = ?", (state, match_key))
        self.conn.commit()

    def get_frozen_prediction(self, match_key: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            """SELECT p_init, o_init, home_prob_init, draw_prob_init, away_prob_init, devig_fav_init,
                      n_1x2_init, n_ou25_init, m0_bookmakers,
                      crown_init_h, crown_init_ahh, crown_init_aha, crown_init_t, crown_init_over, crown_init_under,
                      pin_init_h, pin_init_ahh, pin_init_aha, pin_init_t, pin_init_over, pin_init_under,
                      b365_init_h, b365_init_d, b365_init_a, b365_init_o25, b365_init_u25,
                      b365_init_h_ah, b365_init_ahh, b365_init_aha,
                      crown_init_ah_verified, crown_init_ou_verified, pin_init_ou_verified, pin_init_ah_verified,
                      source_sha256, provider_quote_utc, captured_utc, model_version, prediction_state,
                      strict_rule_verdict, track2_verdict, verdict_cat, usable_strict,
                      rule_condition_note, settleable_sample, research_group_verdict
               FROM frozen_initial_predictions WHERE match_key = ?""",
            (match_key,),
        ).fetchone()
        if not row:
            return None
        return {
            "p_init": row[0], "o_init": row[1],
            "home_prob_init": row[2], "draw_prob_init": row[3], "away_prob_init": row[4],
            "devig_fav_init": row[5], "n_1x2_init": row[6], "n_ou25_init": row[7],
            "m0_bookmakers": row[8],
            "crown_init_h": row[9], "crown_init_ahh": row[10], "crown_init_aha": row[11],
            "crown_init_t": row[12], "crown_init_over": row[13], "crown_init_under": row[14],
            "pin_init_h": row[15], "pin_init_ahh": row[16], "pin_init_aha": row[17],
            "pin_init_t": row[18], "pin_init_over": row[19], "pin_init_under": row[20],
            "b365_init_h": row[21], "b365_init_d": row[22], "b365_init_a": row[23],
            "b365_init_o25": row[24], "b365_init_u25": row[25],
            "b365_init_h_ah": row[26], "b365_init_ahh": row[27], "b365_init_aha": row[28],
            "crown_init_ah_verified": bool(row[29]), "crown_init_ou_verified": bool(row[30]),
            "pin_init_ou_verified": bool(row[31]), "pin_init_ah_verified": bool(row[32]),
            "source_sha256": row[33], "provider_quote_utc": row[34], "captured_utc": row[35],
            "model_version": row[36], "prediction_state": row[37],
            "strict_rule_verdict": row[38], "track2_verdict": row[39],
            "verdict_cat": row[40], "usable_strict": bool(row[41]),
            "rule_condition_note": row[42] or "", "settleable_sample": bool(row[43]),
            "research_group_verdict": row[44] or "",
        }

    def freeze_initial_prediction(self, match_key: str, data: Dict[str, Any]) -> None:
        self.conn.execute(
            """INSERT OR IGNORE INTO frozen_initial_predictions
               (match_key, p_init, o_init, home_prob_init, draw_prob_init, away_prob_init, devig_fav_init,
                n_1x2_init, n_ou25_init, m0_1x2_json, m0_ou25_json, m0_bookmakers,
                crown_init_h, crown_init_ahh, crown_init_aha, crown_init_t, crown_init_over, crown_init_under,
                pin_init_h, pin_init_ahh, pin_init_aha, pin_init_t, pin_init_over, pin_init_under,
                b365_init_h, b365_init_d, b365_init_a, b365_init_o25, b365_init_u25,
                b365_init_h_ah, b365_init_ahh, b365_init_aha,
                crown_init_ah_verified, crown_init_ou_verified, pin_init_ou_verified, pin_init_ah_verified,
                source_sha256, provider_quote_utc, captured_utc, model_version, prediction_state,
                strict_rule_verdict, track2_verdict, verdict_cat, usable_strict,
                rule_condition_note, settleable_sample, research_group_verdict,
                script_version, prob_engine_version, rule_engine_version, db_schema_version)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                match_key,
                data.get("p_init"), data.get("o_init"),
                data.get("home_prob_init"), data.get("draw_prob_init"), data.get("away_prob_init"),
                data.get("devig_fav_init", ""),
                int(data.get("n_1x2_init", 0)), int(data.get("n_ou25_init", 0)),
                json.dumps(data.get("m0_1x2", {}), ensure_ascii=False),
                json.dumps(data.get("m0_ou25", {}), ensure_ascii=False),
                data.get("m0_bookmakers", ""),
                data.get("crown_init_h"), data.get("crown_init_ahh"), data.get("crown_init_aha"),
                data.get("crown_init_t"), data.get("crown_init_over"), data.get("crown_init_under"),
                data.get("pin_init_h"), data.get("pin_init_ahh"), data.get("pin_init_aha"),
                data.get("pin_init_t"), data.get("pin_init_over"), data.get("pin_init_under"),
                data.get("b365_init_h"), data.get("b365_init_d"), data.get("b365_init_a"),
                data.get("b365_init_o25"), data.get("b365_init_u25"),
                data.get("b365_init_h_ah"), data.get("b365_init_ahh"), data.get("b365_init_aha"),
                1 if data.get("crown_init_ah_verified") else 0,
                1 if data.get("crown_init_ou_verified") else 0,
                1 if data.get("pin_init_ou_verified") else 0,
                1 if data.get("pin_init_ah_verified") else 0,
                data.get("source_sha256", ""), data.get("provider_quote_utc", ""),
                data.get("captured_utc", ""), data.get("model_version", MODEL_VERSION),
                "FROZEN",
                data.get("strict_rule_verdict", ""), data.get("track2_verdict", ""),
                data.get("verdict_cat", ""), 1 if data.get("usable_strict") else 0,
                data.get("rule_condition_note", ""), 1 if data.get("settleable_sample") else 0,
                data.get("research_group_verdict", ""),
                SCRIPT_VERSION, PROB_ENGINE_VERSION, RULE_ENGINE_VERSION, DB_SCHEMA_VERSION,
            ),
        )
        self.conn.execute("UPDATE prematch_snapshots SET lifecycle_state = 'FROZEN' WHERE match_key = ?", (match_key,))
        self.conn.commit()

    def has_t15_snapshot(self, match_key: str) -> bool:
        row = self.conn.execute("SELECT t15_captured_utc, t15_payload_json FROM prematch_snapshots WHERE match_key = ?", (match_key,)).fetchone()
        return bool(row and row[0] and row[1])

    def record_t15_closing_and_verify(
        self, match_key: str, t15_payload: Dict[str, Any], source_sha256: str,
        provider_quote_utc: str = "", checked_utc: Optional[datetime] = None,
    ) -> bool:
        now_u = checked_utc or datetime.now(timezone.utc)
        now_utc_s = now_u.strftime("%Y-%m-%dT%H:%M:%SZ")
        cur_row = self.conn.execute("SELECT t15_payload_json FROM prematch_snapshots WHERE match_key = ?", (match_key,)).fetchone()
        merged_t15: Dict[str, Any] = {}
        if cur_row and cur_row[0]:
            try:
                merged_t15 = json.loads(cur_row[0])
            except Exception:
                merged_t15 = {}
        for k, v in t15_payload.items():
            if v is not None and (k not in merged_t15 or k in ("t15_status", "t15_quote_age_min", "t15_captured_bj")):
                merged_t15[k] = v
        merged_t15["t15_captured_bj"] = now_u.astimezone(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
        p_json = json.dumps(merged_t15, ensure_ascii=False)
        q_sha = _quote_fingerprint(merged_t15)
        self.conn.execute("UPDATE prematch_snapshots SET t15_captured_utc = ?, t15_payload_json = ? WHERE match_key = ?", (now_utc_s, p_json, match_key))
        self.conn.execute(
            """INSERT OR IGNORE INTO prematch_odds_history
               (match_key, observed_utc, phase_tag, source_tag, source_sha256, quote_sha256, api_update_iso, is_odds_changed, payload_json)
               VALUES (?, ?, 'T15_OBS_CLOSING', 'T15固定观察临盘', ?, ?, ?, 1, ?)""",
            (match_key, now_utc_s, source_sha256, q_sha, provider_quote_utc, p_json),
        )
        self.conn.commit()
        verify = self.conn.execute("SELECT t15_captured_utc, t15_payload_json FROM prematch_snapshots WHERE match_key = ?", (match_key,)).fetchone()
        return bool(verify and verify[0] == now_utc_s and verify[1])

    def record_and_merge(
        self, match_key: str, payload: Dict[str, Any], source_sha256: str, provider_quote_utc: str = ""
    ) -> Tuple[Dict[str, Any], bool, bool]:
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        q_sha = _quote_fingerprint(payload)
        cur = self.conn.execute(
            """SELECT first_seen_utc, first_payload_json, latest_source_sha256, latest_quote_sha256,
                      t15_captured_utc, t15_payload_json, run_count, independent_snapshot_count, odds_change_count,
                      apifb_fixture_id, oddspapi_fixture_id
               FROM prematch_snapshots WHERE match_key = ?""",
            (match_key,),
        ).fetchone()

        if cur is None:
            p_json = json.dumps(payload, ensure_ascii=False)
            self.conn.execute(
                """INSERT INTO prematch_snapshots
                   (match_key, en_match, source_tag, apifb_fixture_id, oddspapi_fixture_id, first_seen_utc, first_source_sha256, first_quote_sha256,
                    first_payload_json, latest_seen_utc, latest_source_sha256, latest_quote_sha256,
                    latest_payload_json, run_count, independent_snapshot_count, odds_change_count)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 1, 0)""",
                (match_key, payload.get("en_match", ""), payload.get("source_tag", ""), payload.get("apifb_fixture_id", ""), payload.get("oddspapi_fixture_id", ""),
                 now_iso, source_sha256, q_sha, p_json, now_iso, source_sha256, q_sha, p_json),
            )
            self.conn.execute(
                """INSERT OR IGNORE INTO prematch_odds_history
                   (match_key, observed_utc, phase_tag, source_tag, source_sha256, quote_sha256, api_update_iso, is_odds_changed, payload_json)
                   VALUES (?, ?, 'OPEN_FIRST', ?, ?, ?, ?, 0, ?)""",
                (match_key, now_iso, payload.get("source_tag", ""), source_sha256, q_sha, provider_quote_utc, p_json),
            )
            self.conn.commit()
            merged = dict(payload)
            merged["odds_timing_label"] = f"首观({now_iso[5:16]}Z)·快照1·变赔0"
            merged["delta_home_str"] = "首观(0.00)"
            return merged, True, False

        first_seen_utc, first_json, prev_src_sha, prev_q_sha, t15_utc, t15_json, run_cnt, indep_cnt, chg_cnt, cur_apifb_id, cur_op_id = cur
        first_data = json.loads(first_json)
        is_new_indep = (q_sha != prev_q_sha) or (bool(prev_src_sha) and source_sha256 != prev_src_sha)
        is_changed = bool(prev_q_sha) and (q_sha != prev_q_sha)
        new_run_cnt = (run_cnt or 0) + 1
        new_indep_cnt = (indep_cnt or 1) + (1 if is_new_indep else 0)
        new_chg_cnt = (chg_cnt or 0) + (1 if is_changed else 0)
        new_apifb_id = str(payload.get("apifb_fixture_id") or cur_apifb_id or "")
        new_op_id = str(payload.get("oddspapi_fixture_id") or cur_op_id or "")

        p_json = json.dumps(payload, ensure_ascii=False)
        self.conn.execute(
            """UPDATE prematch_snapshots
               SET latest_seen_utc = ?, latest_source_sha256 = ?, latest_quote_sha256 = ?,
                   latest_payload_json = ?, run_count = ?, independent_snapshot_count = ?, odds_change_count = ?,
                   apifb_fixture_id = ?, oddspapi_fixture_id = ?
               WHERE match_key = ?""",
            (now_iso, source_sha256, q_sha, p_json, new_run_cnt, new_indep_cnt, new_chg_cnt, new_apifb_id, new_op_id, match_key),
        )
        if is_new_indep:
            self.conn.execute(
                """INSERT OR IGNORE INTO prematch_odds_history
                   (match_key, observed_utc, phase_tag, source_tag, source_sha256, quote_sha256, api_update_iso, is_odds_changed, payload_json)
                   VALUES (?, ?, 'UPDATE', ?, ?, ?, ?, ?, ?)""",
                (match_key, now_iso, payload.get("source_tag", ""), source_sha256, q_sha, provider_quote_utc, 1 if is_changed else 0, p_json),
            )
        self.conn.commit()

        merged = dict(first_data)
        for k, v in payload.items():
            if v is not None and k not in first_data:
                merged[k] = v
        if new_apifb_id:
            merged["apifb_fixture_id"] = new_apifb_id
        if new_op_id:
            merged["oddspapi_fixture_id"] = new_op_id
        if t15_json:
            merged.update({k: v for k, v in json.loads(t15_json).items() if v is not None})
        merged["odds_timing_label"] = f"首观({first_seen_utc[5:16]}Z)·快照{new_indep_cnt}·变赔{new_chg_cnt}{'·已锁T15' if t15_utc else ''}"
        h0 = _to_float(first_data.get("B365H"))
        h1 = _to_float(merged.get("B365CH") or payload.get("B365H"))
        if h0 is not None and h1 is not None:
            merged["delta_home_str"] = f"{h1 - h0:+.2f}"
        return merged, is_new_indep, is_changed

    def close(self) -> None:
        self.conn.close()


def merge_multi_source_atomic(cands: List[Dict[str, Any]]) -> Tuple[Dict[str, Any], Dict[str, Tuple[float, float, float]], Dict[str, Tuple[float, float]], str, str, Dict[str, bool]]:
    """
    [P0-6 & P0-8] 严格按完整报价组合并，且五大盘口核验标记绝对独立、绝不跨市场借用权限！
    """
    merged: Dict[str, Any] = {}
    taken_groups: Dict[str, Dict[str, Any]] = {}
    m0_1x2: Dict[str, Tuple[float, float, float]] = {}
    m0_ou25: Dict[str, Tuple[float, float]] = {}
    src_tags, fresh_tags, sha_parts = [], [], []
    provider_utc, dl_utc = "", ""

    verifs: Dict[str, bool] = {
        "crown_init_ah_verified": False,
        "crown_init_ou_verified": False,
        "crown_t15_ah_verified": False,
        "crown_t15_ou_verified": False,
        "pin_init_ou_verified": False,
        "pin_init_ah_verified": False,
    }
    verif_msgs: Dict[str, str] = {k: "无数据" for k in verifs}

    group_to_verif_key = {
        "CROWN_INIT_AH": "crown_init_ah_verified",
        "CROWN_INIT_OU": "crown_init_ou_verified",
        "CROWN_T15_AH": "crown_t15_ah_verified",
        "CROWN_T15_OU": "crown_t15_ou_verified",
        "PIN_INIT_MAIN_OU": "pin_init_ou_verified",
        "PIN_OPEN_MAIN_OU": "pin_init_ou_verified",
        "PIN_OPEN_AH": "pin_init_ah_verified",
        "PIN_INIT_AH": "pin_init_ah_verified",
    }

    for m in cands:
        meta = m.get("meta", {})
        st = meta.get("source_tag")
        if st and st not in src_tags: src_tags.append(st)
        fr = meta.get("cache_freshness")
        if fr and fr not in fresh_tags: fresh_tags.append(fr)
        src_sha = m.get("source_sha256") or m.get("file_sha256") or meta.get("file_sha256")
        if src_sha: sha_parts.append(str(src_sha))
        if m.get("provider_quote_utc") and not provider_utc: provider_utc = m["provider_quote_utc"]
        if m.get("downloaded_utc") and not dl_utc: dl_utc = m["downloaded_utc"]
        for mk in ("en_match", "apifb_fixture_id", "oddspapi_fixture_id", "odds_timing_label"):
            val_m = meta.get(mk) or m.get(mk)
            if val_m and not merged.get(mk):
                merged[mk] = val_m

        gv = m.get("group_verifications", {})
        for gname, gdict in m.get("groups", {}).items():
            if gname not in taken_groups and gdict:
                taken_groups[gname] = dict(gdict)
                merged.update(gdict)
                vkey = group_to_verif_key.get(gname)
                if vkey and vkey in gv:
                    ok, msg = gv[vkey]
                    verifs[vkey] = bool(ok)
                    verif_msgs[vkey] = msg

        for bm, tup in m.get("m0_1x2", {}).items():
            if bm not in m0_1x2: m0_1x2[bm] = tup
        for bm, tup in m.get("m0_ou25", {}).items():
            if bm not in m0_ou25: m0_ou25[bm] = tup

    merged["source_tag"] = " + ".join(src_tags)
    merged["cache_freshness"] = " / ".join(fresh_tags)
    merged["provider_quote_utc"] = provider_utc
    merged["downloaded_utc"] = dl_utc
    for vkey, msg in verif_msgs.items():
        merged[vkey] = msg
    return merged, m0_1x2, m0_ou25, _sha256_bytes("|".join(sorted(sha_parts)).encode("utf-8")), provider_utc, verifs


def compute_m0_and_strict_rules(
    payload: Dict[str, Any],
    m0_1x2: Dict[str, Tuple[float, float, float]],
    m0_ou25: Dict[str, Tuple[float, float]],
    verifs: Dict[str, bool],
    cross_round_blocks: Optional[Dict[str, bool]] = None,
) -> Tuple[bool, str]:
    """
    [P0-3/4/5/6] 四规则严格判定：
      - T1: n_1x2 >= 2 且 crown_init_ah_verified=True
      - M1严: n_ou >= 2 且 pin_init_ou_verified=True
      - G1/G2新: n_ou >= 2 且 crown_init_ah_verified=True 且 crown_init_ou_verified=True
    """
    n_1x2 = sum(1 for bm in M0_SIX_BOOKS if bm in m0_1x2)
    n_ou = sum(1 for bm in M0_SIX_BOOKS if bm in m0_ou25)

    def _grade(n: int) -> str:
        if n >= 6: return "A(6家全)"
        if n >= 2: return f"B({n}/6家)"
        if n == 1: return "C(仅1家代理)"
        return "D(0家缺失)"

    payload["m0_quality_grade"] = f"1X2:{_grade(n_1x2)} | OU:{_grade(n_ou)}"
    payload["prob_basis"] = f"M0(1X2:{n_1x2}/6, OU:{n_ou}/6)"
    payload["n_1x2_books"] = n_1x2
    payload["n_ou_books"] = n_ou

    p_val, fav_side = None, ""
    used_m0_books = [bm for bm in M0_SIX_BOOKS if bm in m0_1x2 or bm in m0_ou25]
    payload["M0_BOOKMAKERS"] = ",".join(used_m0_books)
    cr_blocks = cross_round_blocks or {}
    if n_1x2 >= 1:
        ph_list, pd_list, pa_list = [], [], []
        for bm in M0_SIX_BOOKS:
            if bm in m0_1x2:
                h, d, a = m0_1x2[bm]
                s = (1.0 / h) + (1.0 / d) + (1.0 / a)
                ph_list.append((1.0 / h) / s)
                pd_list.append((1.0 / d) / s)
                pa_list.append((1.0 / a) / s)
        mean_ph, mean_pd, mean_pa = sum(ph_list) / len(ph_list), sum(pd_list) / len(pd_list), sum(pa_list) / len(pa_list)
        p_val, fav_side = (mean_ph, "主队") if mean_ph >= mean_pa else (mean_pa, "客队")
        # [V4.4 Task 01/02] 规则判断与数据库保存全精度未舍入概率；Excel 仅在单元格显示层格式化为 0.00%
        payload["devig_P"], payload["devig_fav"] = p_val, fav_side
        payload["HOME_PROB_INIT"] = mean_ph
        payload["DRAW_PROB_INIT"] = mean_pd
        payload["AWAY_PROB_INIT"] = mean_pa

    o_val = None
    if n_ou >= 1:
        po_list = [(1.0 / m0_ou25[bm][0]) / ((1.0 / m0_ou25[bm][0]) + (1.0 / m0_ou25[bm][1])) for bm in M0_SIX_BOOKS if bm in m0_ou25]
        o_val = sum(po_list) / len(po_list)
        payload["devig_O25"] = o_val

    crown_h, crown_t, pin_t = _to_float(payload.get("CROWN_INIT_H")), _to_float(payload.get("CROWN_INIT_T")), _to_float(payload.get("PIN_MAIN_OU_LINE"))

    proxy_note = "—"
    if p_val is not None and 0.55 <= p_val < 0.65 and crown_h is not None and abs(abs(crown_h) - 0.5) < 1e-6 and ((fav_side == "主队" and crown_h < 0) or (fav_side == "客队" and crown_h > 0)):
        proxy_note = f"代理参考·T1({fav_side})"
    elif o_val is not None and o_val < 0.52 and pin_t is not None and pin_t >= 2.75 - 1e-9:
        proxy_note = f"代理参考·M1严(平博T={pin_t})"
    elif o_val is not None and o_val >= 0.68 and crown_h is not None and crown_t is not None and abs(crown_h) >= 0.75 - 1e-9 and (2.5 - 1e-9 <= crown_t <= 3.0 + 1e-9):
        proxy_note = "代理参考·G1"
    elif o_val is not None and o_val >= 0.65 and crown_h is not None and crown_t is not None and abs(crown_h) >= 1.0 - 1e-9 and (2.5 - 1e-9 <= crown_t <= 3.0 + 1e-9):
        proxy_note = "代理参考·G2新"
    payload["proxy_rule_note"] = proxy_note

    payload["rule_condition_note"] = "—"
    payload["settleable_sample"] = False

    if n_1x2 < 2:
        payload["strict_rule_verdict"] = f"待核(1X2仅{n_1x2}家，未达M0≥2家)"
        return False, ("PROXY_OBS" if n_1x2 == 1 else "PENDING")

    if 0.55 <= p_val < 0.65:
        if crown_h is None:
            payload["strict_rule_verdict"] = "T1待核(缺皇冠初让H)"
            return False, "PENDING"
        if abs(abs(crown_h) - 0.5) < 1e-6:
            same_direction = (fav_side == "主队" and crown_h < 0) or (fav_side == "客队" and crown_h > 0)
            if not same_direction:
                payload["strict_rule_verdict"] = f"T1待核(方向冲突: 强队={fav_side}, 皇冠初盘H={crown_h:+.2f})"
                return False, "PENDING"
            if cr_blocks.get("crown_init_ah"):
                payload["strict_rule_verdict"] = "T1待核(跨轮次初盘与M0概率不同步，禁止拼接)"
                return False, "PENDING"
            if not verifs.get("crown_init_ah_verified", False):
                payload["strict_rule_verdict"] = "T1待核(皇冠初让未核验)"
                return False, "PENDING"
            if not (_is_valid_price(payload.get("CROWN_INIT_AHH")) and _is_valid_price(payload.get("CROWN_INIT_AHA"))):
                payload["rule_condition_note"] = f"规则条件命中·T1({fav_side}让球)[缺双边水位，不可结算]"
                payload["strict_rule_verdict"] = "T1待核(缺皇冠初盘双边水位)"
                return False, "PENDING"
            payload["strict_rule_verdict"] = f"严格命中·T1({fav_side}让球)"
            payload["rule_condition_note"] = payload["strict_rule_verdict"]
            payload["settleable_sample"] = True
            return True, "STRICT_HIT"

    if n_ou < 2 or o_val is None:
        payload["strict_rule_verdict"] = f"O待核(大2.5仅{n_ou}家，未达M0≥2家)"
        return False, ("PROXY_OBS" if n_ou == 1 else "PENDING")

    if o_val < 0.52:
        if pin_t is None:
            payload["strict_rule_verdict"] = "M1严待核(缺平博初大小主盘T)"
            return False, "PENDING"
        if cr_blocks.get("pin_init_ou"):
            payload["strict_rule_verdict"] = "M1严待核(跨轮次平博初盘与M0概率不同步，禁止拼接)"
            return False, "PENDING"
        if not verifs.get("pin_init_ou_verified", False):
            payload["strict_rule_verdict"] = "M1严待核(平博初大小未证明为真实初盘)"
            return False, "PENDING"
        if pin_t >= 2.75 - 1e-9:
            if not (_is_valid_price(payload.get("PIN_MAIN_OU_OVER")) and _is_valid_price(payload.get("PIN_MAIN_OU_UNDER"))):
                payload["rule_condition_note"] = f"规则条件命中·M1严(平博T={pin_t})[缺双边水位，不可结算]"
                payload["strict_rule_verdict"] = "M1严待核(缺平博初大小双边水位)"
                return False, "PENDING"
            payload["strict_rule_verdict"] = f"严格命中·M1严(全场小球·平博T={pin_t})"
            payload["rule_condition_note"] = payload["strict_rule_verdict"]
            payload["settleable_sample"] = True
            return True, "STRICT_HIT"

    if o_val >= 0.68:
        if crown_h is None or crown_t is None:
            payload["strict_rule_verdict"] = "G1待核(缺皇冠初让H或初大小T)"
            return False, "PENDING"
        if cr_blocks.get("crown_init_ah") or cr_blocks.get("crown_init_ou"):
            payload["strict_rule_verdict"] = "G1待核(跨轮次初盘与M0概率不同步，禁止拼接)"
            return False, "PENDING"
        if not (verifs.get("crown_init_ah_verified", False) and verifs.get("crown_init_ou_verified", False)):
            payload["strict_rule_verdict"] = "G1待核(皇冠初让或初大小未独立核验)"
            return False, "PENDING"
        if abs(crown_h) >= 0.75 - 1e-9 and (2.5 - 1e-9 <= crown_t <= 3.0 + 1e-9):
            if not all(_is_valid_price(payload.get(k)) for k in ("CROWN_INIT_AHH", "CROWN_INIT_AHA", "CROWN_INIT_OVER", "CROWN_INIT_UNDER")):
                payload["rule_condition_note"] = f"规则条件命中·G1(H={crown_h}/T={crown_t})[缺双边水位，不可结算]"
                payload["strict_rule_verdict"] = "G1待核(缺皇冠初盘双边水位)"
                return False, "PENDING"
            payload["strict_rule_verdict"] = f"严格命中·G1(全场大球·皇冠H={crown_h}/T={crown_t})"
            payload["rule_condition_note"] = payload["strict_rule_verdict"]
            payload["settleable_sample"] = True
            return True, "STRICT_HIT"

    if o_val >= 0.65:
        if crown_h is None or crown_t is None:
            payload["strict_rule_verdict"] = "G2新待核(缺皇冠初让H或初大小T)"
            return False, "PENDING"
        if cr_blocks.get("crown_init_ah") or cr_blocks.get("crown_init_ou"):
            payload["strict_rule_verdict"] = "G2新待核(跨轮次初盘与M0概率不同步，禁止拼接)"
            return False, "PENDING"
        if not (verifs.get("crown_init_ah_verified", False) and verifs.get("crown_init_ou_verified", False)):
            payload["strict_rule_verdict"] = "G2新待核(皇冠初让或初大小未独立核验)"
            return False, "PENDING"
        if abs(crown_h) >= 1.0 - 1e-9 and (2.5 - 1e-9 <= crown_t <= 3.0 + 1e-9):
            if not all(_is_valid_price(payload.get(k)) for k in ("CROWN_INIT_AHH", "CROWN_INIT_AHA", "CROWN_INIT_OVER", "CROWN_INIT_UNDER")):
                payload["rule_condition_note"] = f"规则条件命中·G2新(H={crown_h}/T={crown_t})[缺双边水位，不可结算]"
                payload["strict_rule_verdict"] = "G2新待核(缺皇冠初盘双边水位)"
                return False, "PENDING"
            payload["strict_rule_verdict"] = f"严格命中·G2新(全场大球·皇冠H={crown_h}/T={crown_t})"
            payload["rule_condition_note"] = payload["strict_rule_verdict"]
            payload["settleable_sample"] = True
            return True, "STRICT_HIT"

    payload["strict_rule_verdict"] = "严格未触发"
    payload["rule_condition_note"] = "未触发"
    payload["settleable_sample"] = True
    return True, "STRICT_MISS"


def compute_track2_first_seen_rules(
    payload: Dict[str, Any],
    grades: Dict[str, str],
) -> str:
    """
    [V3.5 Track 2] 独立前瞻验证口径：仅允许 A 级真实初盘 或 B 级(14天连续监控首次可见盘 FIRST_SEEN) 参与，
    严格拦截 C 级(首次扫到即有盘，无法排除此前变盘) 与 D 级(缺时间证据)。
    """
    p_val = _to_float(payload.get("devig_P"))
    o_val = _to_float(payload.get("devig_O25"))
    fav_side = str(payload.get("devig_fav") or "")
    prob_basis = str(payload.get("prob_basis") or "")
    m1x2 = re.search(r"1X2:(\d+)/6", prob_basis)
    mou = re.search(r"OU:(\d+)/6", prob_basis)
    n_1x2 = int(m1x2.group(1)) if m1x2 else 0
    n_ou = int(mou.group(1)) if mou else 0

    crown_h = _to_float(payload.get("CROWN_INIT_H"))
    crown_t = _to_float(payload.get("CROWN_INIT_T"))
    pin_t = _to_float(payload.get("PIN_MAIN_OU_LINE"))

    g_crown_ah = grades.get("CROWN_AH", "D")
    g_crown_ou = grades.get("CROWN_OU", "D")
    g_pin_ou = grades.get("PIN_OU", "D")

    if n_1x2 < 2 or p_val is None:
        return f"Track2待核(1X2仅{n_1x2}家)"

    if 0.55 <= p_val < 0.65:
        if crown_h is None or g_crown_ah not in ("A", "B"):
            return f"Track2·T1待核(皇冠初让等级={g_crown_ah})"
        if abs(abs(crown_h) - 0.5) < 1e-6:
            if not ((fav_side == "主队" and crown_h < 0) or (fav_side == "客队" and crown_h > 0)):
                return f"Track2·T1待核(方向冲突: 强队={fav_side}, 皇冠H={crown_h:+.2f})"
            return f"Track2命中[{g_crown_ah}级]·T1({fav_side})"

    if n_ou < 2 or o_val is None:
        return f"Track2·O待核(大2.5仅{n_ou}家)"

    if o_val < 0.52:
        if pin_t is None or g_pin_ou not in ("A", "B"):
            return f"Track2·M1严待核(平博初大小等级={g_pin_ou})"
        if pin_t >= 2.75 - 1e-9:
            return f"Track2命中[{g_pin_ou}级]·M1严(平博T={pin_t})"

    if o_val >= 0.68:
        if crown_h is None or crown_t is None or g_crown_ah not in ("A", "B") or g_crown_ou not in ("A", "B"):
            return f"Track2·G1待核(皇冠等级AH={g_crown_ah}/OU={g_crown_ou})"
        if abs(crown_h) >= 0.75 - 1e-9 and (2.5 - 1e-9 <= crown_t <= 3.0 + 1e-9):
            return f"Track2命中[{g_crown_ah}/{g_crown_ou}级]·G1(H={crown_h}/T={crown_t})"

    if o_val >= 0.65:
        if crown_h is None or crown_t is None or g_crown_ah not in ("A", "B") or g_crown_ou not in ("A", "B"):
            return f"Track2·G2新待核(皇冠等级AH={g_crown_ah}/OU={g_crown_ou})"
        if abs(crown_h) >= 1.0 - 1e-9 and (2.5 - 1e-9 <= crown_t <= 3.0 + 1e-9):
            return f"Track2命中[{g_crown_ah}/{g_crown_ou}级]·G2新(H={crown_h}/T={crown_t})"

    return "Track2未触发"


def compute_research_group_rules(
    payload: Dict[str, Any],
    verifs: Dict[str, bool],
    cross_round_blocks: Optional[Dict[str, bool]] = None,
) -> Dict[str, Any]:
    """
    [V4.3 Task 06/07] 独立研究组模块（G3 强队深盘大球 / P2 平博浅盘让球），
    强制执行 1X2 M0 >= 2 家公司最低门槛与跨轮证据一致性检查，严格与原四规则隔离。
    """
    cr_blocks = cross_round_blocks or {}
    p_val = _to_float(payload.get("devig_P"))
    o_val = _to_float(payload.get("devig_O25"))
    fav_side = str(payload.get("devig_fav") or "")
    crown_h = _to_float(payload.get("CROWN_INIT_H"))
    crown_t = _to_float(payload.get("CROWN_INIT_T"))
    pin_ah = _to_float(payload.get("PIN_OPEN_AH"))

    raw_n1x2 = payload.get("n_1x2_books")
    if raw_n1x2 is not None and str(raw_n1x2).strip() != "":
        n_1x2 = int(raw_n1x2)
    else:
        prob_basis = str(payload.get("prob_basis") or "")
        m_1x2 = re.search(r"1X2:(\d+)/6", prob_basis)
        n_1x2 = int(m_1x2.group(1)) if m_1x2 else 0
    if n_1x2 >= 6:
        prob_grade = "A"
    elif n_1x2 >= 4:
        prob_grade = "B"
    elif n_1x2 >= 2:
        prob_grade = "C"
    elif n_1x2 == 1:
        prob_grade = "D"
    else:
        prob_grade = "E"
    payload["prob_evidence_grade"] = prob_grade

    g3_res = "G3未触发"
    if p_val is not None and p_val >= 0.70 - 1e-9 and crown_h is not None and crown_t is not None:
        same_dir_c = (fav_side == "主队" and crown_h < 0) or (fav_side == "客队" and crown_h > 0)
        if abs(crown_h) >= 1.0 - 1e-9 and abs(crown_t - 2.75) < 1e-6:
            if n_1x2 < 2:
                g3_res = f"G3待核(1X2仅{n_1x2}家，未达M0≥2家)"
            elif not same_dir_c:
                g3_res = f"G3待核(方向冲突: 强队={fav_side}, H={crown_h:+.2f})"
            elif cr_blocks.get("crown_init_ah") or cr_blocks.get("crown_init_ou"):
                g3_res = "G3待核(跨轮次皇冠初盘与M0概率不同步，禁止拼接)"
            elif not (verifs.get("crown_init_ah_verified") and verifs.get("crown_init_ou_verified")):
                g3_res = "G3条件观察(缺皇冠核验)"
            elif not all(_is_valid_price(payload.get(k)) for k in ("CROWN_INIT_AHH", "CROWN_INIT_AHA", "CROWN_INIT_OVER", "CROWN_INIT_UNDER")):
                g3_res = "G3条件观察(缺双边水位)"
            else:
                g3_res = f"G3命中(P={p_val:.1%}, H={crown_h:+.2f}, T=2.75)"

    p2_res = "P2未触发"
    if p_val is not None and p_val >= 0.55 - 1e-9 and pin_ah is not None:
        if any(abs(abs(pin_ah) - step) < 1e-6 for step in (0.25, 0.50, 0.75)):
            same_dir_p = (fav_side == "主队" and pin_ah < 0) or (fav_side == "客队" and pin_ah > 0)
            if n_1x2 < 2:
                p2_res = f"P2待核(1X2仅{n_1x2}家，未达M0≥2家)"
            elif not same_dir_p:
                p2_res = f"P2待核(方向冲突: 强队={fav_side}, PIN_H={pin_ah:+.2f})"
            elif cr_blocks.get("pin_init_ah"):
                p2_res = "P2待核(跨轮次平博初让与M0概率不同步，禁止拼接)"
            elif not verifs.get("pin_init_ah_verified", False):
                p2_res = "P2待核(平博初让未证明为真实初盘)"
            elif not (_is_valid_price(payload.get("PIN_OPEN_AHH")) and _is_valid_price(payload.get("PIN_OPEN_AHA"))):
                p2_res = "P2条件观察(缺平博双边水位)"
            else:
                p2_res = f"P2命中({fav_side}·PIN_H={pin_ah:+.2f})"

    g3_usable = (
        p_val is not None
        and n_1x2 >= 2
        and not (cr_blocks.get("crown_init_ah") or cr_blocks.get("crown_init_ou"))
        and verifs.get("crown_init_ah_verified", False)
        and verifs.get("crown_init_ou_verified", False)
        and crown_h is not None and crown_t is not None
        and all(_is_valid_price(payload.get(k)) for k in ("CROWN_INIT_AHH", "CROWN_INIT_AHA", "CROWN_INIT_OVER", "CROWN_INIT_UNDER"))
        and "待核" not in g3_res and "观察" not in g3_res
    )
    p2_usable = (
        p_val is not None
        and n_1x2 >= 2
        and not cr_blocks.get("pin_init_ah")
        and verifs.get("pin_init_ah_verified", False)
        and pin_ah is not None
        and _is_valid_price(payload.get("PIN_OPEN_AHH")) and _is_valid_price(payload.get("PIN_OPEN_AHA"))
        and "待核" not in p2_res and "观察" not in p2_res
    )
    hits = [x for x in (g3_res, p2_res) if "未触发" not in x]
    combined = " | ".join(hits) if hits else "研究组未触发"
    payload["research_group_verdict"] = combined
    return {
        "p_val": p_val, "o_val": o_val, "crown_h": crown_h, "crown_t": crown_t,
        "pin_ah": pin_ah, "g3_verdict": g3_res, "p2_verdict": p2_res, "combined_verdict": combined,
        "g3_usable": g3_usable, "p2_usable": p2_usable,
        "n_1x2_books": n_1x2, "prob_grade": prob_grade,
    }


TARGET_T15_KEYS = {
    "Bet365:1X2", "Bet365:OU25", "Bet365:AH",
    "Pinnacle:CLOSE_OU", "Pinnacle:CLOSE_AH",
    "Crown:T15_AH", "Crown:T15_OU",
}

_GROUP_TO_BM_MK: Dict[str, Tuple[str, str]] = {
    "B365_1X2": ("Bet365", "1X2"), "B365_OPEN_1X2": ("Bet365", "1X2"), "B365_CLOSE_1X2": ("Bet365", "1X2"), "B365_T15_1X2": ("Bet365", "1X2"),
    "B365_OU25": ("Bet365", "OU25"), "B365_OPEN_OU25": ("Bet365", "OU25"), "B365_CLOSE_OU25": ("Bet365", "OU25"), "B365_T15_OU25": ("Bet365", "OU25"),
    "B365_AH": ("Bet365", "AH"), "B365_OPEN_AH": ("Bet365", "AH"), "B365_CLOSE_AH": ("Bet365", "AH"), "B365_T15_AH": ("Bet365", "AH"),
    "CROWN_T15_AH": ("Crown", "T15_AH"), "CROWN_T15_OU": ("Crown", "T15_OU"),
    "PIN_CLOSE_MAIN_OU": ("Pinnacle", "CLOSE_OU"), "PIN_T15_MAIN_OU": ("Pinnacle", "CLOSE_OU"),
    "PIN_CLOSE_AH": ("Pinnacle", "CLOSE_AH"), "PIN_T15_AH": ("Pinnacle", "CLOSE_AH"),
}

_T15_SRC_DST_MAP = [
    ("B365H", "B365CH"), ("B365D", "B365CD"), ("B365A", "B365CA"),
    ("B365CH", "B365CH"), ("B365CD", "B365CD"), ("B365CA", "B365CA"),
    ("B365>2.5", "B365C>2.5"), ("B365<2.5", "B365C<2.5"),
    ("B365C>2.5", "B365C>2.5"), ("B365C<2.5", "B365C<2.5"),
    ("AHh", "AHCh"), ("B365AHH", "B365CAHH"), ("B365AHA", "B365CAHA"),
    ("AHCh", "AHCh"), ("B365CAHH", "B365CAHH"), ("B365CAHA", "B365CAHA"),
    ("CROWN_T15_H", "CROWN_T15_H"), ("CROWN_T15_AHH", "CROWN_T15_AHH"), ("CROWN_T15_AHA", "CROWN_T15_AHA"),
    ("CROWN_T15_T", "CROWN_T15_T"), ("CROWN_T15_OVER", "CROWN_T15_OVER"), ("CROWN_T15_UNDER", "CROWN_T15_UNDER"),
    ("PIN_CLOSE_OU_LINE", "PIN_CLOSE_OU_LINE"), ("PIN_CLOSE_OU_OVER", "PIN_CLOSE_OU_OVER"), ("PIN_CLOSE_OU_UNDER", "PIN_CLOSE_OU_UNDER"),
    ("PIN_CLOSE_AH", "PIN_CLOSE_AH"), ("PIN_CLOSE_AHH", "PIN_CLOSE_AHH"), ("PIN_CLOSE_AHA", "PIN_CLOSE_AHA"),
]


def _validate_t15_market_completeness(
    mk_n: str, lv_n: Optional[float], oh_n: Optional[float], oa_n: Optional[float], od_n: Optional[float]
) -> Tuple[bool, str]:
    """[V4.3 Task 04] 临盘盘口完整性硬校验：缺任一必要盘口或赔率均不得锁定。"""
    if mk_n == "1X2":
        if not (_is_valid_odd(oh_n) and _is_valid_odd(od_n) and _is_valid_odd(oa_n)):
            return False, "胜平负需主/平/客三项有效赔率"
    elif mk_n == "OU25":
        if not (_is_valid_odd(oh_n) and _is_valid_odd(oa_n)):
            return False, "大小2.5需大/小双边有效赔率"
    elif mk_n in ("AH", "CLOSE_AH", "T15_AH"):
        if lv_n is None or not (_is_valid_price(oh_n) and _is_valid_price(oa_n)):
            return False, "亚洲让球需盘位与主/客双边水位"
    elif mk_n in ("OU", "CLOSE_OU", "T15_OU"):
        if lv_n is None or not (_is_valid_price(oh_n) and _is_valid_price(oa_n)):
            return False, "大小球需盘位与大/小双边水位"
    return True, ""


def _t15_quotes_differ(a: Tuple[Optional[float], Optional[float], Optional[float], Optional[float]],
                       b: Tuple[Optional[float], Optional[float], Optional[float], Optional[float]]) -> bool:
    for va, vb in zip(a, b):
        if (va is None) != (vb is None):
            return True
        if va is not None and vb is not None and abs(va - vb) > 1e-4:
            return True
    return False


def process_t15_incremental_markets(
    ledger: PrematchSnapshotLedger,
    mkey: str,
    kickoff_bj: datetime,
    now_utc: datetime,
    max_t15_quote_age_min: float,
    t15_source_cands: List[Dict[str, Any]],
    checked_utc_iso: str,
    fallback_sha: str = "",
    fallback_prov_utc: str = "",
    fallback_dl_utc: str = "",
    payload: Optional[Dict[str, Any]] = None,
    verifs: Optional[Dict[str, bool]] = None,
) -> Tuple[bool, Optional[float], str]:
    """[V4.3 Task 03/04/05/08/09] 按 (公司, 玩法) 独立时间核验、完整性校验、同轮冲突隔离与增量锁定。"""
    locked_t15 = ledger.get_locked_t15_markets(mkey)
    t15_pl: Dict[str, Any] = {}
    t15_sha = fallback_sha
    t15_prov_utc = fallback_prov_utc
    t15_dl_utc = fallback_dl_utc
    passed_ages: List[float] = []
    rejected_msgs: List[str] = []
    valid_by_market: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)

    for mc in t15_source_cands:
        # [Task 03] 禁止用检查时间 checked_utc_iso 替代缺失的下载时间
        mc_dl = str(mc.get("downloaded_utc") or mc.get("meta", {}).get("downloaded_utc") or "")
        mc_sha = str(mc.get("source_sha256") or mc.get("file_sha256") or "")
        mc_src_tag = str(mc.get("meta", {}).get("source_tag") or mc.get("kind") or "")
        mc_gran = str(mc.get("time_granularity") or mc.get("meta", {}).get("time_granularity") or (
            "PROVIDER_SNAPSHOT" if "apifb" in str(mc.get("kind") or "").lower() else "BOOKMAKER_QUOTE"
        ))
        g_ts_map = mc.get("group_quote_utc") or {}
        g_max_ts_map = mc.get("group_quote_max_utc") or {}
        default_prov = str(mc.get("provider_quote_utc") or mc.get("meta", {}).get("provider_quote_utc") or "")
        for gname, gdict in (mc.get("groups") or {}).items():
            if not gdict:
                continue
            bm_mk = _GROUP_TO_BM_MK.get(gname)
            if bm_mk is None:
                continue
            bm_n, mk_n = bm_mk
            lock_key = f"{bm_n}:{mk_n}"
            if lock_key in locked_t15:
                continue  # 已锁定盘口保持不变，绝不覆盖
            # [Task 05] 逐公司/逐盘口安全提取时间戳，缺失时返回空串交由核验拒绝，避免 KeyError
            g_prov = str(g_ts_map.get(gname) or "") if g_ts_map else default_prov
            lv_n = _to_float(
                gdict.get("AHCh") if gdict.get("AHCh") is not None else
                gdict.get("AHh") if gdict.get("AHh") is not None else
                gdict.get("CROWN_T15_H") if gdict.get("CROWN_T15_H") is not None else
                gdict.get("CROWN_T15_T") if gdict.get("CROWN_T15_T") is not None else
                gdict.get("PIN_CLOSE_OU_LINE") if gdict.get("PIN_CLOSE_OU_LINE") is not None else
                gdict.get("PIN_CLOSE_AH") if gdict.get("PIN_CLOSE_AH") is not None else
                (2.5 if mk_n == "OU25" else None)
            )
            oh_n = _to_float(gdict.get("B365CH") or gdict.get("B365H") or gdict.get("B365C>2.5") or gdict.get("B365>2.5") or gdict.get("B365CAHH") or gdict.get("B365AHH") or gdict.get("CROWN_T15_AHH") or gdict.get("CROWN_T15_OVER") or gdict.get("PIN_CLOSE_OU_OVER") or gdict.get("PIN_CLOSE_AHH"))
            oa_n = _to_float(gdict.get("B365CA") or gdict.get("B365A") or gdict.get("B365C<2.5") or gdict.get("B365<2.5") or gdict.get("B365CAHA") or gdict.get("B365AHA") or gdict.get("CROWN_T15_AHA") or gdict.get("CROWN_T15_UNDER") or gdict.get("PIN_CLOSE_OU_UNDER") or gdict.get("PIN_CLOSE_AHA"))
            od_n = _to_float(gdict.get("B365CD") or gdict.get("B365D"))

            g_prov_max = str(g_max_ts_map.get(gname) or "") if g_max_ts_map else ""
            g_ok, g_age, g_msg = validate_t15_temporal_integrity(
                provider_quote_utc=g_prov,
                downloaded_utc=mc_dl,
                checked_utc=now_utc,
                kickoff_bj=kickoff_bj,
                max_age_min=max_t15_quote_age_min,
                provider_quote_max_utc=g_prov_max,
            )
            if g_ok:
                comp_ok, comp_msg = _validate_t15_market_completeness(mk_n, lv_n, oh_n, oa_n, od_n)
                if not comp_ok:
                    g_ok = False
                    g_msg = f"拒绝T15(盘口赔率不完整: {comp_msg})"

            if not g_ok:
                ledger.record_t15_market_evidence(
                    mkey, bm_n, mk_n, lv_n, oh_n, oa_n, od_n,
                    g_prov, mc_dl, mc_sha, g_age, False, g_msg, checked_utc=now_utc, time_granularity=mc_gran,
                )
                rejected_msgs.append(f"{bm_n}.{mk_n}:{g_msg}")
                continue

            valid_by_market[(bm_n, mk_n)].append({
                "gdict": gdict, "lv": lv_n, "oh": oh_n, "oa": oa_n, "od": od_n,
                "g_prov": g_prov, "mc_dl": mc_dl, "mc_sha": mc_sha, "g_age": g_age,
                "src_tag": mc_src_tag, "gran": mc_gran,
            })

    # [Task 08] 同轮同公司同市场多来源报价冲突隔离
    for (bm_n, mk_n), cand_list in valid_by_market.items():
        base_q = (cand_list[0]["lv"], cand_list[0]["oh"], cand_list[0]["oa"], cand_list[0]["od"])
        has_conflict = any(
            _t15_quotes_differ(base_q, (c["lv"], c["oh"], c["oa"], c["od"]))
            for c in cand_list[1:]
        )
        if has_conflict:
            c_msg = "拒绝T15(同轮多来源报价冲突，已隔离待核)"
            quotes_summary = [
                {"source": c["src_tag"], "line": c["lv"], "home_or_over": c["oh"], "away_or_under": c["oa"], "draw": c["od"], "quote_utc": c["g_prov"]}
                for c in cand_list
            ]
            ledger.record_t15_conflict(mkey, bm_n, mk_n, c_msg, quotes_summary, checked_utc=now_utc)
            ledger.record_t15_market_evidence(
                mkey, bm_n, mk_n, None, None, None, None,
                cand_list[0]["g_prov"], cand_list[0]["mc_dl"], cand_list[0]["mc_sha"],
                cand_list[0]["g_age"], False, c_msg, checked_utc=now_utc, time_granularity=cand_list[0]["gran"],
            )
            rejected_msgs.append(f"{bm_n}.{mk_n}:{c_msg}")
            continue

        chosen = cand_list[0]
        ledger.record_t15_market_evidence(
            mkey, bm_n, mk_n, chosen["lv"], chosen["oh"], chosen["oa"], chosen["od"],
            chosen["g_prov"], chosen["mc_dl"], chosen["mc_sha"],
            chosen["g_age"], True, "", checked_utc=now_utc, time_granularity=chosen["gran"],
        )
        if chosen["g_age"] is not None:
            passed_ages.append(chosen["g_age"])
        for sk, dk in _T15_SRC_DST_MAP:
            if sk in chosen["gdict"] and chosen["gdict"][sk] is not None:
                t15_pl[dk] = chosen["gdict"][sk]
        t15_sha = chosen["mc_sha"] or t15_sha
        t15_prov_utc = chosen["g_prov"]
        t15_dl_utc = chosen["mc_dl"]

    if payload is not None and verifs is not None:
        if "CROWN_T15_H" not in t15_pl and "Crown:T15_AH" not in locked_t15:
            verifs["crown_t15_ah_verified"] = False
            payload.pop("CROWN_T15_H", None); payload.pop("CROWN_T15_AHH", None); payload.pop("CROWN_T15_AHA", None)
        if "CROWN_T15_T" not in t15_pl and "Crown:T15_OU" not in locked_t15:
            verifs["crown_t15_ou_verified"] = False
            payload.pop("CROWN_T15_T", None); payload.pop("CROWN_T15_OVER", None); payload.pop("CROWN_T15_UNDER", None)

    age_m = max(passed_ages) if passed_ages else None
    if payload is not None and age_m is not None:
        payload["t15_quote_age_min"] = age_m

    if t15_pl:
        t15_msg = "T15固定观察已锁(逐盘口独立时间核验)" + (f" [部分盘口超龄拒收: {'; '.join(rejected_msgs)}]" if rejected_msgs else "")
        t15_pl["t15_quote_age_min"] = age_m
        t15_pl["t15_status"] = t15_msg
        verified = ledger.record_t15_closing_and_verify(
            mkey, t15_pl, source_sha256=t15_sha, provider_quote_utc=t15_prov_utc, checked_utc=now_utc
        )
        if verified:
            if payload is not None:
                payload.update(t15_pl)
            return True, age_m, t15_msg
        if payload is not None:
            payload["t15_status"] = "T15回读失败"
        return False, age_m, "T15回读失败"

    fail_msg = rejected_msgs[0] if rejected_msgs else "拒绝T15(无新鲜实时报价)"
    if payload is not None:
        payload["t15_status"] = fail_msg
    return False, age_m, fail_msg


def detect_target_sheet(wb: openpyxl.Workbook) -> Tuple[Any, int, int, int, Optional[int], Optional[int]]:
    preferred = ["全部比赛", "赛前对照"] + wb.sheetnames
    for name in preferred:
        if name not in wb.sheetnames:
            continue
        ws = wb[name]
        for hdr_r in range(1, min(6, ws.max_row + 1)):
            vals = [str(ws.cell(hdr_r, c).value or "").strip() for c in range(1, ws.max_column + 1)]
            dt_col = next((i + 1 for i, v in enumerate(vals) if "时间" in v), None)
            match_col = next((i + 1 for i, v in enumerate(vals) if "对阵" in v and "英文" not in v), None)
            if dt_col and match_col:
                score_col = next((i + 1 for i, v in enumerate(vals) if "比分" in v), None)
                league_col = next((i + 1 for i, v in enumerate(vals) if "赛事" in v or "联赛" in v), None)
                return ws, hdr_r, dt_col, match_col, score_col, league_col
    raise ValueError("未在 Excel 中找到包含「时间」与「对阵」列的工作表。")


def classify_phase(bj_dt: Optional[datetime], score: Optional[str], now_bj: datetime) -> str:
    if score:
        return "已完赛"
    if not bj_dt:
        return "未知"
    diff_min = (bj_dt - now_bj).total_seconds() / 60.0
    if diff_min > 0:
        return "未开赛"
    return "进行中" if diff_min >= -130 else "已完赛"


def run_pipeline(
    input_path: Path,
    output_path: Path,
    cache_dir: Path,
    team_map_path: Path,
    snapshot_db_path: Path,
    prematch_ttl_hours: float = 2.0,
    history_ttl_hours: float = 24.0,
    force_refresh: bool = False,
    time_tolerance_hours: float = 12.0,
    api_football_key: Optional[str] = None,
    oddspapi_key: Optional[str] = None,
    odds_api_io_key: Optional[str] = None,
    max_daily_requests: int = 7000,
    crown_csv_path: Optional[Path] = None,
    oddsportal_json_path: Optional[Path] = None,
    t_minus_min: float = 15.0,
    t_window_half_min: float = 5.0,
    max_t15_quote_age_min: float = 30.0,
    min_opening_lead_hours: float = 12.0,
    now_bj_override: Optional[datetime] = None,
) -> Tuple[int, Dict[str, Any]]:
    wb = openpyxl.load_workbook(input_path)
    ws, hdr_row, dt_col, match_col, score_col, league_col = detect_target_sheet(wb)
    now_bj = now_bj_override or datetime.now(BJ_TZ).replace(tzinfo=None)
    now_utc = now_bj.replace(tzinfo=BJ_TZ).astimezone(timezone.utc)
    checked_utc_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

    xl_rows, dates = [], []
    phase_counts = Counter()
    for r in range(hdr_row + 1, ws.max_row + 1):
        dt_raw = str(ws.cell(r, dt_col).value or "").strip()
        match_raw = str(ws.cell(r, match_col).value or "").strip()
        score_raw = str(ws.cell(r, score_col).value or "").strip() if score_col else ""
        league_raw = str(ws.cell(r, league_col).value or "").strip() if league_col else ""
        if "VS" not in match_raw.upper():
            continue
        parts = re.split(r"\s+VS\s+", match_raw, maxsplit=1, flags=re.IGNORECASE)
        if len(parts) != 2:
            continue
        ch_h, ch_a = parts[0].strip(), parts[1].strip()
        bj_dt = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M"):
            try:
                bj_dt = datetime.strptime(dt_raw[:19], fmt)
                break
            except ValueError:
                continue
        score = re.sub(r"\s+", "", score_raw) if re.match(r"^\d+\s*-\s*\d+$", score_raw) else None
        phase = classify_phase(bj_dt, score, now_bj)
        phase_counts[phase] += 1
        if bj_dt:
            dates.append(bj_dt)
        xl_rows.append({
            "row_idx": r, "bj_dt": bj_dt, "bj_key": bj_dt.strftime("%Y-%m-%d %H:%M") if bj_dt else None,
            "ch_h": ch_h, "ch_a": ch_a, "ch_h_clean": clean_cn_team(ch_h), "ch_a_clean": clean_cn_team(ch_a),
            "score": score, "league": league_raw, "phase": phase,
        })

    if not xl_rows or not dates:
        print("[ERROR] 采集失败：输入表中未解析到有效比赛记录。", file=sys.stderr)
        return 2, {"status": "FAILED_NO_INPUT"}

    ledger = PrematchSnapshotLedger(snapshot_db_path)
    quota = PersistentAPIQuotaGuard(ledger.conn, max_daily_requests=max_daily_requests)

    min_d, max_d = min(dates) - timedelta(days=2), max(dates) + timedelta(days=2)
    need_prematch = phase_counts["未开赛"] > 0 or phase_counts["进行中"] > 0
    need_history = phase_counts["已完赛"] > 0

    all_records: List[Dict[str, Any]] = []
    source_health: Dict[str, Any] = {}
    fresh_downloads = 0
    if need_prematch:
        pm_metas, dl_pm = download_prematch_files(cache_dir, ttl_hours=prematch_ttl_hours, force=force_refresh)
        fresh_downloads += dl_pm
        all_records.extend(parse_fd_csv_files(pm_metas, min_date=min_d, max_date=max_d))
        if api_football_key:
            pm_dates = sorted({x["bj_dt"].strftime("%Y-%m-%d") for x in xl_rows if x["phase"] == "未开赛" and x["bj_dt"]})
            ext_dates = set(pm_dates) | {(datetime.strptime(ds, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d") for ds in pm_dates}
            all_records.extend(fetch_apifootball_prematch(api_football_key, sorted(ext_dates), quota=quota, min_opening_lead_hours=min_opening_lead_hours, health_out=source_health))

    if need_history:
        hist_metas, dl_h = download_history_files(cache_dir, season_code="2627", ttl_hours=history_ttl_hours, force=force_refresh)
        fresh_downloads += dl_h
        all_records.extend(parse_fd_csv_files(hist_metas, min_date=min_d, max_date=max_d))

    all_records.extend(load_manual_crown_csv(crown_csv_path, now_utc=now_utc, min_opening_lead_hours=min_opening_lead_hours))
    all_records.extend(load_oddsportal_json(oddsportal_json_path, now_utc=now_utc))

    # 若配置了 OddsPapi Key，先建队名映射再精准按匹配赛程拉取（节省免费额度）
    pre_map = bootstrap_team_mapping(xl_rows, all_records, load_team_map(team_map_path))
    if oddspapi_key and need_prematch:
        all_records.extend(fetch_oddspapi_prematch(oddspapi_key, xl_rows, pre_map, cache_dir, min_d, max_d, time_tolerance_hours=time_tolerance_hours, min_opening_lead_hours=min_opening_lead_hours, health_out=source_health))
    if odds_api_io_key and need_prematch:
        all_records.extend(fetch_oddsapi_io_crown_prematch(odds_api_io_key, xl_rows, pre_map, time_tolerance_hours=time_tolerance_hours, min_opening_lead_hours=min_opening_lead_hours))

    if not all_records:
        ledger.close()
        print("[ERROR] 采集失败：外部数据源返回 0 条记录！", file=sys.stderr)
        return 2, {"status": "FAILED_ZERO_EXTERNAL"}

    existing_map = load_team_map(team_map_path)
    cn_to_en = bootstrap_team_mapping(xl_rows, all_records, existing_map)
    if len(cn_to_en) > len(existing_map) or not team_map_path.exists():
        save_team_map(team_map_path, cn_to_en)

    rec_by_pair: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    for m in all_records:
        rec_by_pair[(m["home"].lower(), m["away"].lower())].append(m)

    header_fill_b365 = PatternFill("solid", fgColor="1E3A5F")
    header_fill_pin = PatternFill("solid", fgColor="3B2F63")
    header_fill_crown = PatternFill("solid", fgColor="7B3F00")
    header_fill_meta = PatternFill("solid", fgColor="263238")
    header_fill_calc = PatternFill("solid", fgColor="1B5E20")
    header_font = Font(name="Microsoft YaHei", size=10, bold=True, color="FFFFFF")
    cell_font = Font(name="Microsoft YaHei", size=10)

    def _write_headers(target_ws, header_r: int, start_c: int) -> None:
        for idx, (title, _) in enumerate(APPEND_COLUMNS):
            col = start_c + idx
            cell = target_ws.cell(header_r, col, title)
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            if title.startswith("B365"): cell.fill = header_fill_b365
            elif title.startswith("PIN") or title.startswith("平博"): cell.fill = header_fill_pin
            elif title.startswith("皇冠"): cell.fill = header_fill_crown
            elif title.startswith(("去水", "M0", "严格", "代理", "首次→")): cell.fill = header_fill_calc
            else: cell.fill = header_fill_meta
            target_ws.column_dimensions[get_column_letter(col)].width = 22 if idx in (1, 3, 8, len(APPEND_COLUMNS) - 2, len(APPEND_COLUMNS) - 1) else 13

    start_col = ws.max_column + 1
    _write_headers(ws, hdr_row, start_col)

    metrics = {
        "input_fixtures": len(xl_rows), "external_records": len(all_records), "fresh_downloads": fresh_downloads,
        "matched_fixtures": 0, "valid_any_odds": 0, "valid_1x2": 0, "valid_ou25": 0, "valid_ah": 0,
        "valid_pinnacle": 0, "valid_crown": 0, "usable_strict_rules": 0,
        "strict_hits": 0, "proxy_observations": 0, "pending_count": 0,
        "new_independent_snapshots": 0, "odds_changes_detected": 0,
        "t15_triggered": 0, "t15_rejected": 0, "score_conflicts": 0, "stale_cache_matches": 0,
    }
    unmatched_audit = []
    score_conflict_audit = []
    tol_sec = time_tolerance_hours * 3600.0
    t15_lo, t15_hi = t_minus_min - t_window_half_min, t_minus_min + t_window_half_min

    lc_col_idx = next((start_col + i for i, (_, k) in enumerate(APPEND_COLUMNS) if k == "lifecycle_state"), None)
    for x in xl_rows:
        is_row_expired = bool((x["bj_dt"] and now_bj >= x["bj_dt"]) or x["phase"] != "未开赛")
        reg_key_unm = f"UNMATCHED|{x['bj_key'] or 'NO_DT'}|{x['ch_h_clean']}|{x['ch_a_clean']}"
        en_h, en_a = cn_to_en.get(x["ch_h_clean"]), cn_to_en.get(x["ch_a_clean"])
        if not en_h or not en_a:
            ledger.ensure_registered(reg_key_unm, en_match="", kickoff_bj=x["bj_key"] or "", initial_state=("EXPIRED" if is_row_expired else "REGISTERED"), checked_utc=now_utc)
            ledger.register_fixture_scan(reg_key_unm, x["bj_key"] or "", has_odds_now=False, checked_utc=now_utc)
            unmatched_audit.append({"bj_key": x["bj_key"] or "", "league": x["league"], "match": f"{x['ch_h']} VS {x['ch_a']}", "phase": x["phase"], "reason": "缺队名映射或不在免费源范围（建议启用 --api-football-key）"})
            ws.cell(x["row_idx"], start_col, x["phase"]).font = cell_font
            if lc_col_idx:
                ws.cell(x["row_idx"], lc_col_idx, "EXPIRED" if is_row_expired else "REGISTERED").font = cell_font
            continue

        # [P0-8] 分离时间匹配候选与比分冲突候选，绝不静默丢弃比分冲突比赛！
        time_cands = []
        for m in rec_by_pair.get((en_h.lower(), en_a.lower()), []):
            if x["bj_dt"] and m["bj_dt"] and abs((m["bj_dt"] - x["bj_dt"]).total_seconds()) > tol_sec:
                continue
            time_cands.append(m)

        cands = []
        for m in time_cands:
            if x["score"] and m["score"] and x["score"] != m["score"]:
                score_conflict_audit.append({
                    "bj_key": x["bj_key"] or "", "league": x["league"],
                    "match": f"{x['ch_h']} VS {x['ch_a']}", "en_match": f"{en_h} vs {en_a}",
                    "excel_score": x["score"], "ext_score": m["score"], "source": m["meta"]["source_tag"],
                })
                metrics["score_conflicts"] += 1
                continue
            cands.append(m)

        if not cands:
            ledger.ensure_registered(reg_key_unm, en_match=f"{en_h} vs {en_a}", kickoff_bj=x["bj_key"] or "", initial_state=("EXPIRED" if is_row_expired else "REGISTERED"), checked_utc=now_utc)
            ledger.register_fixture_scan(reg_key_unm, x["bj_key"] or "", has_odds_now=False, checked_utc=now_utc)
            reason = f"比分冲突({len(time_cands)}条外部记录与Excel比分不一致，已记入比分冲突审计表)" if time_cands else f"已映射 ({en_h} vs {en_a})，±{time_tolerance_hours:g}h 内无外部场次"
            unmatched_audit.append({"bj_key": x["bj_key"] or "", "league": x["league"], "match": f"{x['ch_h']} VS {x['ch_a']}", "phase": x["phase"], "reason": reason})
            ws.cell(x["row_idx"], start_col, x["phase"]).font = cell_font
            if lc_col_idx:
                ws.cell(x["row_idx"], lc_col_idx, "EXPIRED" if is_row_expired else "REGISTERED").font = cell_font
            continue

        expected_fd_codes = LEAGUE_CN_TO_FD.get(x["league"], ())
        cands.sort(key=lambda m: (0 if (expected_fd_codes and m["code"] in expected_fd_codes) else 1, 0 if m["is_prematch"] == (x["phase"] == "未开赛") else 1, 0 if m["is_euro"] else 1))
        payload, m0_1x2, m0_ou25, combined_sha, provider_utc, verifs = merge_multi_source_atomic(cands)
        payload["match_phase"] = x["phase"]
        payload["checked_utc"] = checked_utc_iso
        if x["bj_key"]:
            payload["kickoff_bj"] = x["bj_key"]
        metrics["matched_fixtures"] += 1
        if "过期缓存" in payload.get("cache_freshness", ""):
            metrics["stale_cache_matches"] += 1

        has_1x2 = bool(m0_1x2) or all(_is_valid_odd(payload.get(k)) for k in ("B365H", "B365D", "B365A")) or all(_is_valid_odd(payload.get(k)) for k in ("B365CH", "B365CD", "B365CA"))
        has_ou25 = bool(m0_ou25) or all(_is_valid_odd(payload.get(k)) for k in ("B365>2.5", "B365<2.5")) or all(_is_valid_odd(payload.get(k)) for k in ("B365C>2.5", "B365C<2.5"))
        has_ah = (_to_float(payload.get("AHh")) is not None and _is_valid_odd(payload.get("B365AHH")) and _is_valid_odd(payload.get("B365AHA"))) or (_to_float(payload.get("PIN_OPEN_AH")) is not None and _is_valid_odd(payload.get("PIN_OPEN_AHH")) and _is_valid_odd(payload.get("PIN_OPEN_AHA")))
        has_pin = any(_is_valid_odd(payload.get(k)) for k in ("PIN_OPEN_H", "PIN_CLOSE_H", "PIN_OPEN_O25", "PIN_MAIN_OU_OVER", "PIN_OPEN_AHH", "PIN_CLOSE_AHH", "PIN_CLOSE_OU_OVER")) or any(_to_float(payload.get(k)) is not None for k in ("PIN_MAIN_OU_LINE", "PIN_OPEN_AH", "PIN_CLOSE_AH", "PIN_CLOSE_OU_LINE"))
        has_crown = any(_to_float(payload.get(k)) is not None for k in ("CROWN_INIT_H", "CROWN_INIT_T", "CROWN_T15_H", "CROWN_T15_T"))
        has_any_odds = has_1x2 or has_ou25 or has_ah or has_pin or has_crown

        if has_1x2: metrics["valid_1x2"] += 1
        if has_ou25: metrics["valid_ou25"] += 1
        if has_ah: metrics["valid_ah"] += 1
        if has_pin: metrics["valid_pinnacle"] += 1
        if has_crown: metrics["valid_crown"] += 1
        if has_any_odds: metrics["valid_any_odds"] += 1

        mkey = f"{cands[0]['date']}|{cands[0]['home']}|{cands[0]['away']}|{cands[0]['code']}"

        raw_current_payload = dict(payload)
        if any(m["is_prematch"] for m in cands) and has_any_odds:
            payload, is_new_indep, is_chg = ledger.record_and_merge(mkey, payload, source_sha256=combined_sha, provider_quote_utc=provider_utc)
            payload["match_phase"] = x["phase"]
            payload["checked_utc"] = checked_utc_iso
            if is_new_indep: metrics["new_independent_snapshots"] += 1
            if is_chg: metrics["odds_changes_detected"] += 1

        # [V4.2 Task 02/03/04] 与轻量巡检共用 process_t15_incremental_markets，保留 API-FB/OddsPapi 原始公司分组
        locked_t15 = ledger.get_locked_t15_markets(mkey) if x["phase"] == "未开赛" else {}
        if x["bj_dt"] and x["phase"] == "未开赛" and has_any_odds and not TARGET_T15_KEYS.issubset(locked_t15.keys()):
            mins_to_ko = (x["bj_dt"] - now_bj).total_seconds() / 60.0
            if t15_lo <= mins_to_ko <= t15_hi:
                t15_source_cands: List[Dict[str, Any]] = []
                op_fid_str = str(payload.get("oddspapi_fixture_id") or "")
                fid_str = str(payload.get("apifb_fixture_id") or "")
                if oddspapi_key and op_fid_str:
                    t15_res = fetch_oddspapi_single_fixture_t15(oddspapi_key, op_fid_str, cache_dir)
                    if t15_res:
                        r_sha, r_prov, r_dl, r_groups, r_g_ts = t15_res[1], t15_res[2], t15_res[3], t15_res[4], t15_res[5]
                        r_g_max_ts = t15_res[6] if len(t15_res) > 6 else {}
                        t15_source_cands.append({
                            "kind": "oddspapi_t15", "is_prematch": True, "cache_status": "FRESH_DOWNLOAD",
                            "source_sha256": r_sha, "provider_quote_utc": r_prov, "downloaded_utc": r_dl,
                            "groups": r_groups, "group_quote_utc": r_g_ts, "group_quote_max_utc": r_g_max_ts,
                            "time_granularity": "BOOKMAKER_QUOTE", "meta": {"source_tag": "OddsPapi-T15", "provider_quote_utc": r_prov, "downloaded_utc": r_dl, "time_granularity": "BOOKMAKER_QUOTE"},
                        })
                elif api_football_key and fid_str:
                    t15_res = fetch_apifootball_single_fixture_t15(api_football_key, fid_str, quota)
                    if t15_res:
                        _, r_sha, r_prov, r_dl, r_groups, r_g_ts = t15_res
                        t15_source_cands.append({
                            "kind": "apifb_t15", "is_prematch": True, "cache_status": "FRESH_DOWNLOAD",
                            "source_sha256": r_sha, "provider_quote_utc": r_prov, "downloaded_utc": r_dl,
                            "groups": r_groups, "group_quote_utc": r_g_ts,
                            "time_granularity": "PROVIDER_SNAPSHOT", "meta": {"source_tag": "API-FB-T15", "provider_quote_utc": r_prov, "downloaded_utc": r_dl, "time_granularity": "PROVIDER_SNAPSHOT"},
                        })

                if not t15_source_cands:
                    t15_source_cands = [m for m in cands if m["is_prematch"] and m["cache_status"] == "FRESH_DOWNLOAD"]

                ok_t15, _, _ = process_t15_incremental_markets(
                    ledger=ledger, mkey=mkey, kickoff_bj=x["bj_dt"], now_utc=now_utc,
                    max_t15_quote_age_min=max_t15_quote_age_min, t15_source_cands=t15_source_cands,
                    checked_utc_iso=checked_utc_iso, fallback_sha=combined_sha, fallback_prov_utc=provider_utc,
                    fallback_dl_utc=raw_current_payload.get("downloaded_utc", checked_utc_iso),
                    payload=payload, verifs=verifs,
                )
                if ok_t15:
                    metrics["t15_triggered"] += 1
                else:
                    metrics["t15_rejected"] += 1

        if x["bj_key"] and not payload.get("kickoff_bj"):
            payload["kickoff_bj"] = x["bj_key"]
        if x["phase"] == "未开赛":
            ledger.register_fixture_scan(mkey, x["bj_key"] or "", has_odds_now=bool(has_any_odds), checked_utc=now_utc)
        market_grades: Dict[str, str] = {}
        cross_round_blocks: Dict[str, bool] = {}
        cand_kinds = {m.get("kind") for m in cands}
        ledger.ensure_registered(mkey, en_match=f"{en_h} vs {en_a}", kickoff_bj=x["bj_key"] or "", initial_state=("EXPIRED" if is_row_expired else "REGISTERED"), checked_utc=now_utc)
        pair_key = (en_h.lower(), en_a.lower())
        op_h = source_health.get("oddspapi", {})
        op_req_st = op_h.get("fixture_status", {}).get(pair_key, "NOT_MATCHED")
        op_ok_matched = bool(
            op_h.get("ok") and op_h.get("pagination_complete")
            and pair_key in op_h.get("matched_pairs", set())
            and op_req_st in ("SUCCESS_WITH_ODDS", "SUCCESS_NO_MARKET")
        )
        apifb_h = source_health.get("apifootball", {})
        apifb_date_ok = bool(apifb_h.get("ok"))
        apifb_ok_matched = ("apifb_prematch" in cand_kinds) and apifb_date_ok
        portal_ok_matched = "oddsportal_json" in cand_kinds
        crown_csv_matched = "manual_crown" in cand_kinds or "manual_crown_csv" in cand_kinds
        no_odds_ok_pin = op_ok_matched or apifb_ok_matched or portal_ok_matched
        no_odds_ok_crown = crown_csv_matched or portal_ok_matched
        if op_h:
            pin_st = "SUCCESS_WITH_ODDS" if payload.get("PIN_MAIN_OU_LINE") is not None else (op_req_st if op_req_st != "SUCCESS_WITH_ODDS" else "SUCCESS_NO_MARKET")
            ledger.record_fixture_request_status(mkey, "oddspapi", "Pinnacle", "MAIN_OU", pin_st, checked_utc=now_utc)
        if apifb_h:
            pin_af_st = "SUCCESS_WITH_ODDS" if payload.get("PIN_MAIN_OU_LINE") is not None else ("SUCCESS_NO_MARKET" if apifb_ok_matched else "INCOMPLETE_PAGE")
            ledger.record_fixture_request_status(mkey, "apifootball", "Pinnacle", "MAIN_OU", pin_af_st, checked_utc=now_utc)

        if x["phase"] == "未开赛":
            prior_pin = ledger.register_market_scan(
                mkey, "Pinnacle", "MAIN_OU",
                has_odds_now=(payload.get("PIN_MAIN_OU_LINE") is not None),
                checked_utc=now_utc, no_odds_eligible=no_odds_ok_pin,
            )
            if payload.get("PIN_MAIN_OU_LINE") is not None:
                g_pin, lv, o1, o2, _, locked_v, is_ex, ex_sha, ex_ts = ledger.lock_first_seen_market(
                    mkey, "Pinnacle", "MAIN_OU",
                    is_grade_a=verifs.get("pin_init_ou_verified", False),
                    prior_had_no_odds=bool(prior_pin),
                    line_val=_to_float(payload.get("PIN_MAIN_OU_LINE")),
                    odd_1=_to_float(payload.get("PIN_MAIN_OU_OVER")),
                    odd_2=_to_float(payload.get("PIN_MAIN_OU_UNDER")),
                    odd_3=None,
                    provider_quote_utc=provider_utc,
                    source_sha256=combined_sha,
                    checked_utc=now_utc,
                )
                market_grades["PIN_OU"] = g_pin
                verifs["pin_init_ou_verified"] = locked_v
                if is_ex and (ex_sha != combined_sha or ex_ts != checked_utc_iso):
                    cross_round_blocks["pin_init_ou"] = True
                if lv is not None:
                    payload["PIN_MAIN_OU_LINE"] = lv
                    if o1 is not None: payload["PIN_MAIN_OU_OVER"] = o1
                    if o2 is not None: payload["PIN_MAIN_OU_UNDER"] = o2

            prior_pah = ledger.register_market_scan(
                mkey, "Pinnacle", "INIT_AH",
                has_odds_now=(payload.get("PIN_OPEN_AH") is not None),
                checked_utc=now_utc, no_odds_eligible=no_odds_ok_pin,
            )
            if payload.get("PIN_OPEN_AH") is not None:
                g_pah, lv, o1, o2, _, locked_v, is_ex, ex_sha, ex_ts = ledger.lock_first_seen_market(
                    mkey, "Pinnacle", "INIT_AH",
                    is_grade_a=verifs.get("pin_init_ah_verified", False),
                    prior_had_no_odds=bool(prior_pah),
                    line_val=_to_float(payload.get("PIN_OPEN_AH")),
                    odd_1=_to_float(payload.get("PIN_OPEN_AHH")),
                    odd_2=_to_float(payload.get("PIN_OPEN_AHA")),
                    odd_3=None,
                    provider_quote_utc=provider_utc,
                    source_sha256=combined_sha,
                    checked_utc=now_utc,
                )
                market_grades["PIN_AH"] = g_pah
                verifs["pin_init_ah_verified"] = locked_v
                if is_ex and (ex_sha != combined_sha or ex_ts != checked_utc_iso):
                    cross_round_blocks["pin_init_ah"] = True
                if lv is not None:
                    payload["PIN_OPEN_AH"] = lv
                    if o1 is not None: payload["PIN_OPEN_AHH"] = o1
                    if o2 is not None: payload["PIN_OPEN_AHA"] = o2

            prior_cah = ledger.register_market_scan(
                mkey, "Crown", "INIT_AH",
                has_odds_now=(payload.get("CROWN_INIT_H") is not None),
                checked_utc=now_utc, no_odds_eligible=no_odds_ok_crown,
            )
            if payload.get("CROWN_INIT_H") is not None:
                g_cah, lv, o1, o2, _, locked_v, is_ex, ex_sha, ex_ts = ledger.lock_first_seen_market(
                    mkey, "Crown", "INIT_AH",
                    is_grade_a=verifs.get("crown_init_ah_verified", False),
                    prior_had_no_odds=bool(prior_cah),
                    line_val=_to_float(payload.get("CROWN_INIT_H")),
                    odd_1=_to_float(payload.get("CROWN_INIT_AHH")),
                    odd_2=_to_float(payload.get("CROWN_INIT_AHA")),
                    odd_3=None,
                    provider_quote_utc=provider_utc,
                    source_sha256=combined_sha,
                    checked_utc=now_utc,
                )
                market_grades["CROWN_AH"] = g_cah
                verifs["crown_init_ah_verified"] = locked_v
                if is_ex and (ex_sha != combined_sha or ex_ts != checked_utc_iso):
                    cross_round_blocks["crown_init_ah"] = True
                if lv is not None:
                    payload["CROWN_INIT_H"] = lv
                    if o1 is not None: payload["CROWN_INIT_AHH"] = o1
                    if o2 is not None: payload["CROWN_INIT_AHA"] = o2

            prior_cou = ledger.register_market_scan(
                mkey, "Crown", "INIT_OU",
                has_odds_now=(payload.get("CROWN_INIT_T") is not None),
                checked_utc=now_utc, no_odds_eligible=no_odds_ok_crown,
            )
            if payload.get("CROWN_INIT_T") is not None:
                g_cou, lv, o1, o2, _, locked_v, is_ex, ex_sha, ex_ts = ledger.lock_first_seen_market(
                    mkey, "Crown", "INIT_OU",
                    is_grade_a=verifs.get("crown_init_ou_verified", False),
                    prior_had_no_odds=bool(prior_cou),
                    line_val=_to_float(payload.get("CROWN_INIT_T")),
                    odd_1=_to_float(payload.get("CROWN_INIT_OVER")),
                    odd_2=_to_float(payload.get("CROWN_INIT_UNDER")),
                    odd_3=None,
                    provider_quote_utc=provider_utc,
                    source_sha256=combined_sha,
                    checked_utc=now_utc,
                )
                market_grades["CROWN_OU"] = g_cou
                verifs["crown_init_ou_verified"] = locked_v
                if is_ex and (ex_sha != combined_sha or ex_ts != checked_utc_iso):
                    cross_round_blocks["crown_init_ou"] = True
                if lv is not None:
                    payload["CROWN_INIT_T"] = lv
                    if o1 is not None: payload["CROWN_INIT_OVER"] = o1
                    if o2 is not None: payload["CROWN_INIT_UNDER"] = o2
        payload["evidence_grades"] = f"PIN_OU:{market_grades.get('PIN_OU','D')}|CROWN_AH:{market_grades.get('CROWN_AH','D')}|CROWN_OU:{market_grades.get('CROWN_OU','D')}"

        frozen_pred = ledger.get_frozen_prediction(mkey) if x["phase"] == "未开赛" else None
        if frozen_pred is not None:
            latest_tmp = dict(raw_current_payload)
            compute_m0_and_strict_rules(latest_tmp, m0_1x2=m0_1x2, m0_ou25=m0_ou25, verifs=verifs)
            payload["P_LATEST"] = latest_tmp.get("devig_P")
            payload["O_LATEST"] = latest_tmp.get("devig_O25")
            payload["P_INIT"] = frozen_pred["p_init"]
            payload["O_INIT"] = frozen_pred["o_init"]
            payload["devig_P"] = frozen_pred["p_init"]
            payload["devig_O25"] = frozen_pred["o_init"]
            payload["HOME_PROB_INIT"] = frozen_pred["home_prob_init"]
            payload["DRAW_PROB_INIT"] = frozen_pred["draw_prob_init"]
            payload["AWAY_PROB_INIT"] = frozen_pred["away_prob_init"]
            payload["devig_fav"] = frozen_pred["devig_fav_init"]
            payload["M0_BOOKMAKERS"] = frozen_pred["m0_bookmakers"]
            payload["prob_basis"] = f"M0(1X2:{frozen_pred['n_1x2_init']}/6, OU:{frozen_pred['n_ou25_init']}/6)[已封存]"
            for fk, pk in [
                ("crown_init_h", "CROWN_INIT_H"), ("crown_init_ahh", "CROWN_INIT_AHH"), ("crown_init_aha", "CROWN_INIT_AHA"),
                ("crown_init_t", "CROWN_INIT_T"), ("crown_init_over", "CROWN_INIT_OVER"), ("crown_init_under", "CROWN_INIT_UNDER"),
                ("pin_init_h", "PIN_OPEN_AH"), ("pin_init_ahh", "PIN_OPEN_AHH"), ("pin_init_aha", "PIN_OPEN_AHA"),
                ("pin_init_t", "PIN_MAIN_OU_LINE"), ("pin_init_over", "PIN_MAIN_OU_OVER"), ("pin_init_under", "PIN_MAIN_OU_UNDER"),
                ("b365_init_h", "B365H"), ("b365_init_d", "B365D"), ("b365_init_a", "B365A"),
                ("b365_init_o25", "B365>2.5"), ("b365_init_u25", "B365<2.5"),
                ("b365_init_h_ah", "AHh"), ("b365_init_ahh", "B365AHH"), ("b365_init_aha", "B365AHA"),
            ]:
                if frozen_pred.get(fk) is not None:
                    payload[pk] = frozen_pred[fk]
            payload["SOURCE_SHA256"] = frozen_pred["source_sha256"]
            payload["PROVIDER_QUOTE_UTC"] = frozen_pred["provider_quote_utc"]
            payload["CAPTURED_UTC"] = frozen_pred["captured_utc"]
            payload["MODEL_VERSION"] = frozen_pred["model_version"]
            payload["lifecycle_state"] = "FROZEN"
            payload["strict_rule_verdict"] = frozen_pred["strict_rule_verdict"]
            payload["track2_first_seen_verdict"] = frozen_pred["track2_verdict"]
            usable, cat = frozen_pred["usable_strict"], frozen_pred["verdict_cat"]
            rc_note = frozen_pred.get("rule_condition_note") or (frozen_pred["strict_rule_verdict"] if usable else "—")
            payload["rule_condition_note"] = rc_note
            payload["settleable_sample"] = bool(frozen_pred.get("settleable_sample")) if frozen_pred.get("rule_condition_note") else bool(usable)
            if frozen_pred.get("research_group_verdict"):
                payload["research_group_verdict"] = frozen_pred["research_group_verdict"]
        else:
            usable, cat = compute_m0_and_strict_rules(
                payload, m0_1x2=m0_1x2, m0_ou25=m0_ou25, verifs=verifs, cross_round_blocks=cross_round_blocks
            )
            payload["track2_first_seen_verdict"] = compute_track2_first_seen_rules(payload, market_grades)
            payload["P_LATEST"] = payload.get("devig_P")
            payload["O_LATEST"] = payload.get("devig_O25")
            payload["MODEL_VERSION"] = MODEL_VERSION

            if ledger.get_frozen_research_observation(mkey) is None:
                compute_research_group_rules(payload, verifs)
            is_expired = bool((x["bj_dt"] and now_bj > x["bj_dt"]) or x["phase"] != "未开赛")
            is_ready_to_freeze = (
                x["phase"] == "未开赛"
                and usable
                and cat in ("STRICT_HIT", "STRICT_MISS")
                and not any(cross_round_blocks.values())
            )
            if is_ready_to_freeze:
                ledger.set_lifecycle_state(mkey, "READY")
                ledger.conn.execute(
                    "INSERT INTO migration_audit_log (migrated_utc, match_key, action, reason, detail_json) VALUES (?, ?, ?, ?, ?)",
                    (checked_utc_iso, mkey, "STATE_READY_TO_FROZEN", "全初盘与双边水位核验通过，进入FROZEN", "{}"),
                )
                payload["P_INIT"] = payload.get("devig_P")
                payload["O_INIT"] = payload.get("devig_O25")
                payload["SOURCE_SHA256"] = combined_sha
                payload["PROVIDER_QUOTE_UTC"] = provider_utc
                payload["CAPTURED_UTC"] = checked_utc_iso
                payload["lifecycle_state"] = "FROZEN"
                n_1x2_init = sum(1 for bm in M0_SIX_BOOKS if bm in m0_1x2)
                n_ou25_init = sum(1 for bm in M0_SIX_BOOKS if bm in m0_ou25)
                ledger.freeze_initial_prediction(mkey, {
                    "p_init": payload.get("P_INIT"),
                    "o_init": payload.get("O_INIT"),
                    "home_prob_init": payload.get("HOME_PROB_INIT"),
                    "draw_prob_init": payload.get("DRAW_PROB_INIT"),
                    "away_prob_init": payload.get("AWAY_PROB_INIT"),
                    "devig_fav_init": payload.get("devig_fav", ""),
                    "n_1x2_init": n_1x2_init,
                    "n_ou25_init": n_ou25_init,
                    "m0_1x2": m0_1x2,
                    "m0_ou25": m0_ou25,
                    "m0_bookmakers": payload.get("M0_BOOKMAKERS", ""),
                    "crown_init_h": _to_float(payload.get("CROWN_INIT_H")),
                    "crown_init_ahh": _to_float(payload.get("CROWN_INIT_AHH")),
                    "crown_init_aha": _to_float(payload.get("CROWN_INIT_AHA")),
                    "crown_init_t": _to_float(payload.get("CROWN_INIT_T")),
                    "crown_init_over": _to_float(payload.get("CROWN_INIT_OVER")),
                    "crown_init_under": _to_float(payload.get("CROWN_INIT_UNDER")),
                    "pin_init_h": _to_float(payload.get("PIN_OPEN_AH")),
                    "pin_init_ahh": _to_float(payload.get("PIN_OPEN_AHH")),
                    "pin_init_aha": _to_float(payload.get("PIN_OPEN_AHA")),
                    "pin_init_t": _to_float(payload.get("PIN_MAIN_OU_LINE")),
                    "pin_init_over": _to_float(payload.get("PIN_MAIN_OU_OVER")),
                    "pin_init_under": _to_float(payload.get("PIN_MAIN_OU_UNDER")),
                    "b365_init_h": _to_float(payload.get("B365H")),
                    "b365_init_d": _to_float(payload.get("B365D")),
                    "b365_init_a": _to_float(payload.get("B365A")),
                    "b365_init_o25": _to_float(payload.get("B365>2.5")),
                    "b365_init_u25": _to_float(payload.get("B365<2.5")),
                    "b365_init_h_ah": _to_float(payload.get("AHh")),
                    "b365_init_ahh": _to_float(payload.get("B365AHH")),
                    "b365_init_aha": _to_float(payload.get("B365AHA")),
                    "crown_init_ah_verified": verifs.get("crown_init_ah_verified", False),
                    "crown_init_ou_verified": verifs.get("crown_init_ou_verified", False),
                    "pin_init_ou_verified": verifs.get("pin_init_ou_verified", False),
                    "pin_init_ah_verified": verifs.get("pin_init_ah_verified", False),
                    "source_sha256": combined_sha,
                    "provider_quote_utc": provider_utc,
                    "captured_utc": checked_utc_iso,
                    "model_version": MODEL_VERSION,
                    "strict_rule_verdict": payload.get("strict_rule_verdict", ""),
                    "track2_verdict": payload.get("track2_first_seen_verdict", ""),
                    "verdict_cat": cat,
                    "usable_strict": usable,
                    "rule_condition_note": payload.get("rule_condition_note", ""),
                    "settleable_sample": bool(payload.get("settleable_sample", False)),
                    "research_group_verdict": payload.get("research_group_verdict", ""),
                })
            else:
                lc_state = "EXPIRED" if is_expired else ("COLLECTING" if has_any_odds else "REGISTERED")
                payload["lifecycle_state"] = lc_state
                if any(m["is_prematch"] for m in cands) and has_any_odds:
                    ledger.set_lifecycle_state(mkey, lc_state)
        frozen_g3 = ledger.get_frozen_research_rule(mkey, "G3") if x["phase"] == "未开赛" else None
        frozen_p2 = ledger.get_frozen_research_rule(mkey, "P2") if x["phase"] == "未开赛" else None
        rg = compute_research_group_rules(payload, verifs, cross_round_blocks=cross_round_blocks)
        g3_v = frozen_g3["verdict"] if frozen_g3 is not None else rg["g3_verdict"]
        p2_v = frozen_p2["verdict"] if frozen_p2 is not None else rg["p2_verdict"]
        if any(m["is_prematch"] for m in cands) and has_any_odds and x["phase"] == "未开赛":
            if frozen_g3 is None and rg.get("g3_usable"):
                ledger.freeze_research_rule(
                    mkey, "G3", g3_v, is_hit=("G3命中" in g3_v), is_usable=True,
                    p_val=rg.get("p_val"), o_val=rg.get("o_val"), line_val=rg.get("crown_h"),
                    ah_line=rg.get("crown_h"), ou_line=rg.get("crown_t"),
                    odd_1=_to_float(payload.get("CROWN_INIT_OVER")), odd_2=_to_float(payload.get("CROWN_INIT_UNDER")),
                    n_1x2_books=rg.get("n_1x2_books", 0), m0_bookmakers=str(payload.get("M0_BOOKMAKERS") or ""),
                    prob_grade=str(rg.get("prob_grade") or ""),
                    source_sha256=combined_sha, checked_utc=now_utc,
                )
            if frozen_p2 is None and rg.get("p2_usable"):
                ledger.freeze_research_rule(
                    mkey, "P2", p2_v, is_hit=("P2命中" in p2_v), is_usable=True,
                    p_val=rg.get("p_val"), o_val=rg.get("o_val"), line_val=rg.get("pin_ah"),
                    ah_line=rg.get("pin_ah"), ou_line=None,
                    odd_1=_to_float(payload.get("PIN_OPEN_AHH")), odd_2=_to_float(payload.get("PIN_OPEN_AHA")),
                    n_1x2_books=rg.get("n_1x2_books", 0), m0_bookmakers=str(payload.get("M0_BOOKMAKERS") or ""),
                    prob_grade=str(rg.get("prob_grade") or ""),
                    source_sha256=combined_sha, checked_utc=now_utc,
                )
            rg_combined_parts = [v for v in (g3_v, p2_v) if "未触发" not in v]
            payload["research_group_verdict"] = " | ".join(rg_combined_parts) if rg_combined_parts else "研究组未触发"
            rg_summary = dict(rg, g3_verdict=g3_v, p2_verdict=p2_v, combined_verdict=payload["research_group_verdict"])
            ledger.record_research_observation(
                mkey, rg_summary, freeze_now=(frozen_g3 is not None and frozen_p2 is not None),
                source_sha256=combined_sha, checked_utc=now_utc,
            )
        if usable: metrics["usable_strict_rules"] += 1
        if cat == "STRICT_HIT": metrics["strict_hits"] += 1
        elif cat == "PROXY_OBS": metrics["proxy_observations"] += 1
        elif cat == "PENDING": metrics["pending_count"] += 1

        for idx, (_, key) in enumerate(APPEND_COLUMNS):
            val = payload.get(key)
            if val is not None:
                c = ws.cell(x["row_idx"], start_col + idx, val)
                c.font = cell_font
                if isinstance(val, float):
                    c.number_format = "0.00%" if key in ("devig_P", "devig_O25", "P_INIT", "O_INIT", "P_LATEST", "O_LATEST", "HOME_PROB_INIT", "DRAW_PROB_INIT", "AWAY_PROB_INIT") else "0.00"

    api_calls, api_fails, api_rem = quota.get_today_stats()
    ledger.close()

    if metrics["matched_fixtures"] == 0 or metrics["valid_any_odds"] == 0:
        reason = "ZERO_MATCHED_FIXTURES" if metrics["matched_fixtures"] == 0 else "ZERO_VALID_ODDS"
        print(f"[ERROR] 采集失败 ({reason})：匹配 {metrics['matched_fixtures']} 场，有效赔率 {metrics['valid_any_odds']} 场！", file=sys.stderr)
        return 2, {"status": f"FAILED_{reason}", **metrics}

    if "未匹配待核清单" in wb.sheetnames:
        del wb["未匹配待核清单"]
    ws_unm = wb.create_sheet("未匹配待核清单")
    for idx, h in enumerate(["北京时间", "赛事", "中文对阵", "状态", "未匹配原因与建议"], start=1):
        c = ws_unm.cell(1, idx, h)
        c.font = header_font
        c.fill = header_fill_meta
    for r_i, item in enumerate(unmatched_audit, start=2):
        ws_unm.cell(r_i, 1, item["bj_key"]).font = cell_font
        ws_unm.cell(r_i, 2, item["league"]).font = cell_font
        ws_unm.cell(r_i, 3, item["match"]).font = cell_font
        ws_unm.cell(r_i, 4, item["phase"]).font = cell_font
        ws_unm.cell(r_i, 5, item["reason"]).font = cell_font

    if "比分冲突审计" in wb.sheetnames:
        del wb["比分冲突审计"]
    ws_cf = wb.create_sheet("比分冲突审计")
    for idx, h in enumerate(["北京时间", "赛事", "中文对阵", "英文对阵", "Excel比分", "外部数据源比分", "来源"], start=1):
        c = ws_cf.cell(1, idx, h)
        c.font = header_font
        c.fill = header_fill_meta
    for r_i, item in enumerate(score_conflict_audit, start=2):
        ws_cf.cell(r_i, 1, item["bj_key"]).font = cell_font
        ws_cf.cell(r_i, 2, item["league"]).font = cell_font
        ws_cf.cell(r_i, 3, item["match"]).font = cell_font
        ws_cf.cell(r_i, 4, item["en_match"]).font = cell_font
        ws_cf.cell(r_i, 5, item["excel_score"]).font = cell_font
        ws_cf.cell(r_i, 6, item["ext_score"]).font = cell_font
        ws_cf.cell(r_i, 7, item["source"]).font = cell_font

    if "赔率补齐审计汇总" in wb.sheetnames:
        del wb["赔率补齐审计汇总"]
    ws_sum = wb.create_sheet("赔率补齐审计汇总")
    ws_sum["A1"] = "皇冠 + Bet365 + 平博 赛前与 T-15m 临盘采集汇总 (v4.4)"
    ws_sum["A1"].font = Font(name="Microsoft YaHei", size=12, bold=True)
    n_in = max(1, metrics["input_fixtures"])
    for i, (k, v) in enumerate([
        ("本轮检查时间(北京时间)", now_bj.strftime("%Y-%m-%d %H:%M:%S UTC+8")),
        ("输入总场次", metrics["input_fixtures"]),
        ("身份匹配场次", f"{metrics['matched_fixtures']} ({metrics['matched_fixtures']/n_in*100:.2f}%)"),
        ("有效赔率场次", f"{metrics['valid_any_odds']} ({metrics['valid_any_odds']/n_in*100:.2f}%)"),
        ("Bet365 有效场次 (1X2/OU/AH)", f"{metrics['valid_1x2']} / {metrics['valid_ou25']} / {metrics['valid_ah']}"),
        ("Pinnacle 平博有效场次", metrics["valid_pinnacle"]),
        ("Crown 皇冠有效场次", metrics["valid_crown"]),
        ("严格四规则可判定 / 严格命中", f"{metrics['usable_strict_rules']} / {metrics['strict_hits']}"),
        ("单家代理观察场次(已隔离)", metrics["proxy_observations"]),
        ("本轮锁定 T-15m 固定观察", metrics["t15_triggered"]),
        ("T-15m 拒绝异常时间戳/旧缓存", metrics["t15_rejected"]),
        ("历史比分冲突拦截", metrics["score_conflicts"]),
        ("今日持久化 API 已用/失败/剩余", f"{api_calls} / {api_fails} / {api_rem if api_rem is not None else '未启用'}"),
    ], start=3):
        ws_sum.cell(i, 1, k).font = Font(name="Microsoft YaHei", size=10, bold=True)
        ws_sum.cell(i, 2, v).font = cell_font
    ws_sum.column_dimensions["A"].width = 38
    ws_sum.column_dimensions["B"].width = 40

    output_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(output_path)
    result = {"status": "OK", **metrics, "match_rate_pct": round(metrics["matched_fixtures"] / n_in * 100, 2), "valid_odds_rate_pct": round(metrics["valid_any_odds"] / n_in * 100, 2), "api_calls_today": api_calls, "output": str(output_path)}
    print(f"[DONE] 匹配 {metrics['matched_fixtures']}/{n_in} | 有效 {metrics['valid_any_odds']} | 严格命中 {metrics['strict_hits']} | 代理 {metrics['proxy_observations']} | T15锁 {metrics['t15_triggered']} | T15拒 {metrics['t15_rejected']}")
    return 0, result


def run_t15_closing_only_tick(
    snapshot_db_path: Path,
    api_football_key: Optional[str] = None,
    oddspapi_key: Optional[str] = None,
    cache_dir: Path = Path("fd_odds_cache"),
    max_daily_requests: int = 7000,
    t_minus_min: float = 15.0,
    t_window_half_min: float = 5.0,
    max_t15_quote_age_min: float = 30.0,
    now_utc_override: Optional[datetime] = None,
) -> int:
    """[V3.7 P0-1/P0-5] 轻量级单场 T-15m 临盘巡检：支持 API-Football 与 OddsPapi，平时 0 次 API 消耗。"""
    if (not api_football_key and not oddspapi_key) or not snapshot_db_path.exists():
        return 0
    ledger = PrematchSnapshotLedger(snapshot_db_path)
    quota = PersistentAPIQuotaGuard(ledger.conn, max_daily_requests=max_daily_requests)
    now_utc = now_utc_override or datetime.now(timezone.utc)
    now_bj = now_utc.astimezone(BJ_TZ).replace(tzinfo=None)
    t15_lo, t15_hi = t_minus_min - t_window_half_min, t_minus_min + t_window_half_min

    rows = ledger.conn.execute(
        "SELECT match_key, apifb_fixture_id, oddspapi_fixture_id, first_payload_json FROM prematch_snapshots WHERE lifecycle_state != 'EXPIRED' AND (apifb_fixture_id != '' OR oddspapi_fixture_id != '')"
    ).fetchall()
    checked_utc_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    triggered = 0
    for mk, afid, opfid, fjson in rows:
        locked_t15 = ledger.get_locked_t15_markets(mk)
        if TARGET_T15_KEYS.issubset(locked_t15.keys()):
            continue
        try:
            pl0 = json.loads(fjson)
            ko_s = str(pl0.get("kickoff_bj") or "")
            if not ko_s:
                reg = ledger.conn.execute("SELECT kickoff_bj FROM fixture_watch_registry WHERE match_key = ?", (mk,)).fetchone()
                if reg and reg[0]:
                    ko_s = str(reg[0])
            if not ko_s:
                continue
            ko_bj = datetime.strptime(ko_s[:16], "%Y-%m-%d %H:%M")
        except Exception:
            continue
        mins = (ko_bj - now_bj).total_seconds() / 60.0
        if t15_lo <= mins <= t15_hi:
            t15_source_cands: List[Dict[str, Any]] = []
            if oddspapi_key and opfid:
                res_op = fetch_oddspapi_single_fixture_t15(oddspapi_key, opfid, cache_dir)
                if res_op:
                    r_sha, r_prov, r_dl, r_groups, r_g_ts = res_op[1], res_op[2], res_op[3], res_op[4], res_op[5]
                    r_g_max_ts = res_op[6] if len(res_op) > 6 else {}
                    t15_source_cands.append({
                        "kind": "oddspapi_t15", "is_prematch": True, "cache_status": "FRESH_DOWNLOAD",
                        "source_sha256": r_sha, "provider_quote_utc": r_prov, "downloaded_utc": r_dl,
                        "groups": r_groups, "group_quote_utc": r_g_ts, "group_quote_max_utc": r_g_max_ts,
                        "time_granularity": "BOOKMAKER_QUOTE", "meta": {"source_tag": "OddsPapi-T15", "provider_quote_utc": r_prov, "downloaded_utc": r_dl, "time_granularity": "BOOKMAKER_QUOTE"},
                    })
            if api_football_key and afid:
                res_af = fetch_apifootball_single_fixture_t15(api_football_key, afid, quota)
                if res_af:
                    _, r_sha, r_prov, r_dl, r_groups, r_g_ts = res_af
                    t15_source_cands.append({
                        "kind": "apifb_t15", "is_prematch": True, "cache_status": "FRESH_DOWNLOAD",
                        "source_sha256": r_sha, "provider_quote_utc": r_prov, "downloaded_utc": r_dl,
                        "groups": r_groups, "group_quote_utc": r_g_ts,
                        "time_granularity": "PROVIDER_SNAPSHOT", "meta": {"source_tag": "API-FB-T15", "provider_quote_utc": r_prov, "downloaded_utc": r_dl, "time_granularity": "PROVIDER_SNAPSHOT"},
                    })
            if t15_source_cands:
                ok_t15, _, _ = process_t15_incremental_markets(
                    ledger=ledger, mkey=mk, kickoff_bj=ko_bj, now_utc=now_utc,
                    max_t15_quote_age_min=max_t15_quote_age_min, t15_source_cands=t15_source_cands,
                    checked_utc_iso=checked_utc_iso,
                )
                if ok_t15:
                    triggered += 1
    ledger.close()
    if triggered:
        print(f"[T15-TICK] 轻量巡检触发单场 T-15m 锁定: {triggered} 场")
    return triggered


def watch_loop(args: argparse.Namespace) -> int:
    """[P0-7] 全球全量采集 (每 60 分钟) 与 T-15m 单场临盘巡检 (每 60 秒) 彻底分离。"""
    inp = Path(args.input).resolve()
    out = Path(args.output).resolve() if args.output else inp.with_name(f"{inp.stem}_三家初临盘实时.xlsx")
    global_interval_sec = max(600, int(args.global_scan_interval_min * 60))
    last_global_ts = 0.0
    print(f"[WATCH] 任务分离守护启动：全球扫描每 {args.global_scan_interval_min:g} 分钟 1 次 | T-15m 轻量巡检每 {args.poll_seconds} 秒 1 次")
    while True:
        try:
            now_m = time.time()
            if (now_m - last_global_ts) >= global_interval_sec:
                run_pipeline(
                    input_path=inp, output_path=out,
                    cache_dir=Path(args.cache_dir), team_map_path=Path(args.team_map), snapshot_db_path=Path(args.snapshot_db),
                    prematch_ttl_hours=0.9, history_ttl_hours=args.history_ttl_hours, force_refresh=False,
                    time_tolerance_hours=args.time_tolerance_hours, api_football_key=args.api_football_key.strip() or None,
        oddspapi_key=args.oddspapi_key.strip() or None,
                    max_daily_requests=args.max_daily_requests, crown_csv_path=Path(args.crown_csv).resolve() if args.crown_csv.strip() else None,
        oddsportal_json_path=Path(args.oddsportal_json).resolve() if args.oddsportal_json.strip() else None,
                    t_minus_min=args.t_minus_min, t_window_half_min=args.t_window_half_min,
                    max_t15_quote_age_min=args.max_t15_quote_age_min, min_opening_lead_hours=args.min_opening_lead_hours,
                )
                last_global_ts = now_m
            else:
                run_t15_closing_only_tick(
                    snapshot_db_path=Path(args.snapshot_db), api_football_key=args.api_football_key.strip() or None,
        oddspapi_key=args.oddspapi_key.strip() or None,
                    cache_dir=Path(args.cache_dir),
                    max_daily_requests=args.max_daily_requests, t_minus_min=args.t_minus_min,
                    t_window_half_min=args.t_window_half_min, max_t15_quote_age_min=args.max_t15_quote_age_min,
                )
        except KeyboardInterrupt:
            print("\n[WATCH] 已手动停止。")
            return 0
        except Exception as exc:
            print(f"[WATCH ERROR] 本轮异常: {exc}", file=sys.stderr)
        time.sleep(max(15, int(args.poll_seconds)))


def main() -> int:
    parser = argparse.ArgumentParser(description="皇冠 + Bet365 + 平博 赛前与 T-15m 临盘自动采集脚本 v3.7")
    parser.add_argument("--input", required=True, help="输入 Excel 路径")
    parser.add_argument("--output", default="", help="输出 Excel 路径")
    parser.add_argument("--cache-dir", default="fd_odds_cache", help="CSV 缓存目录")
    parser.add_argument("--team-map", default="team_name_map.json", help="持久化队名映射 JSON")
    parser.add_argument("--snapshot-db", default="prematch_snapshots.sqlite", help="SQLite 快照与变赔历史")
    parser.add_argument("--prematch-ttl-hours", type=float, default=2.0)
    parser.add_argument("--history-ttl-hours", type=float, default=24.0)
    parser.add_argument("--time-tolerance-hours", type=float, default=12.0)
    parser.add_argument("--force-refresh", action="store_true")
    parser.add_argument("--api-football-key", default=os.environ.get("API_FOOTBALL_KEY", ""))
    parser.add_argument("--oddspapi-key", default=os.environ.get("ODDSPAPI_KEY") or os.environ.get("ODDSPAPI_API_KEY", ""), help="OddsPapi v4 Key (含皇冠/Singbet/平博/Bet365)")
    parser.add_argument("--odds-api-io-key", default=os.environ.get("ODDS_API_IO_KEY", ""), help="Odds-API.io Key (可选直连皇冠+平博初盘)")
    parser.add_argument("--t15-only", action="store_true", help="仅执行 T-15m 单场临盘轻量巡检")
    parser.add_argument("--max-daily-requests", type=int, default=7000)
    parser.add_argument("--crown-csv", default="", help="独立皇冠初赔/临盘 CSV 路径")
    parser.add_argument("--oddsportal-json", default="", help="OddsHarvester 导出的 OddsPortal 免费 JSON 路径")
    parser.add_argument("--t-minus-min", type=float, default=15.0)
    parser.add_argument("--t-window-half-min", type=float, default=5.0)
    parser.add_argument("--max-t15-quote-age-min", type=float, default=30.0)
    parser.add_argument("--min-opening-lead-hours", type=float, default=12.0)
    parser.add_argument("--watch", action="store_true")
    parser.add_argument("--poll-seconds", type=int, default=60, help="T-15m 轻量巡检间隔秒数（默认 60s）")
    parser.add_argument("--global-scan-interval-min", type=float, default=180.0, help="守护模式下全球扫描间隔分钟数（默认 180m = 每3小时）")
    parser.add_argument("--rolling-days", type=int, default=14, help="提前滚动监控未来天数（默认 14 天）")
    args = parser.parse_args()

    if args.watch:
        return watch_loop(args)
    if args.t15_only:
        trig = run_t15_closing_only_tick(
            snapshot_db_path=Path(args.snapshot_db),
            api_football_key=args.api_football_key.strip() or None,
            oddspapi_key=args.oddspapi_key.strip() or None,
            cache_dir=Path(args.cache_dir),
            max_daily_requests=args.max_daily_requests,
            t_minus_min=args.t_minus_min,
            t_window_half_min=args.t_window_half_min,
            max_t15_quote_age_min=args.max_t15_quote_age_min,
        )
        print(f"[T15-ONLY] 巡检完成，本轮触发锁定 {trig} 场", flush=True)
        return 0

    inp = Path(args.input).resolve()
    out = Path(args.output).resolve() if args.output else inp.with_name(f"{inp.stem}_v4_3三家初临盘结果.xlsx")
    code, _ = run_pipeline(
        input_path=inp, output_path=out,
        cache_dir=Path(args.cache_dir), team_map_path=Path(args.team_map), snapshot_db_path=Path(args.snapshot_db),
        prematch_ttl_hours=args.prematch_ttl_hours, history_ttl_hours=args.history_ttl_hours,
        force_refresh=args.force_refresh, time_tolerance_hours=args.time_tolerance_hours,
        api_football_key=args.api_football_key.strip() or None,
        oddspapi_key=args.oddspapi_key.strip() or None, odds_api_io_key=args.odds_api_io_key.strip() or None, max_daily_requests=args.max_daily_requests,
        crown_csv_path=Path(args.crown_csv).resolve() if args.crown_csv.strip() else None,
        oddsportal_json_path=Path(args.oddsportal_json).resolve() if args.oddsportal_json.strip() else None,
        t_minus_min=args.t_minus_min, t_window_half_min=args.t_window_half_min,
        max_t15_quote_age_min=args.max_t15_quote_age_min, min_opening_lead_hours=args.min_opening_lead_hours,
    )
    return code


if __name__ == "__main__":
    raise SystemExit(main())
