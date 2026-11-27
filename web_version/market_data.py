"""Yahoo Finance Chart API v8 client, SQLite cache, and technical indicators (EMA10, EMA20, KDJ)."""

import calendar
import datetime as dt
import json
import os
import sqlite3
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Dict, List, Optional, Tuple

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# Fetch from late 2023 so 2024-03-18 records have >3 months + EMA/KDJ warm-up bars
DEFAULT_HISTORY_START = "2023-09-01"


def _build_ssl_context() -> ssl.SSLContext:
    """Build an SSL context using macOS system CA bundle (fixes python.org 3.12 cert error)."""
    try:
        import certifi  # type: ignore
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        pass
    for ca_path in (
        "/etc/ssl/cert.pem",
        "/private/etc/ssl/cert.pem",
        "/opt/homebrew/etc/openssl@3/cert.pem",
        "/usr/local/etc/openssl@3/cert.pem",
    ):
        if os.path.exists(ca_path):
            try:
                return ssl.create_default_context(cafile=ca_path)
            except Exception:
                pass
    return ssl.create_default_context()


def subtract_months(date_str: str, months: int = 3) -> str:
    """Subtract calendar months from 'YYYY-MM-DD' cleanly."""
    d = dt.date.fromisoformat(date_str)
    y = d.year
    m = d.month - months
    while m <= 0:
        m += 12
        y -= 1
    last_day = calendar.monthrange(y, m)[1]
    return dt.date(y, m, min(d.day, last_day)).isoformat()


def compute_indicators(bars: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Compute EMA10, EMA20, KDJ(9,3,3), and daily pct_change on full sorted daily OHLCV bars."""
    if not bars:
        return []

    out: List[Dict[str, Any]] = []
    alpha10 = 2.0 / (10.0 + 1.0)
    alpha20 = 2.0 / (20.0 + 1.0)
    ema10: Optional[float] = None
    ema20: Optional[float] = None

    k_val = 50.0
    d_val = 50.0
    prev_close: Optional[float] = None

    highs: List[float] = []
    lows: List[float] = []

    for i, b in enumerate(bars):
        o = float(b["open"])
        h = float(b["high"])
        l = float(b["low"])
        c = float(b["close"])
        v = float(b["volume"])

        highs.append(h)
        lows.append(l)

        # EMA10 & EMA20
        if ema10 is None:
            ema10 = c
            ema20 = c
        else:
            ema10 = c * alpha10 + ema10 * (1.0 - alpha10)
            ema20 = c * alpha20 + ema20 * (1.0 - alpha20)

        # KDJ (9, 3, 3)
        start_idx = max(0, i - 8)
        h9 = max(highs[start_idx : i + 1])
        l9 = min(lows[start_idx : i + 1])
        if h9 > l9:
            rsv = (c - l9) / (h9 - l9) * 100.0
        else:
            rsv = 50.0
        k_val = (2.0 / 3.0) * k_val + (1.0 / 3.0) * rsv
        d_val = (2.0 / 3.0) * d_val + (1.0 / 3.0) * k_val
        j_val = 3.0 * k_val - 2.0 * d_val

        pct = ((c - prev_close) / prev_close * 100.0) if (prev_close and prev_close > 0) else 0.0
        prev_close = c

        out.append(
            {
                "date": b["date"],
                "open": round(o, 4),
                "high": round(h, 4),
                "low": round(l, 4),
                "close": round(c, 4),
                "volume": int(round(v)),
                "pct": round(pct, 2),
                "ema10": round(ema10, 4),
                "ema20": round(ema20, 4),
                "k": round(k_val, 2),
                "d": round(d_val, 2),
                "j": round(j_val, 2),
            }
        )
    return out


class MarketDataCache:
    """SQLite-backed daily OHLCV cache with Yahoo Finance v8 fetcher."""

    def __init__(self, cache_dir: str):
        os.makedirs(cache_dir, exist_ok=True)
        self.db_path = os.path.join(cache_dir, "market_cache.db")
        self._lock = threading.Lock()
        self._mem_cache: Dict[str, List[Dict[str, Any]]] = {}
        self._ssl_ctx = _build_ssl_context()
        self._init_db()

    def _init_db(self) -> None:
        with self._lock, sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS prices (
                    ticker TEXT PRIMARY KEY,
                    updated_at TEXT NOT NULL,
                    max_date TEXT,
                    bars_json TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def get_cached_tickers(self) -> List[str]:
        with self._lock, sqlite3.connect(self.db_path) as conn:
            rows = conn.execute("SELECT ticker FROM prices").fetchall()
        return [r[0] for r in rows]

    def _load_from_db(self, ticker: str) -> Optional[Tuple[str, str, List[Dict[str, Any]]]]:
        with self._lock, sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT updated_at, max_date, bars_json FROM prices WHERE ticker = ?",
                (ticker,),
            ).fetchone()
        if not row:
            return None
        return row[0], row[1] or "", json.loads(row[2])

    def _save_to_db(self, ticker: str, bars: List[Dict[str, Any]]) -> None:
        now_s = dt.datetime.now().isoformat(timespec="seconds")
        max_date = bars[-1]["date"] if bars else ""
        payload = json.dumps(bars, separators=(",", ":"))
        with self._lock, sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO prices (ticker, updated_at, max_date, bars_json)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(ticker) DO UPDATE SET
                    updated_at = excluded.updated_at,
                    max_date = excluded.max_date,
                    bars_json = excluded.bars_json
                """,
                (ticker, now_s, max_date, payload),
            )
            conn.commit()
        self._mem_cache[ticker] = bars

    @staticmethod
    def _to_tencent_symbol(ticker: str) -> Optional[str]:
        """Convert '0914.HK' -> 'hk00914', '^HSI' -> 'hkHSI'."""
        t = ticker.strip().upper()
        if t == "^HSI":
            return "hkHSI"
        if t.endswith(".HK"):
            code = t[:-3]
            if code.isdigit():
                return "hk" + code.zfill(5)
        return None

    def _fetch_tencent_window(self, sym: str, start_date: str, end_date: str) -> Dict[str, Dict[str, Any]]:
        url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,{start_date},{end_date},640,qfq"
        req = urllib.request.Request(
            url,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=15, context=self._ssl_ctx) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        node = (data.get("data") or {}).get(sym) or {}
        rows = node.get("qfqday") or node.get("day") or []
        by_date: Dict[str, Dict[str, Any]] = {}
        for item in rows:
            if not isinstance(item, list) or len(item) < 6:
                continue
            d_str = str(item[0]).strip()
            try:
                # Tencent format: [date, open, close, high, low, volume, ...]
                o = float(item[1])
                c = float(item[2])
                h = float(item[3])
                l = float(item[4])
                v = float(item[5])
            except (ValueError, TypeError):
                continue
            if c <= 0:
                continue
            by_date[d_str] = {
                "date": d_str,
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": v,
            }

        # Merge real-time / intraday today's bar from `qt` field (Tencent's `day` omits intraday bar before EOD settlement)
        qt = (node.get("qt") or {}).get(sym)
        if isinstance(qt, list) and len(qt) >= 36:
            ts_raw = str(qt[30]).strip()
            d_part = ts_raw.split(" ")[0].replace("/", "-")
            if len(d_part) == 10 and d_part[4] == "-" and d_part[7] == "-":
                if start_date <= d_part <= end_date:
                    try:
                        q_c = float(qt[3])
                        q_o = float(qt[5])
                        q_h = float(qt[33])
                        q_l = float(qt[34])
                        q_v = float(qt[6])
                        if q_o > 0 and q_c > 0 and q_h > 0 and q_l > 0:
                            by_date[d_part] = {
                                "date": d_part,
                                "open": q_o,
                                "high": max(q_h, q_o, q_c),
                                "low": min(q_l, q_o, q_c),
                                "close": q_c,
                                "volume": q_v,
                            }
                    except (ValueError, TypeError):
                        pass
        return by_date

    def _fetch_tencent(
        self, ticker: str, start_date: str = DEFAULT_HISTORY_START, end_date: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Fetch full daily OHLCV from Tencent Finance HK API (fast, no Yahoo 429 rate-limits)."""
        sym = self._to_tencent_symbol(ticker)
        if not sym:
            return []
        end_s = end_date or (dt.date.today() + dt.timedelta(days=1)).isoformat()
        windows = [(start_date, "2025-06-30"), ("2025-06-01", end_s)]
        merged: Dict[str, Dict[str, Any]] = {}
        last_err: Optional[Exception] = None
        for w_start, w_end in windows:
            if w_start > end_s:
                continue
            for attempt in range(3):
                try:
                    part = self._fetch_tencent_window(sym, w_start, min(w_end, end_s))
                    merged.update(part)
                    break
                except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError) as e:
                    last_err = e
                    time.sleep(0.4 * (attempt + 1))
        if not merged and last_err:
            raise RuntimeError(f"Tencent 數據源失敗: {last_err}")
        sorted_raw = [merged[k] for k in sorted(merged.keys())]
        return compute_indicators(sorted_raw)

    def _fetch_yahoo_v8(
        self, ticker: str, start_date: str = DEFAULT_HISTORY_START, end_date: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Fallback: fetch daily OHLCV from Yahoo Finance Chart API v8."""
        start_dt = dt.datetime.strptime(start_date, "%Y-%m-%d")
        if end_date:
            end_dt = dt.datetime.strptime(end_date, "%Y-%m-%d") + dt.timedelta(days=2)
        else:
            end_dt = dt.datetime.now() + dt.timedelta(days=2)

        p1 = int(start_dt.timestamp())
        p2 = int(end_dt.timestamp())
        encoded = urllib.parse.quote(ticker, safe="")
        urls = [
            f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}?period1={p1}&period2={p2}&interval=1d&events=history",
            f"https://query2.finance.yahoo.com/v8/finance/chart/{encoded}?period1={p1}&period2={p2}&interval=1d&events=history",
        ]

        last_err = None
        for attempt in range(3):
            url = urls[attempt % len(urls)]
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "application/json",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=15, context=self._ssl_ctx) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                result = data.get("chart", {}).get("result")
                if not result:
                    return []
                r0 = result[0]
                timestamps = r0.get("timestamp") or []
                quote = (r0.get("indicators", {}).get("quote") or [{}])[0]
                opens = quote.get("open") or []
                highs = quote.get("high") or []
                lows = quote.get("low") or []
                closes = quote.get("close") or []
                volumes = quote.get("volume") or []

                hk_tz = dt.timezone(dt.timedelta(hours=8))
                by_date: Dict[str, Dict[str, Any]] = {}
                for i, ts in enumerate(timestamps):
                    if i >= len(closes) or closes[i] is None:
                        continue
                    o = opens[i] if i < len(opens) and opens[i] is not None else closes[i]
                    h = highs[i] if i < len(highs) and highs[i] is not None else max(o, closes[i])
                    l = lows[i] if i < len(lows) and lows[i] is not None else min(o, closes[i])
                    v = volumes[i] if i < len(volumes) and volumes[i] is not None else 0
                    d_str = dt.datetime.fromtimestamp(ts, tz=hk_tz).strftime("%Y-%m-%d")
                    by_date[d_str] = {
                        "date": d_str,
                        "open": float(o),
                        "high": float(h),
                        "low": float(l),
                        "close": float(closes[i]),
                        "volume": float(v),
                    }
                sorted_raw = [by_date[k] for k in sorted(by_date.keys())]
                return compute_indicators(sorted_raw)
            except urllib.error.HTTPError as e:
                last_err = e
                time.sleep(2.0 * (attempt + 1) if e.code == 429 else 0.6 * (attempt + 1))
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
                last_err = e
                time.sleep(0.6 * (attempt + 1))

        raise RuntimeError(f"無法下載 {ticker} 股價資料: {last_err}")

    def _fetch_best(
        self, ticker: str, start_date: str = DEFAULT_HISTORY_START, end_date: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Primary: Tencent Finance HK API; Fallback: Yahoo Finance v8."""
        tc_err: Optional[Exception] = None
        try:
            bars = self._fetch_tencent(ticker, start_date=start_date, end_date=end_date)
            if bars:
                return bars
        except Exception as e:
            tc_err = e
        try:
            return self._fetch_yahoo_v8(ticker, start_date=start_date, end_date=end_date)
        except Exception as yh_err:
            if tc_err:
                raise RuntimeError(f"無法下載 {ticker} 股價資料 (Tencent: {tc_err}; Yahoo: {yh_err})")
            raise

    def get_series(
        self, ticker: str, need_until: Optional[str] = None, force_refresh: bool = False
    ) -> List[Dict[str, Any]]:
        """Return full indicator-enriched daily bars for ticker, fetching/updating if needed."""
        now = dt.datetime.now()
        today_str = now.date().isoformat()
        target_end = min(need_until, today_str) if need_until else today_str
        needs_today_live = bool(need_until and target_end >= today_str)

        if not force_refresh and not needs_today_live and ticker in self._mem_cache:
            bars = self._mem_cache[ticker]
            if bars and (not need_until or bars[-1]["date"] >= target_end):
                return bars

        if not force_refresh:
            cached = self._load_from_db(ticker)
            if cached:
                updated_at, max_date, bars = cached
                if bars:
                    if not need_until:
                        self._mem_cache[ticker] = bars
                        return bars
                    if not needs_today_live and max_date >= target_end:
                        self._mem_cache[ticker] = bars
                        return bars
                    # For today's date, refresh if >60s old unless fetched after 16:15 HKEX close
                    try:
                        upd_dt = dt.datetime.fromisoformat(updated_at)
                        age_sec = (now - upd_dt).total_seconds()
                        closed_today = max_date >= today_str and upd_dt.date() == now.date() and (upd_dt.hour > 16 or (upd_dt.hour == 16 and upd_dt.minute >= 15))
                        is_weekend = now.weekday() >= 5
                        if closed_today or (is_weekend and upd_dt.date() == now.date()) or age_sec < 60:
                            self._mem_cache[ticker] = bars
                            return bars
                    except ValueError:
                        pass

        # Fetch fresh data (Tencent Finance primary, Yahoo Finance fallback)
        bars = self._fetch_best(ticker, start_date=DEFAULT_HISTORY_START)
        if bars:
            self._save_to_db(ticker, bars)
            return bars
        # Fallback to whatever was cached if fetch returned empty
        cached = self._load_from_db(ticker)
        if cached:
            self._mem_cache[ticker] = cached[2]
            return cached[2]
        return []

    def get_window(
        self,
        ticker: str,
        end_date: str,
        months: int = 3,
        after_trading_days: int = 0,
        force_refresh: bool = False,
    ) -> List[Dict[str, Any]]:
        """Return bars in [end_date - months, end_date] plus optional trading days after end_date."""
        need_until = end_date
        if after_trading_days > 0:
            # Add enough calendar days to cover trading days + holidays
            need_dt = dt.date.fromisoformat(end_date) + dt.timedelta(days=after_trading_days * 2 + 7)
            need_until = need_dt.isoformat()
        bars = self.get_series(ticker, need_until=need_until, force_refresh=force_refresh)
        if not bars:
            return []
        start_date = subtract_months(end_date, months)
        before_and_on = [b for b in bars if start_date <= b["date"] <= end_date]
        if after_trading_days > 0:
            after = [b for b in bars if b["date"] > end_date][:after_trading_days]
            return before_and_on + after
        return before_and_on

    def prefetch_tickers(
        self,
        tickers: List[str],
        max_workers: int = 8,
        force_refresh: bool = False,
        progress_cb: Optional[Callable[[int, int, str, int], None]] = None,
    ) -> Dict[str, Any]:
        """Download and cache multiple tickers concurrently."""
        unique = list(dict.fromkeys(tickers))
        total = len(unique)
        done = 0
        failed = 0

        if not force_refresh:
            cached_set = set(self.get_cached_tickers())
            to_fetch = [t for t in unique if t not in cached_set]
            done = total - len(to_fetch)
            if progress_cb:
                progress_cb(done, total, "已跳過快取股票", failed)
        else:
            to_fetch = unique

        if not to_fetch:
            return {"total": total, "done": total, "failed": 0}

        def worker(tk: str) -> Tuple[str, bool]:
            try:
                bars = self.get_series(tk, force_refresh=force_refresh)
                return tk, bool(bars)
            except Exception:
                return tk, False

        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            futs = {ex.submit(worker, tk): tk for tk in to_fetch}
            for fut in as_completed(futs):
                tk, ok = fut.result()
                done += 1
                if not ok:
                    failed += 1
                if progress_cb:
                    progress_cb(done, total, tk, failed)

        return {"total": total, "done": done, "failed": failed}
