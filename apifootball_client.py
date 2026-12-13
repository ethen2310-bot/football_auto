#!/usr/bin/env python3
"""
API-Football v3 Official REST Client (Zero External Dependencies)
Strictly follows API-Football v3 documentation (https://www.api-football.com/documentation-v3):
  - Base URL: https://v3.football.api-sports.io
  - Auth Header: x-apisports-key (GET-only, no extraneous headers)
  - Response Envelope: checks `errors` first, follows `paging.current < paging.total`
  - Rate-Limit Guard: monitors `x-ratelimit-requests-remaining` (daily) and
    `x-ratelimit-remaining` (per-minute) with automatic polite throttling
  - Strict separation of pre-match bet IDs (`/odds/bets`) from live bet IDs
  - 90-minute regular-time score extraction strictly from `score.fulltime`
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

BASE_URL = "https://v3.football.api-sports.io"
PLATFORM_ID = "v3.football.api-sports.io"

# Canonical 6 European M0 bookmakers + common API-Football spelling aliases
CANONICAL_BOOKMAKER_ALIASES: Dict[str, str] = {
    "bet365": "Bet365",
    "bet 365": "Bet365",
    "betvictor": "BetVictor",
    "bet victor": "BetVictor",
    "victor chandler": "BetVictor",
    "interwetten": "Interwetten",
    "ladbrokes": "Ladbrokes",
    "pinnacle": "Pinnacle",
    "pinnacle sports": "Pinnacle",
    "william hill": "William Hill",
    "williamhill": "William Hill",
    # Asian reference bookmakers
    "crown": "Crown",
    "singbet": "Singbet",  # Strictly separate from Crown until identity verified
    "sbobet": "Sbobet",
    "188bet": "188Bet",
    "1xbet": "1xBet",
    "marathonbet": "Marathonbet",
    "dafabet": "Dafabet",
    "10bet": "10Bet",
}

M0_SIX_BOOKS = frozenset(
    ("Bet365", "BetVictor", "Interwetten", "Ladbrokes", "Pinnacle", "William Hill")
)

# Pre-match bet name matchers (used to resolve IDs dynamically from /odds/bets)
PREMATCH_BET_PATTERNS = {
    "1X2": ("match winner", "1x2"),
    "OU": ("goals over/under",),
    "AH": ("asian handicap",),
}

_OU_RE = re.compile(r"^(over|under)\s+([0-9]+(?:\.[0-9]+)?)$", re.IGNORECASE)
_AH_RE = re.compile(r"^(home|away)\s*([+-]?[0-9]+(?:\.[0-9]+)?)$", re.IGNORECASE)


def normalize_bookmaker_name(raw_name: str) -> str:
    cleaned = re.sub(r"\s+", " ", (raw_name or "").strip())
    key = cleaned.lower()
    return CANONICAL_BOOKMAKER_ALIASES.get(key, cleaned)


def _safe_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    try:
        x = float(str(val).strip())
        return x if x > 1.0 else None
    except (TypeError, ValueError):
        return None


def _is_quarter_step(line: float) -> bool:
    scaled = round(line * 4.0)
    return abs(line * 4.0 - scaled) < 1e-6


class APIFootballError(RuntimeError):
    """Raised when API-Football returns HTTP error or non-empty `errors` payload."""


class APIFootballClient:
    """
    Lightweight, rate-limit-aware API-Football v3 client.
    Supports dependency injection of `transport` for deterministic offline unit testing.
    """

    def __init__(
        self,
        api_key: str,
        cache_path: Optional[str] = None,
        max_daily_requests: int = 90,
        min_request_interval_sec: float = 0.35,
        timeout_sec: int = 25,
        transport: Optional[Callable[[str, Dict[str, str]], Tuple[int, Dict[str, str], Dict[str, Any]]]] = None,
    ):
        self.api_key = (api_key or "").strip()
        self.cache_path = Path(cache_path) if cache_path else None
        self.max_daily_requests = max(1, int(max_daily_requests))
        self.min_request_interval_sec = float(min_request_interval_sec)
        self.timeout_sec = int(timeout_sec)
        self._transport = transport

        self.requests_made_this_run: int = 0
        self.last_daily_remaining: Optional[int] = None
        self.last_pagination_meta: Dict[str, Any] = {'complete': True, 'fetched_pages': 0, 'total_pages': 0, 'truncated_pages': 0, 'quota_stopped': False}
        self.last_minute_remaining: Optional[int] = None
        self._last_call_ts: float = 0.0

    def _default_transport(
        self, full_url: str, headers: Dict[str, str]
    ) -> Tuple[int, Dict[str, str], Dict[str, Any]]:
        req = urllib.request.Request(full_url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                status = resp.getcode()
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                body = json.loads(resp.read().decode("utf-8"))
                return status, resp_headers, body
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            raise APIFootballError(f"HTTP {e.code} calling {full_url}: {raw[:300]}") from e
        except urllib.error.URLError as e:
            raise APIFootballError(f"Network error calling {full_url}: {e}") from e

    def get(self, endpoint: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if not self.api_key and self._transport is None:
            raise APIFootballError(
                "未配置 API-Football 密钥。请在 config.json 中填写 api_key 或设置环境变量 API_FOOTBALL_KEY。"
            )
        if self.requests_made_this_run >= self.max_daily_requests:
            raise APIFootballError(
                f"已达到本次运行安全请求上限 ({self.max_daily_requests})，自动停止以保护配额。"
            )
        if self.last_daily_remaining is not None and self.last_daily_remaining <= 2:
            raise APIFootballError(
                f"今日 API 剩余配额仅剩 {self.last_daily_remaining} 次，自动暂停以防止超额封禁。"
            )

        # Polite per-minute throttle
        if self._transport is None:
            elapsed = time.monotonic() - self._last_call_ts
            wait_sec = self.min_request_interval_sec - elapsed
            if self.last_minute_remaining is not None and self.last_minute_remaining <= 2:
                wait_sec = max(wait_sec, 6.0)
            if wait_sec > 0:
                time.sleep(wait_sec)

        clean_params = {k: str(v) for k, v in (params or {}).items() if v is not None and str(v) != ""}
        qs = urllib.parse.urlencode(clean_params)
        path = endpoint if endpoint.startswith("/") else f"/{endpoint}"
        full_url = f"{BASE_URL}{path}" + (f"?{qs}" if qs else "")
        headers = {"x-apisports-key": self.api_key}

        fn = self._transport or self._default_transport
        status, resp_headers, payload = fn(full_url, headers)
        self._last_call_ts = time.monotonic()
        self.requests_made_this_run += 1

        # Parse rate-limit headers (case-insensitive)
        low_h = {k.lower(): v for k, v in resp_headers.items()}
        if "x-ratelimit-requests-remaining" in low_h:
            try:
                self.last_daily_remaining = int(low_h["x-ratelimit-requests-remaining"])
            except ValueError:
                pass
        if "x-ratelimit-remaining" in low_h:
            try:
                self.last_minute_remaining = int(low_h["x-ratelimit-remaining"])
            except ValueError:
                pass

        if status == 429:
            raise APIFootballError("触发 API-Football 429 速率限制，请降低轮询频率。")
        if status >= 400:
            raise APIFootballError(f"API-Football 返回异常状态码 HTTP {status}")

        errors = payload.get("errors")
        if errors:
            if isinstance(errors, dict) and len(errors) > 0:
                raise APIFootballError(f"API-Football 错误: {json.dumps(errors, ensure_ascii=False)}")
            if isinstance(errors, list) and len(errors) > 0:
                raise APIFootballError(f"API-Football 错误: {errors}")

        return payload

    def get_all_pages(
        self,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        max_pages: int = 20,
    ) -> List[Dict[str, Any]]:
        """Automatically iterates `paging.current < paging.total` (essential for `/odds`)."""
        all_items: List[Dict[str, Any]] = []
        base_params = dict(params or {})
        page = 1
        tot = 1
        fetched = 0
        quota_stopped = False
        while page <= max_pages:
            req_params = dict(base_params)
            if page > 1:
                req_params["page"] = page
            try:
                payload = self.get(endpoint, req_params)
            except APIFootballError as exc:
                if "quota" in str(exc).lower() or "limit" in str(exc).lower():
                    quota_stopped = True
                    break
                raise
            fetched += 1
            resp = payload.get("response") or []
            if isinstance(resp, list):
                all_items.extend(resp)
            paging = payload.get("paging") or {}
            cur = int(paging.get("current") or page)
            tot = int(paging.get("total") or 1)
            if cur >= tot or not resp:
                break
            page += 1
        truncated = max(0, tot - fetched)
        self.last_pagination_meta = {
            "complete": (truncated == 0 and not quota_stopped),
            "fetched_pages": fetched,
            "total_pages": tot,
            "truncated_pages": truncated,
            "quota_stopped": quota_stopped,
        }
        return all_items

    # ------------------------------------------------------------------
    # Reference endpoints (/odds/bookmakers, /odds/bets) with 24h cache
    # ------------------------------------------------------------------
    def load_or_fetch_references(self, force_refresh: bool = False) -> Dict[str, Any]:
        if not force_refresh and self.cache_path and self.cache_path.exists():
            try:
                cached = json.loads(self.cache_path.read_text(encoding="utf-8"))
                fetched_at = datetime.fromisoformat(cached["fetched_at_utc"].replace("Z", "+00:00"))
                if datetime.now(timezone.utc) - fetched_at < timedelta(hours=24):
                    return cached
            except Exception:
                pass

        bookmakers = self.get("/odds/bookmakers").get("response") or []
        prematch_bets = self.get("/odds/bets").get("response") or []

        bm_by_canonical: Dict[str, Dict[str, Any]] = {}
        for bm in bookmakers:
            if not isinstance(bm, dict) or not bm.get("id"):
                continue
            canon = normalize_bookmaker_name(str(bm.get("name") or ""))
            if canon not in bm_by_canonical:
                bm_by_canonical[canon] = {"id": int(bm["id"]), "raw_name": bm.get("name"), "canonical": canon}

        bet_ids: Dict[str, Optional[int]] = {"1X2": None, "OU": None, "AH": None}
        for b in prematch_bets:
            if not isinstance(b, dict) or not b.get("id"):
                continue
            bname = str(b.get("name") or "").strip().lower()
            for key, patterns in PREMATCH_BET_PATTERNS.items():
                if bet_ids[key] is None and bname in patterns:
                    bet_ids[key] = int(b["id"])

        ref = {
            "fetched_at_utc": datetime.now(timezone.utc).isoformat(),
            "bookmakers_total": len(bookmakers),
            "bookmakers_mapped": bm_by_canonical,
            "prematch_bet_ids": bet_ids,
            "m0_six_present": sorted([b for b in M0_SIX_BOOKS if b in bm_by_canonical]),
            "m0_six_missing": sorted([b for b in M0_SIX_BOOKS if b not in bm_by_canonical]),
            "crown_present": "Crown" in bm_by_canonical,
            "pinnacle_present": "Pinnacle" in bm_by_canonical,
        }
        if self.cache_path:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_text(json.dumps(ref, ensure_ascii=False, indent=2), encoding="utf-8")
        return ref

    # ------------------------------------------------------------------
    # Fixtures & Pre-Match Odds Queries
    # ------------------------------------------------------------------
    def fetch_fixtures_by_date(
        self, date_ymd: str, league_id: Optional[int] = None, season: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"date": date_ymd, "timezone": "UTC"}
        if league_id is not None:
            params["league"] = int(league_id)
        if season is not None:
            params["season"] = int(season)
        return self.get("/fixtures", params).get("response") or []

    def fetch_fixtures_by_ids(self, fixture_ids: List[int]) -> List[Dict[str, Any]]:
        """Batch fetch up to 20 fixture IDs per call (official API-Football v3 limit)."""
        out: List[Dict[str, Any]] = []
        unique_ids = sorted({int(x) for x in fixture_ids})
        for i in range(0, len(unique_ids), 20):
            chunk = unique_ids[i : i + 20]
            ids_str = "-".join(str(x) for x in chunk)
            resp = self.get("/fixtures", {"ids": ids_str}).get("response") or []
            out.extend(resp)
        return out

    def fetch_prematch_odds(
        self,
        date_ymd: Optional[str] = None,
        fixture_id: Optional[int] = None,
        league_id: Optional[int] = None,
        season: Optional[int] = None,
        max_pages: int = 15,
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {}
        if date_ymd:
            params["date"] = date_ymd
        if fixture_id is not None:
            params["fixture"] = int(fixture_id)
        if league_id is not None:
            params["league"] = int(league_id)
        if season is not None:
            params["season"] = int(season)
        return self.get_all_pages("/odds", params, max_pages=max_pages)


# ----------------------------------------------------------------------
# Parsers: API-Football v3 JSON -> Structured Quotes & 90-Min Scores
# ----------------------------------------------------------------------
def parse_fixture_record(item: Dict[str, Any]) -> Dict[str, Any]:
    fix = item.get("fixture") or {}
    lg = item.get("league") or {}
    teams = item.get("teams") or {}
    score = item.get("score") or {}
    ft = score.get("fulltime") or {}
    status = fix.get("status") or {}

    fid = int(fix["id"])
    ts = fix.get("timestamp")
    date_iso = fix.get("date") or ""
    if ts is not None:
        ko_utc = datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()
    else:
        ko_utc = datetime.fromisoformat(date_iso.replace("Z", "+00:00")).astimezone(timezone.utc).isoformat()

    home_name = str((teams.get("home") or {}).get("name") or "").strip()
    away_name = str((teams.get("away") or {}).get("name") or "").strip()

    return {
        "fixture_id": fid,
        "league_id": int(lg.get("id") or 0),
        "league_name": str(lg.get("name") or "").strip(),
        "country": str(lg.get("country") or "").strip(),
        "season": int(lg.get("season") or 0),
        "home_team": home_name,
        "away_team": away_name,
        "match_name": f"{home_name} vs {away_name}",
        "kickoff_iso": ko_utc,
        "kickoff_ts": int(ts) if ts is not None else int(datetime.fromisoformat(ko_utc).timestamp()),
        "status_short": str(status.get("short") or "NS").strip().upper(),
        # CRITICAL: Use ONLY score.fulltime (official 90-min regular time) for settlement!
        "ft_home": ft.get("home") if isinstance(ft.get("home"), int) else None,
        "ft_away": ft.get("away") if isinstance(ft.get("away"), int) else None,
    }


def parse_odds_response_item(
    item: Dict[str, Any], captured_utc_iso: str
) -> List[Dict[str, Any]]:
    """
    Parse one item from API-Football `/odds` response into normalized quote snapshots:
      - market='1X2' (Match Winner)
      - market='OU'  (Goals Over/Under: ALL valid lines including direct 2.5 and balanced main line)
      - market='AH'  (Asian Handicap: home-perspective lines, e.g. -0.5 means home gives 0.5)
    """
    fix = item.get("fixture") or {}
    if not fix.get("id"):
        return []
    fid = int(fix["id"])
    raw_update = str(item.get("update") or "").strip()
    if raw_update:
        try:
            api_update_iso = datetime.fromisoformat(raw_update.replace("Z", "+00:00")).astimezone(timezone.utc).isoformat()
        except ValueError:
            api_update_iso = captured_utc_iso
    else:
        api_update_iso = captured_utc_iso

    out: List[Dict[str, Any]] = []
    for bm in item.get("bookmakers") or []:
        bm_name = normalize_bookmaker_name(str(bm.get("name") or ""))
        if not bm_name:
            continue
        for bet in bm.get("bets") or []:
            bname = str(bet.get("name") or "").strip().lower()
            vals = bet.get("values") or []

            # 1) Match Winner (1X2)
            if bname in ("match winner", "1x2"):
                h_odd = d_odd = a_odd = None
                for v in vals:
                    lbl = str(v.get("value") or "").strip().lower()
                    odd = _safe_float(v.get("odd"))
                    if lbl == "home":
                        h_odd = odd
                    elif lbl == "draw":
                        d_odd = odd
                    elif lbl == "away":
                        a_odd = odd
                if h_odd and d_odd and a_odd:
                    out.append({
                        "fixture_id": fid,
                        "bookmaker": bm_name,
                        "market": "1X2",
                        "line": "",
                        "home_or_over": f"{h_odd:.4f}",
                        "draw": f"{d_odd:.4f}",
                        "away_or_under": f"{a_odd:.4f}",
                        "is_main_line": 1,
                        "api_update_iso": api_update_iso,
                        "captured_utc_iso": captured_utc_iso,
                    })

            # 2) Goals Over/Under (OU)
            elif bname == "goals over/under":
                by_line: Dict[float, Dict[str, float]] = {}
                for v in vals:
                    m = _OU_RE.match(str(v.get("value") or "").strip())
                    odd = _safe_float(v.get("odd"))
                    if not m or odd is None:
                        continue
                    side = m.group(1).lower()
                    line_val = float(m.group(2))
                    if not _is_quarter_step(line_val):
                        continue
                    by_line.setdefault(line_val, {})[side] = odd

                valid_pairs = [
                    (ln, pair["over"], pair["under"])
                    for ln, pair in by_line.items()
                    if "over" in pair and "under" in pair
                ]
                if not valid_pairs:
                    continue
                # Balanced main line = line with smallest |over_odd - under_odd|
                main_line = min(valid_pairs, key=lambda x: (abs(x[1] - x[2]), abs(x[0] - 2.5)))[0]
                for ln, ov, un in valid_pairs:
                    out.append({
                        "fixture_id": fid,
                        "bookmaker": bm_name,
                        "market": "OU",
                        "line": f"{ln:g}",
                        "home_or_over": f"{ov:.4f}",
                        "draw": "",
                        "away_or_under": f"{un:.4f}",
                        "is_main_line": 1 if abs(ln - main_line) < 1e-9 else 0,
                        "api_update_iso": api_update_iso,
                        "captured_utc_iso": captured_utc_iso,
                    })

            # 3) Asian Handicap (AH) - home perspective line H (Home -0.5 paired with Away +0.5)
            elif bname == "asian handicap":
                home_by_h: Dict[float, float] = {}
                away_by_h: Dict[float, float] = {}
                for v in vals:
                    m = _AH_RE.match(str(v.get("value") or "").strip())
                    odd = _safe_float(v.get("odd"))
                    if not m or odd is None:
                        continue
                    side = m.group(1).lower()
                    raw_h = float(m.group(2))
                    if not _is_quarter_step(raw_h):
                        continue
                    if side == "home":
                        home_by_h[raw_h] = odd
                    else:
                        # Away +0.5 corresponds to Home -0.5
                        home_equiv = -raw_h if abs(raw_h) > 1e-9 else 0.0
                        away_by_h[home_equiv] = odd

                valid_ah = [
                    (h_val, home_by_h[h_val], away_by_h[h_val])
                    for h_val in home_by_h
                    if h_val in away_by_h
                ]
                if not valid_ah:
                    continue
                main_h = min(valid_ah, key=lambda x: abs(x[1] - x[2]))[0]
                for h_val, h_odd, a_odd in valid_ah:
                    out.append({
                        "fixture_id": fid,
                        "bookmaker": bm_name,
                        "market": "AH",
                        "line": f"{h_val:g}",
                        "home_or_over": f"{h_odd:.4f}",
                        "draw": "",
                        "away_or_under": f"{a_odd:.4f}",
                        "is_main_line": 1 if abs(h_val - main_h) < 1e-9 else 0,
                        "api_update_iso": api_update_iso,
                        "captured_utc_iso": captured_utc_iso,
                    })

    return out
