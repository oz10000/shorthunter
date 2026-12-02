# scanner.py
"""Motor de scoring y ranking. Short Weakness Score (NO es probabilidad).
Fórmula: 100 × (0.25·M + 0.25·E + 0.30·F + 0.20·R) × penalización_liquidez.
"""

import os
import time
import pandas as pd

from config import (
    SYMBOLS, WEIGHTS, SCORE_WATCH, SCORE_POSSIBLE, SCORE_HIGH,
    SIGNALS_CSV, MAX_SPREAD_BPS, MIN_DEPTH_USD,
)
from exchange import get_snapshot
from indicators import momentum_features, structure_features
from orderflow import orderflow_features


def _relative_scores(all_feats: dict) -> dict:
    """Fuerza relativa por percentil. Defensivo: no falla si faltan claves."""
    rets, accels, deltas = {}, {}, {}
    for s, f in all_feats.items():
        # --- snap defensivo ---
        snap = f.get("snap") or {}
        df = snap.get("candles")
        cols = getattr(df, "columns", [])
        if df is not None and hasattr(df, "__len__") and len(df) > 3 and "close" in cols:
            try:
                rets[s] = float(df["close"].pct_change(3).iloc[-1])
                accels[s] = float(df["close"].pct_change().rolling(3).mean().iloc[-1])
            except Exception:
                rets[s] = accels[s] = 0.0
        else:
            rets[s] = accels[s] = 0.0
        # --- orderflow defensivo: acepta "f" o "flow" ---
        flow = f.get("f") or f.get("flow") or {}
        val = flow.get("delta_3m", 0.0)
        try:
            deltas[s] = float(val)
        except (TypeError, ValueError):
            deltas[s] = 0.0

    if not rets:
        return {s: 0.0 for s in all_feats}

    ret_s = pd.Series(rets)
    acc_s = pd.Series(accels)
    del_s = pd.Series(deltas)

    r_ret = (-ret_s).rank(pct=True)
    r_acc = (-acc_s).rank(pct=True)
    r_del = (-del_s).rank(pct=True)

    return {
        s: float(0.5 * r_ret[s] + 0.25 * r_acc[s] + 0.25 * r_del[s])
        for s in all_feats
    }


def _liquidity_multiplier(spread_bps: float, depth_bid_usd: float) -> float:
    """Penaliza el score si la liquidez es insuficiente.
    1.0 = OK; 0.85 = un filtro falla; 0.7 = ambos fallan."""
    ok_spread = spread_bps <= MAX_SPREAD_BPS
    ok_depth = depth_bid_usd >= MIN_DEPTH_USD
    if ok_spread and ok_depth:
        return 1.0
    if ok_spread or ok_depth:
        return 0.85
    return 0.70


def scan() -> pd.DataFrame:
    """Ciclo completo del radar. Solo información disponible en t."""
    raw = {}
    for sym in SYMBOLS:
        snap = get_snapshot(sym)
        if snap["candles"] is None or snap["candles"].empty:
            continue
        m = momentum_features(snap["candles"])
        e = structure_features(snap["candles"])
        f = orderflow_features(snap["trades"], snap["orderbook"])
        raw[sym] = {"snap": snap, "m": m, "e": e, "f": f}

    if not raw:
        return pd.DataFrame()

    rel = _relative_scores(raw)
    rows = []
    for sym, r in raw.items():
        df = r["snap"]["candles"]
        raw_score = 100 * (
            WEIGHTS["momentum"] * r["m"]["score"]
            + WEIGHTS["structure"] * r["e"]["score"]
            + WEIGHTS["orderflow"] * r["f"]["score"]
            + WEIGHTS["relative"] * rel.get(sym, 0.0)
        )
        liq_mult = _liquidity_multiplier(r["f"]["spread_bps"], r["f"]["depth_bid_usd"])
        final_score = raw_score * liq_mult

        reasons = {**r["m"]["reasons"], **r["e"]["reasons"], **r["f"]["reasons"]}
        reason_text = "; ".join([k for k, v in reasons.items() if v])

        rows.append({
            "symbol": sym,
            "score": round(final_score, 1),
            "raw_score": round(raw_score, 1),
            "liq_mult": round(liq_mult, 2),
            "price": round(float(df["close"].iloc[-1]), 6),
            "ret_3m_pct": round(float(df["close"].pct_change(3).iloc[-1] * 100), 3),
            "delta_3m": round(r["f"]["delta_3m"], 2),
            "cvd_60s": round(r["f"]["cvd_60s"], 2),
            "imbalance": round(r["f"]["imbalance"], 3),
            "spread_bps": round(r["f"]["spread_bps"], 2),
            "depth_bid_usd": round(r["f"]["depth_bid_usd"], 0),
            "source": r["snap"]["source"],
            "source_type": r["snap"]["source_type"],
            "latency_ms": r["snap"]["latency_ms"],
            "reasons": reason_text,
        })

    out = pd.DataFrame(rows).sort_values("score", ascending=False).reset_index(drop=True)
    out["status"] = out.apply(
        lambda x: (
            "🔴 Alta prioridad SHORT" if x["score"] >= SCORE_HIGH and x["liq_mult"] == 1.0
            else "🟠 Observación" if x["score"] >= SCORE_POSSIBLE
            else "🟡 Seguimiento" if x["score"] >= SCORE_WATCH
            else "⚪ Sin señal"
        ),
        axis=1,
    )
    _record_signals(out)
    return out


def _record_signals(df: pd.DataFrame) -> None:
    """Registra señales con score >= SCORE_POSSIBLE, deduplicando por minuto."""
    if df.empty:
        return
    sig = df[df["score"] >= SCORE_POSSIBLE].copy()
    if sig.empty:
        return
    sig["minute"] = (int(time.time()) // 60) * 60
    if os.path.exists(SIGNALS_CSV):
        try:
            old = pd.read_csv(SIGNALS_CSV)
            if "minute" in old.columns and "symbol" in old.columns:
                seen = set(zip(old["symbol"], old["minute"].astype(int)))
                sig = sig[~sig.apply(lambda r: (r["symbol"], r["minute"]) in seen, axis=1)]
        except Exception:
            pass
    if sig.empty:
        return
    cols = ["minute", "symbol", "score", "price", "source", "source_type",
            "latency_ms", "delta_3m", "cvd_60s", "spread_bps", "imbalance"]
    header = not os.path.exists(SIGNALS_CSV)
    sig[cols].to_csv(SIGNALS_CSV, mode="a", header=header, index=False)


if __name__ == "__main__":
    result = scan()
    if result.empty:
        print("[scan] sin datos")
    else:
        print(result[["symbol", "score", "status"]].to_string(index=False))
