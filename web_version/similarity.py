"""3-month K-line chart similarity engine (pure Python stdlib, fast & interpretable)."""

import math
from typing import Any, Dict, List, Optional, Tuple

GRID_N = 60  # Resample every 3-month window to 60 normalized trading points


def _interp_series(values: List[float], target_n: int = GRID_N) -> List[float]:
    n = len(values)
    if n == 0:
        return [0.0] * target_n
    if n == 1:
        return [values[0]] * target_n
    if n == target_n:
        return list(values)
    out = []
    scale = (n - 1) / float(target_n - 1)
    for i in range(target_n):
        pos = i * scale
        lo = int(math.floor(pos))
        hi = min(n - 1, lo + 1)
        frac = pos - lo
        out.append(values[lo] * (1.0 - frac) + values[hi] * frac)
    return out


def _zscore(vals: List[float]) -> List[float]:
    n = len(vals)
    if n == 0:
        return []
    mean = sum(vals) / n
    var = sum((x - mean) ** 2 for x in vals) / n
    std = math.sqrt(var)
    if std < 1e-9:
        return [0.0] * n
    return [(x - mean) / std for x in vals]


def _weighted_pearson(a: List[float], b: List[float], weights: Optional[List[float]] = None) -> float:
    n = len(a)
    if n == 0 or n != len(b):
        return 0.0
    if weights is None:
        ma = sum(a) / n
        mb = sum(b) / n
        num = 0.0
        da = 0.0
        db = 0.0
        for x, y in zip(a, b):
            dx = x - ma
            dy = y - mb
            num += dx * dy
            da += dx * dx
            db += dy * dy
    else:
        wsum = sum(weights)
        if wsum <= 0:
            return 0.0
        ma = sum(w * x for w, x in zip(weights, a)) / wsum
        mb = sum(w * y for w, y in zip(weights, b)) / wsum
        num = 0.0
        da = 0.0
        db = 0.0
        for w, x, y in zip(weights, a, b):
            dx = x - ma
            dy = y - mb
            num += w * dx * dy
            da += w * dx * dx
            db += w * dy * dy
    denom = math.sqrt(da * db)
    if denom < 1e-9:
        return 0.0
    return max(-1.0, min(1.0, num / denom))


def _rmse_to_sim(a: List[float], b: List[float], scale: float = 1.5, weights: Optional[List[float]] = None) -> float:
    """Convert weighted RMSE between two normalized series to [0, 1] similarity."""
    n = len(a)
    if n == 0:
        return 0.0
    if weights is None:
        mse = sum((x - y) ** 2 for x, y in zip(a, b)) / n
    else:
        wsum = sum(weights)
        mse = sum(w * (x - y) ** 2 for w, x, y in zip(weights, a, b)) / max(wsum, 1e-9)
    rmse = math.sqrt(mse)
    return math.exp(-rmse / scale)


def extract_features(bars: List[Dict[str, Any]]) -> Optional[Dict[str, List[float]]]:
    """Extract normalized 60-point K-line, EMA, KDJ, and Volume shape features."""
    if not bars or len(bars) < 15:
        return None

    closes = [b["close"] for b in bars]
    mids = [(b["high"] + b["low"]) * 0.5 for b in bars]
    bodies = [(b["close"] - b["open"]) / max(b["open"], 1e-6) for b in bars]

    ema10_diff = [(b["close"] - b["ema10"]) / max(b["ema10"], 1e-6) for b in bars]
    ema20_diff = [(b["close"] - b["ema20"]) / max(b["ema20"], 1e-6) for b in bars]
    ema_spread = [(b["ema10"] - b["ema20"]) / max(b["ema20"], 1e-6) for b in bars]

    k_s = [b["k"] / 100.0 for b in bars]
    d_s = [b["d"] / 100.0 for b in bars]
    j_s = [max(-0.3, min(1.3, b["j"] / 100.0)) for b in bars]

    vols = [math.log1p(max(0.0, b["volume"])) for b in bars]

    return {
        "close_z": _zscore(_interp_series(closes)),
        "mid_z": _zscore(_interp_series(mids)),
        "body_z": _zscore(_interp_series(bodies)),
        "ema10_d": _zscore(_interp_series(ema10_diff)),
        "ema20_d": _zscore(_interp_series(ema20_diff)),
        "ema_sp": _zscore(_interp_series(ema_spread)),
        "k": _interp_series(k_s),
        "d": _interp_series(d_s),
        "j": _interp_series(j_s),
        "vol_z": _zscore(_interp_series(vols)),
    }


# Precomputed weight vectors for recent-weighted mode (last 20 bars weighted 2.5x)
RECENT_WEIGHTS = [1.0 if i < 40 else 2.5 for i in range(GRID_N)]


def compute_similarity(
    feat_a: Dict[str, List[float]],
    feat_b: Dict[str, List[float]],
    mode: str = "composite",
) -> Tuple[float, Dict[str, float]]:
    """
    Compare two extracted 3-month K-line feature dicts.
    Returns (overall_score_0_to_100, sub_scores_dict).
    """
    w = RECENT_WEIGHTS if mode == "recent_weighted" else None

    # 1. Price shape similarity (correlation + RMSE closeness)
    c_corr = (_weighted_pearson(feat_a["close_z"], feat_b["close_z"], w) + 1.0) * 0.5
    m_corr = (_weighted_pearson(feat_a["mid_z"], feat_b["mid_z"], w) + 1.0) * 0.5
    c_rmse = _rmse_to_sim(feat_a["close_z"], feat_b["close_z"], scale=1.6, weights=w)
    price_sim = 0.45 * c_corr + 0.25 * m_corr + 0.30 * c_rmse

    # 2. EMA10 / EMA20 structure similarity
    e10_corr = (_weighted_pearson(feat_a["ema10_d"], feat_b["ema10_d"], w) + 1.0) * 0.5
    e20_corr = (_weighted_pearson(feat_a["ema20_d"], feat_b["ema20_d"], w) + 1.0) * 0.5
    esp_corr = (_weighted_pearson(feat_a["ema_sp"], feat_b["ema_sp"], w) + 1.0) * 0.5
    esp_rmse = _rmse_to_sim(feat_a["ema_sp"], feat_b["ema_sp"], scale=1.6, weights=w)
    ema_sim = 0.25 * e10_corr + 0.25 * e20_corr + 0.30 * esp_corr + 0.20 * esp_rmse

    # 3. KDJ similarity (curve correlation + level closeness)
    k_corr = (_weighted_pearson(feat_a["k"], feat_b["k"], w) + 1.0) * 0.5
    d_corr = (_weighted_pearson(feat_a["d"], feat_b["d"], w) + 1.0) * 0.5
    j_corr = (_weighted_pearson(feat_a["j"], feat_b["j"], w) + 1.0) * 0.5
    kd_lvl = _rmse_to_sim(feat_a["d"], feat_b["d"], scale=0.45, weights=w)
    kdj_sim = 0.25 * k_corr + 0.25 * d_corr + 0.25 * j_corr + 0.25 * kd_lvl

    # 4. Volume profile similarity
    v_corr = (_weighted_pearson(feat_a["vol_z"], feat_b["vol_z"], w) + 1.0) * 0.5
    v_rmse = _rmse_to_sim(feat_a["vol_z"], feat_b["vol_z"], scale=1.8, weights=w)
    vol_sim = 0.60 * v_corr + 0.40 * v_rmse

    if mode == "price_only":
        overall = price_sim
    else:
        # composite & recent_weighted
        overall = 0.45 * price_sim + 0.25 * ema_sim + 0.20 * kdj_sim + 0.10 * vol_sim

    return round(overall * 100.0, 2), {
        "price": round(price_sim * 100.0, 1),
        "ema": round(ema_sim * 100.0, 1),
        "kdj": round(kdj_sim * 100.0, 1),
        "volume": round(vol_sim * 100.0, 1),
    }
