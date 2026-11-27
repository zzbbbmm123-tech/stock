"""Parse 個股突破記錄for gemini (breakout_records.xlsx) using Python stdlib only."""

import datetime as dt
import os
import re
import xml.etree.ElementTree as ET
import zipfile
from typing import Any, Dict, List, Optional, Tuple

NS = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"

# Filterable columns requested by the user: A, C-K, Q-Y, AA-AF
FILTER_GROUPS = [
    {
        "id": "group_ck",
        "title": "個股與大市基礎 (A, C – K)",
        "columns": ["A", "C", "D", "E", "F", "G", "H", "I", "J", "K"],
    },
    {
        "id": "group_qy",
        "title": "大市數值與特徵標籤 (Q – Y)",
        "columns": ["Q", "R", "S", "T", "U", "V", "W", "X", "Y"],
    },
    {
        "id": "group_aaaf",
        "title": "長期表現與大市關係 (AA – AF)",
        "columns": ["AA", "AB", "AC", "AD", "AE", "AF"],
    },
]

FILTER_COLUMNS = [c for g in FILTER_GROUPS for c in g["columns"]]

# Numeric / percentage columns among the filterable columns
PERCENT_COLS = {"Q", "R", "S"}
NUMERIC_COLS = {"F", "X", "Y"}
SEARCH_TEXT_COLS = {"AB"}  # Note column has free-form text

# Friendly labels (disambiguate duplicate header names t1/t2/t3)
COLUMN_LABELS = {
    "A": "日期",
    "B": "股票",
    "C": "成交量",
    "D": "個股短期走勢",
    "E": "個股長期走勢",
    "F": "數",
    "G": "大市短期走勢",
    "H": "大市長期走勢",
    "I": "日數",
    "J": "升跌連續數",
    "K": "賺/蝕",
    "L": "P",
    "M": "P0",
    "N": "P1",
    "O": "P5",
    "P": "P0/P1",
    "Q": "H0 (%)",
    "R": "H1 (%)",
    "S": "H5 (%)",
    "T": "Ht3",
    "U": "t1 (特徵)",
    "V": "t2 (特徵)",
    "W": "t3 (特徵)",
    "X": "D (大市KDJ)",
    "Y": "J (大市KDJ)",
    "Z": "賺蝕原因定性",
    "AA": "長期表現",
    "AB": "Note",
    "AC": "大市關係",
    "AD": "t1 (大市關係)",
    "AE": "t2 (大市關係)",
    "AF": "t3 (大市關係)",
    "AG": "t1+",
    "AH": "t2+",
    "AI": "事後補充",
}


def _col_letters(ref: str) -> str:
    return "".join(ch for ch in ref if ch.isalpha())


def normalize_hk_ticker(raw: str) -> Optional[str]:
    """Normalize inputs like '700', '0700', '00700', '0700.HK', '9988' -> '0700.HK' / '9988.HK'."""
    if not raw:
        return None
    s = str(raw).strip().upper()
    if s in ("^HSI", "HSI", "恒生指數", "恒指"):
        return "^HSI"
    s = s.replace(".HK", "").replace("HKG:", "").strip()
    if re.fullmatch(r"\d+(\.0)?", s):
        num = int(float(s))
        if num <= 0:
            return None
        code = str(num).zfill(4)
        return f"{code}.HK"
    return None


def parse_sheet_date(raw: str) -> Optional[str]:
    """Convert '2024,11,19', '2024-11-19', '2024/11/19', or Excel serial number to 'YYYY-MM-DD'."""
    if not raw:
        return None
    s = str(raw).strip()
    m = re.fullmatch(r"(\d{4})[,/\-\.](\d{1,2})[,/\-\.](\d{1,2})", s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return dt.date(y, mo, d).isoformat()
        except ValueError:
            return None
    # Excel serial date fallback
    if re.fullmatch(r"\d+(\.\d+)?", s):
        try:
            serial = int(float(s))
            if 30000 <= serial <= 60000:
                base = dt.date(1899, 12, 30)
                return (base + dt.timedelta(days=serial)).isoformat()
        except ValueError:
            pass
    return None


def _safe_float(val: str) -> Optional[float]:
    if val is None:
        return None
    s = str(val).strip()
    if not s or s in ("#N/A", "#VALUE!", "#DIV/0!", "#REF!", "-"):
        return None
    is_pct = s.endswith("%")
    if is_pct:
        s = s[:-1].strip()
    try:
        v = float(s)
        return v / 100.0 if is_pct else v
    except ValueError:
        return None


def _format_display_val(col: str, raw: str) -> str:
    if not raw:
        return ""
    if col in ("M", "N", "O", "Q", "R", "S"):
        v = _safe_float(raw)
        if v is not None:
            # Excel stores percentage cells as decimals (e.g. 0.0696 -> 6.96%)
            return f"{v * 100:.2f}%"
    if col in ("F", "L", "X", "Y"):
        v = _safe_float(raw)
        if v is not None:
            if abs(v - round(v)) < 1e-6:
                return str(int(round(v)))
            return f"{v:.2f}"
    if col == "P":
        v = _safe_float(raw)
        if v is not None:
            return f"{v:.2f}"
    return raw


class BreakoutSheetDB:
    """In-memory database loaded from breakout_records.xlsx."""

    def __init__(self, xlsx_path: str):
        self.xlsx_path = xlsx_path
        self.records: List[Dict[str, Any]] = []
        self.name_to_ticker: Dict[str, str] = {}
        self.ticker_to_name: Dict[str, str] = {}
        self.filter_meta: List[Dict[str, Any]] = []
        self.loaded_at: str = ""
        self.load()

    def load(self) -> None:
        if not os.path.exists(self.xlsx_path):
            raise FileNotFoundError(f"找不到試算表檔案: {self.xlsx_path}")

        with zipfile.ZipFile(self.xlsx_path) as z:
            sst: List[str] = []
            if "xl/sharedStrings.xml" in z.namelist():
                root = ET.fromstring(z.read("xl/sharedStrings.xml"))
                for si in root.findall("s:si", NS):
                    sst.append("".join(t.text or "" for t in si.findall(".//s:t", NS)))

            wb = ET.fromstring(z.read("xl/workbook.xml"))
            rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
            rid_to_target = {
                r.attrib["Id"]: "xl/" + r.attrib["Target"].lstrip("/") for r in rels
            }
            targets = {
                sh.attrib["name"]: rid_to_target[sh.attrib[REL_NS]]
                for sh in wb.findall(".//s:sheet", NS)
            }

            def parse_sheet(sheet_name: str) -> List[Dict[str, str]]:
                if sheet_name not in targets:
                    return []
                ws = ET.fromstring(z.read(targets[sheet_name]))
                rows_out = []
                for r in ws.findall(".//s:row", NS):
                    d: Dict[str, str] = {}
                    for c in r.findall("s:c", NS):
                        col = _col_letters(c.attrib["r"])
                        t = c.attrib.get("t")
                        v = c.find("s:v", NS)
                        if v is not None and v.text is not None:
                            val = sst[int(v.text)] if t == "s" else v.text
                            d[col] = val.strip()
                    rows_out.append(d)
                return rows_out

            # 1. Build name <-> ticker map from 股票編號
            name_to_ticker: Dict[str, str] = {}
            ticker_to_name: Dict[str, str] = {}
            for r in parse_sheet("股票編號"):
                for code_col, name_col in [("A", "B"), ("E", "F"), ("I", "H"), ("K", "J")]:
                    tk = normalize_hk_ticker(r.get(code_col, ""))
                    nm = r.get(name_col, "").strip()
                    if tk and nm and nm not in ("#N/A", ""):
                        name_to_ticker.setdefault(nm, tk)
                        ticker_to_name.setdefault(tk, nm)

            # 2. Parse Master sheet
            master_rows = parse_sheet("Master")
            records: List[Dict[str, Any]] = []
            for idx, r in enumerate(master_rows[1:], start=2):
                iso_date = parse_sheet_date(r.get("A", ""))
                stock_name = r.get("B", "").strip()
                if not iso_date or not stock_name:
                    continue
                ticker = name_to_ticker.get(stock_name) or normalize_hk_ticker(stock_name)
                if not ticker:
                    continue

                # Store formatted strings + numeric values for fast filtering
                cols_raw: Dict[str, str] = {}
                cols_num: Dict[str, Optional[float]] = {}
                for col in COLUMN_LABELS:
                    raw_val = r.get(col, "")
                    cols_raw[col] = _format_display_val(col, raw_val)
                    if col in PERCENT_COLS:
                        v = _safe_float(raw_val)
                        # Store percentage in percent points (e.g. 1.93 for 1.93%)
                        cols_num[col] = round(v * 100.0, 4) if v is not None else None
                    elif col in NUMERIC_COLS:
                        v = _safe_float(raw_val)
                        cols_num[col] = round(v, 4) if v is not None else None

                records.append(
                    {
                        "id": idx,
                        "date": iso_date,
                        "date_raw": r.get("A", ""),
                        "stock_name": stock_name,
                        "ticker": ticker,
                        "cols": cols_raw,
                        "nums": cols_num,
                    }
                )

        self.name_to_ticker = name_to_ticker
        self.ticker_to_name = ticker_to_name
        self.records = records
        self.filter_meta = self._build_filter_meta()
        self.loaded_at = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def _build_filter_meta(self) -> List[Dict[str, Any]]:
        groups_out = []
        for g in FILTER_GROUPS:
            items = []
            for col in g["columns"]:
                label = COLUMN_LABELS.get(col, col)
                if col == "A":
                    dates = [rec["date"] for rec in self.records if rec.get("date")]
                    items.append(
                        {
                            "col": col,
                            "label": label,
                            "type": "date_range",
                            "min": min(dates) if dates else "",
                            "max": max(dates) if dates else "",
                        }
                    )
                elif col in PERCENT_COLS or col in NUMERIC_COLS:
                    nums = [
                        rec["nums"][col]
                        for rec in self.records
                        if rec["nums"].get(col) is not None
                    ]
                    items.append(
                        {
                            "col": col,
                            "label": label,
                            "type": "percent_range" if col in PERCENT_COLS else "number_range",
                            "min": round(min(nums), 2) if nums else 0,
                            "max": round(max(nums), 2) if nums else 100,
                        }
                    )
                elif col in SEARCH_TEXT_COLS:
                    non_empty = sum(1 for rec in self.records if rec["cols"].get(col))
                    items.append(
                        {
                            "col": col,
                            "label": label,
                            "type": "text",
                            "non_empty_count": non_empty,
                        }
                    )
                else:
                    counts: Dict[str, int] = {}
                    empty_count = 0
                    for rec in self.records:
                        v = rec["cols"].get(col, "")
                        if v:
                            counts[v] = counts.get(v, 0) + 1
                        else:
                            empty_count += 1
                    # Sort by frequency desc then alphabetically
                    options = sorted(counts.keys(), key=lambda x: (-counts[x], x))
                    items.append(
                        {
                            "col": col,
                            "label": label,
                            "type": "multi_select",
                            "options": [{"value": o, "count": counts[o]} for o in options],
                            "empty_count": empty_count,
                        }
                    )
            groups_out.append({"id": g["id"], "title": g["title"], "fields": items})
        return groups_out

    def resolve_query_ticker(self, user_input: str) -> Tuple[Optional[str], str]:
        """Resolve ticker or Chinese stock name -> (ticker, display_name)."""
        s = (user_input or "").strip()
        if not s:
            return None, ""
        # Exact name match
        if s in self.name_to_ticker:
            tk = self.name_to_ticker[s]
            return tk, s
        # Numeric or .HK ticker match
        tk = normalize_hk_ticker(s)
        if tk:
            nm = self.ticker_to_name.get(tk, tk)
            return tk, nm
        # Partial name match
        for nm, t in self.name_to_ticker.items():
            if s.lower() in nm.lower():
                return t, nm
        return None, s

    def filter_records(self, filters: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Filter records based on columns C-K, Q-Y, AA-AF."""
        if not filters:
            return self.records

        matched = []
        for rec in self.records:
            ok = True
            for col, cond in filters.items():
                if col not in FILTER_COLUMNS or cond is None:
                    continue
                if isinstance(cond, list):
                    if not cond:
                        continue
                    val = rec["cols"].get(col, "")
                    # Support special "(空白)" token
                    want_empty = "__EMPTY__" in cond
                    if val == "":
                        if not want_empty:
                            ok = False
                            break
                    elif val not in cond:
                        ok = False
                        break
                elif isinstance(cond, dict):
                    # Column A filter: supports specific dates list ("dates") AND/OR date range ("start"/"end")
                    if col == "A" or "dates" in cond or "start" in cond or "end" in cond:
                        rec_d = rec.get("date", "")
                        dates_raw = cond.get("dates")
                        if dates_raw:
                            if isinstance(dates_raw, str):
                                tokens = [t.strip() for t in re.split(r"[\r\n;\t]+", dates_raw) if t.strip()]
                            else:
                                tokens = [str(t).strip() for t in dates_raw if str(t).strip()]
                            allowed_dates = set()
                            for tok in tokens:
                                iso = parse_sheet_date(tok)
                                if not iso:
                                    raise ValueError(f"日期格式錯誤: {tok}")
                                allowed_dates.add(iso)
                            if allowed_dates and rec_d not in allowed_dates:
                                ok = False
                                break
                        s_raw = (cond.get("start") or "").strip()
                        e_raw = (cond.get("end") or "").strip()
                        s_iso = parse_sheet_date(s_raw) if s_raw else None
                        e_iso = parse_sheet_date(e_raw) if e_raw else None
                        if s_raw and not s_iso:
                            raise ValueError("日期格式錯誤")
                        if e_raw and not e_iso:
                            raise ValueError("日期格式錯誤")
                        if s_iso and rec_d < s_iso:
                            ok = False
                            break
                        if e_iso and rec_d > e_iso:
                            ok = False
                            break
                    # Range filter: {"min": ..., "max": ...} or text filter {"text": ..., "non_empty_only": ...}
                    elif "min" in cond or "max" in cond:
                        cmin = cond.get("min")
                        cmax = cond.get("max")
                        if cmin in (None, "") and cmax in (None, ""):
                            continue
                        num = rec["nums"].get(col)
                        if num is None:
                            ok = False
                            break
                        if cmin not in (None, "") and num < float(cmin):
                            ok = False
                            break
                        if cmax not in (None, "") and num > float(cmax):
                            ok = False
                            break
                    else:
                        txt = (cond.get("text") or "").strip().lower()
                        non_empty_only = bool(cond.get("non_empty_only"))
                        val = rec["cols"].get(col, "")
                        if non_empty_only and not val:
                            ok = False
                            break
                        if txt and txt not in val.lower():
                            ok = False
                            break
            if ok:
                matched.append(rec)
        return matched

    def get_all_unique_tickers(self) -> List[str]:
        return sorted(set(r["ticker"] for r in self.records))

    def get_stock_directory(self) -> List[Dict[str, str]]:
        seen = {}
        for r in self.records:
            seen[r["ticker"]] = r["stock_name"]
        for nm, tk in self.name_to_ticker.items():
            seen.setdefault(tk, nm)
        return [
            {"ticker": tk, "code": tk.replace(".HK", ""), "name": nm}
            for tk, nm in sorted(seen.items(), key=lambda x: x[0])
        ]
