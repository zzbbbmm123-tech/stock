"""Web server for 港股 K 線相似度比對系統 (Cloud-ready, pure Python 3.12 stdlib)."""

import datetime as dt
import json
import os
import sys
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

from market_data import MarketDataCache, subtract_months
from sheet_loader import BreakoutSheetDB, COLUMN_LABELS, parse_sheet_date
from similarity import compute_similarity, extract_features

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE_DIR, "data_cache"))
os.makedirs(DATA_DIR, exist_ok=True)

DEFAULT_XLSX = os.path.join(BASE_DIR, "breakout_records.xlsx")
UPLOADED_XLSX = os.path.join(DATA_DIR, "breakout_records.xlsx")
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "7860"))


def _active_xlsx_path() -> str:
    if os.path.exists(UPLOADED_XLSX):
        return UPLOADED_XLSX
    return DEFAULT_XLSX


class AppState:
    def __init__(self) -> None:
        self.db_lock = threading.Lock()
        self.db = BreakoutSheetDB(_active_xlsx_path())
        self.market = MarketDataCache(DATA_DIR)
        self.feat_lock = threading.Lock()
        self.feature_cache: Dict[Tuple[str, str], Optional[Dict[str, List[float]]]] = {}

        self.preload_lock = threading.Lock()
        self.preload_state: Dict[str, Any] = {
            "running": False,
            "done": 0,
            "total": 0,
            "failed": 0,
            "current": "",
            "message": "",
        }

    def replace_sheet_bytes(self, raw: bytes) -> Dict[str, Any]:
        tmp_path = UPLOADED_XLSX + ".tmp"
        with open(tmp_path, "wb") as f:
            f.write(raw)
        try:
            new_db = BreakoutSheetDB(tmp_path)
            if not new_db.records:
                raise ValueError("試算表內找不到有效記錄（請確認包含 Master 及 股票編號 分頁）")
            os.replace(tmp_path, UPLOADED_XLSX)
            new_db.xlsx_path = UPLOADED_XLSX
            with self.db_lock:
                self.db = new_db
            with self.feat_lock:
                self.feature_cache.clear()
            return {
                "ok": True,
                "total_records": len(new_db.records),
                "total_stocks": len(new_db.get_all_unique_tickers()),
                "loaded_at": new_db.loaded_at,
            }
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            raise

    def get_features_cached(self, ticker: str, end_date: str) -> Optional[Dict[str, List[float]]]:
        key = (ticker, end_date)
        with self.feat_lock:
            if key in self.feature_cache:
                return self.feature_cache[key]
        bars = self.market.get_window(ticker, end_date, months=3)
        feat = extract_features(bars) if bars else None
        with self.feat_lock:
            self.feature_cache[key] = feat
        return feat

    def start_preload(self, force_refresh: bool = False) -> bool:
        with self.preload_lock:
            if self.preload_state["running"]:
                return False
            with self.db_lock:
                tickers = ["^HSI"] + self.db.get_all_unique_tickers()
            self.preload_state = {
                "running": True,
                "done": 0,
                "total": len(tickers),
                "failed": 0,
                "current": "準備中...",
                "message": "正在下載歷史股價數據...",
            }

        def run() -> None:
            def on_progress(done: int, total: int, cur: str, failed: int) -> None:
                with self.preload_lock:
                    self.preload_state.update(
                        {"done": done, "total": total, "failed": failed, "current": cur}
                    )

            try:
                res = self.market.prefetch_tickers(
                    tickers,
                    max_workers=8,
                    force_refresh=force_refresh,
                    progress_cb=on_progress,
                )
                with self.preload_lock:
                    self.preload_state.update(
                        {
                            "running": False,
                            "done": res["done"],
                            "total": res["total"],
                            "failed": res["failed"],
                            "current": "",
                            "message": f"完成！已快取 {res['done'] - res['failed']} / {res['total']} 隻",
                        }
                    )
            except Exception as e:
                with self.preload_lock:
                    self.preload_state.update({"running": False, "message": f"下載中斷: {e}"})

        threading.Thread(target=run, daemon=True).start()
        return True

    def get_chart_pair(
        self,
        ticker: str,
        end_date: str,
        after_trading_days: int = 0,
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        stock_bars = self.market.get_window(
            ticker, end_date, months=3, after_trading_days=after_trading_days, force_refresh=force_refresh
        )
        hsi_after = after_trading_days + 5 if after_trading_days > 0 else 0
        hsi_bars = self.market.get_window(
            "^HSI", end_date, months=3, after_trading_days=hsi_after, force_refresh=force_refresh
        )
        hsi_by_date = {b["date"]: b for b in hsi_bars}
        aligned_hsi: List[Optional[Dict[str, Any]]] = []
        last_hsi = None
        for sb in stock_bars:
            d = sb["date"]
            if d in hsi_by_date:
                last_hsi = hsi_by_date[d]
                aligned_hsi.append(last_hsi)
            elif last_hsi is not None:
                aligned_hsi.append({**last_hsi, "date": d, "pct": 0.0})
            else:
                aligned_hsi.append(None)
        after_cnt = sum(1 for b in stock_bars if b["date"] > end_date)
        with self.db_lock:
            disp_name = self.db.ticker_to_name.get(ticker, ticker)
        return {
            "ticker": ticker,
            "name": disp_name,
            "start_date": subtract_months(end_date, 3),
            "end_date": stock_bars[-1]["date"] if stock_bars else end_date,
            "target_date": end_date,
            "after_days": after_cnt,
            "stock": stock_bars,
            "hsi": aligned_hsi if stock_bars else hsi_bars,
        }


STATE = AppState()


class RequestHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        sys.stderr.write(f"[{dt.datetime.now().strftime('%H:%M:%S')}] {format % args}\n")

    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/health":
            self._send_json({"status": "ok"})
            return

        if path == "/" or path == "/index.html":
            index_path = os.path.join(STATIC_DIR, "index.html")
            if not os.path.exists(index_path):
                self.send_error(HTTPStatus.NOT_FOUND, "index.html not found")
                return
            with open(index_path, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/meta":
            with STATE.db_lock:
                db = STATE.db
                all_tk = db.get_all_unique_tickers()
                dates = [r["date"] for r in db.records]
                filter_meta = db.filter_meta
                stocks = db.get_stock_directory()
                total_records = len(db.records)
                loaded_at = db.loaded_at
            cached = set(STATE.market.get_cached_tickers())
            cached_count = sum(1 for t in all_tk if t in cached)
            # Use Hong Kong time (UTC+8) for default today date on cloud servers
            hk_today = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=8)).date().isoformat()
            self._send_json(
                {
                    "total_records": total_records,
                    "total_stocks": len(all_tk),
                    "cached_stocks": cached_count,
                    "hsi_cached": "^HSI" in cached,
                    "min_date": min(dates) if dates else "",
                    "max_date": max(dates) if dates else "",
                    "loaded_at": loaded_at,
                    "today": hk_today,
                    "filter_groups": filter_meta,
                    "column_labels": COLUMN_LABELS,
                    "stocks": stocks,
                }
            )
            return

        if path == "/api/preload_status":
            with STATE.preload_lock:
                st = dict(STATE.preload_state)
            with STATE.db_lock:
                all_tk = STATE.db.get_all_unique_tickers()
            cached = set(STATE.market.get_cached_tickers())
            st["cached_stocks"] = sum(1 for t in all_tk if t in cached)
            st["total_stocks"] = len(all_tk)
            self._send_json(st)
            return

        if path == "/api/chart":
            ticker_raw = (qs.get("ticker") or [""])[0]
            date_raw = (qs.get("date") or [""])[0]
            after_days = max(0, min(30, int((qs.get("after") or ["0"])[0])))
            force = (qs.get("refresh") or ["0"])[0] == "1"
            with STATE.db_lock:
                ticker, _ = STATE.db.resolve_query_ticker(ticker_raw)
            iso_date = parse_sheet_date(date_raw)
            if not ticker or not iso_date:
                self._send_json({"error": "無效的股票編號或日期"}, status=400)
                return
            try:
                pair = STATE.get_chart_pair(
                    ticker, iso_date, after_trading_days=after_days, force_refresh=force
                )
                self._send_json(pair)
            except Exception as e:
                self._send_json({"error": str(e)}, status=500)
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not Found")

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/filter_count":
            body = self._read_json()
            filters = body.get("filters") or {}
            try:
                with STATE.db_lock:
                    filtered = STATE.db.filter_records(filters)
                    total_records = len(STATE.db.records)
            except ValueError as e:
                self._send_json({"error": str(e)}, status=400)
                return
            uniq_tk = set(r["ticker"] for r in filtered)
            cached = set(STATE.market.get_cached_tickers())
            uncached = sum(1 for t in uniq_tk if t not in cached)
            self._send_json(
                {
                    "matched_records": len(filtered),
                    "total_records": total_records,
                    "unique_stocks": len(uniq_tk),
                    "uncached_stocks": uncached,
                }
            )
            return

        if path == "/api/preload":
            body = self._read_json()
            force = bool(body.get("force_refresh", False))
            started = STATE.start_preload(force_refresh=force)
            self._send_json({"started": started})
            return

        if path == "/api/upload_sheet":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > 50 * 1024 * 1024:
                    self._send_json({"error": "檔案大小無效（上限 50MB）"}, status=400)
                    return
                raw = self.rfile.read(length)
                res = STATE.replace_sheet_bytes(raw)
                self._send_json(res)
            except Exception as e:
                self._send_json({"error": f"匯入失敗：{e}"}, status=400)
            return

        if path == "/api/search":
            t0 = time.time()
            body = self._read_json()
            date_raw = (body.get("date") or "").strip()
            stock_raw = (body.get("ticker") or "").strip()
            mode = body.get("mode") or "composite"
            top_n = max(5, min(200, int(body.get("top_n") or 50)))
            filters = body.get("filters") or {}
            exclude_same = bool(body.get("exclude_same_day", False))

            iso_date = parse_sheet_date(date_raw)
            if not iso_date:
                self._send_json({"error": "請輸入有效日期（例如 2026-11-27 或 2026,11,27）"}, status=400)
                return

            with STATE.db_lock:
                ticker, display_name = STATE.db.resolve_query_ticker(stock_raw)
            if not ticker:
                self._send_json({"error": f"找不到股票編號或名稱：「{stock_raw}」"}, status=400)
                return

            hk_today = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=8)).date().isoformat()
            is_today = iso_date >= hk_today

            try:
                query_chart = STATE.get_chart_pair(ticker, iso_date, after_trading_days=0, force_refresh=is_today)
            except Exception as e:
                self._send_json({"error": f"無法獲取 {ticker} 數據：{e}"}, status=500)
                return

            query_bars = query_chart["stock"]
            if len(query_bars) < 15:
                self._send_json(
                    {
                        "error": f"{ticker} ({display_name}) 於 {iso_date} 前三個月內交易日不足（僅 {len(query_bars)} 日），無法計算相似度。"
                    },
                    status=400,
                )
                return

            query_feat = extract_features(query_bars)
            if not query_feat:
                self._send_json({"error": "無法擷取目標個股 K 線特徵"}, status=500)
                return

            try:
                with STATE.db_lock:
                    candidates = STATE.db.filter_records(filters)
                    all_tk = STATE.db.get_all_unique_tickers()
            except ValueError as e:
                self._send_json({"error": f"篩選條件格式錯誤：{e}"}, status=400)
                return

            if not candidates:
                self._send_json(
                    {
                        "query": {
                            "ticker": ticker,
                            "name": display_name,
                            "date": iso_date,
                            "chart": query_chart,
                        },
                        "matched_total": 0,
                        "evaluated": 0,
                        "skipped": 0,
                        "elapsed_sec": round(time.time() - t0, 2),
                        "results": [],
                    }
                )
                return

            needed_tickers = sorted(set(r["ticker"] for r in candidates))
            STATE.market.prefetch_tickers(["^HSI"] + needed_tickers, max_workers=10)

            scored = []
            skipped = 0
            for rec in candidates:
                if exclude_same and rec["ticker"] == ticker and rec["date"] == iso_date:
                    continue
                feat = STATE.get_features_cached(rec["ticker"], rec["date"])
                if not feat:
                    skipped += 1
                    continue
                score, sub = compute_similarity(query_feat, feat, mode=mode)
                scored.append((score, sub, rec))

            scored.sort(key=lambda x: x[0], reverse=True)
            top_items = []
            for rank, (score, sub, rec) in enumerate(scored[:top_n], start=1):
                top_items.append(
                    {
                        "rank": rank,
                        "similarity": score,
                        "sub_scores": sub,
                        "id": rec["id"],
                        "date": rec["date"],
                        "date_raw": rec["date_raw"],
                        "stock_name": rec["stock_name"],
                        "ticker": rec["ticker"],
                        "cols": rec["cols"],
                    }
                )

            cached_now = set(STATE.market.get_cached_tickers())
            self._send_json(
                {
                    "query": {
                        "ticker": ticker,
                        "name": display_name,
                        "date": iso_date,
                        "chart": query_chart,
                    },
                    "matched_total": len(candidates),
                    "evaluated": len(scored),
                    "skipped": skipped,
                    "elapsed_sec": round(time.time() - t0, 2),
                    "cached_stocks": sum(1 for t in all_tk if t in cached_now),
                    "total_stocks": len(all_tk),
                    "results": top_items,
                }
            )
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not Found")


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), RequestHandler)
    print("=" * 60, flush=True)
    print(f"港股 K 線相似度比對系統（網頁版）已啟動: http://{HOST}:{PORT}", flush=True)
    print(f"已載入記錄: {len(STATE.db.records)} 筆 ({len(STATE.db.get_all_unique_tickers())} 隻港股)", flush=True)
    print("=" * 60, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n伺服器已停止。", flush=True)
        server.server_close()


if __name__ == "__main__":
    main()
