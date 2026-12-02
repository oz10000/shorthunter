# orderflow.py
"""Order flow simple pero correcto. Datos normalizados de OKX o Kraken.
Si el exchange no entrega un dato, se marca como no disponible (0.0)."""

import pandas as pd
import numpy as np

from config import FLOW_WINDOWS_S


def signed_volume(trades: pd.DataFrame) -> pd.Series:
    """Volumen firmado: +qty si agresor compra, -qty si agresor vende."""
    if trades is None or trades.empty:
        return pd.Series(dtype=float)
    sign = trades["side"].map({"buy": 1.0, "sell": -1.0}).fillna(0.0)
    return trades["quantity"].astype(float) * sign


def delta(trades: pd.DataFrame, window_s: int) -> float:
    """Delta = volumen comprador agresivo - volumen vendedor agresivo."""
    if trades is None or trades.empty:
        return 0.0
    cutoff = trades["timestamp"].max() - window_s * 1000
    t = trades[trades["timestamp"] >= cutoff]
    return float(signed_volume(t).sum())


def cvd_windows(trades: pd.DataFrame) -> dict:
    """Delta para cada ventana en FLOW_WINDOWS_S, sobre trades ordenados."""
    if trades is None or trades.empty:
        return {f"cvd_{w}s": 0.0 for w in FLOW_WINDOWS_S}
    t = trades.sort_values("timestamp").reset_index(drop=True)
    return {f"cvd_{w}s": delta(t, w) for w in FLOW_WINDOWS_S}


def imbalance(orderbook: dict, band_bps: float = 50.0) -> float:
    """(bid_vol - ask_vol) / (bid_vol + ask_vol) en ±band_bps del mid.
    Aporte: negativo indica presión vendedora en el libro."""
    if not orderbook:
        return 0.0
    mid = orderbook.get("mid_price", 0.0)
    if mid <= 0:
        return 0.0
    lo = mid * (1 - band_bps / 10_000)
    hi = mid * (1 + band_bps / 10_000)
    bid_v = sum(q for p, q in orderbook.get("bids", []) if p >= lo)
    ask_v = sum(q for p, q in orderbook.get("asks", []) if p <= hi)
    total = bid_v + ask_v
    return (bid_v - ask_v) / total if total > 0 else 0.0


def orderflow_features(trades: pd.DataFrame, orderbook: dict) -> dict:
    """Features de order flow. Devuelve score en [0,1] y motivos."""
    d3m = delta(trades, 180)
    cvd = cvd_windows(trades)
    imb = imbalance(orderbook)
    spread = orderbook.get("spread_bps", 0.0) if orderbook else 0.0
    depth_bid = orderbook.get("depth_bid_usd", 0.0) if orderbook else 0.0
    depth_ask = orderbook.get("depth_ask_usd", 0.0) if orderbook else 0.0

    delta_neg = d3m < 0
    cvd_down = cvd.get("cvd_60s", 0.0) < 0 and cvd.get("cvd_180s", 0.0) < 0
    imbalance_neg = imb <= -0.20
    depth_ok = depth_bid >= 30_000 and spread <= 3.0

    checks = [delta_neg, cvd_down, imbalance_neg, depth_ok]
    return {
        "delta_3m": d3m,
        **cvd,
        "imbalance": imb,
        "spread_bps": spread,
        "depth_bid_usd": depth_bid,
        "depth_ask_usd": depth_ask,
        "score": sum(checks) / len(checks),
        "reasons": {
            "Delta vendedor 3m": delta_neg,
            "CVD descendente (60s/180s)": cvd_down,
            "Imbalance negativo (≤-20%)": imbalance_neg,
            "Liquidez suficiente": depth_ok,
        },
    }
