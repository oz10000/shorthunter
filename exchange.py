# exchange.py
"""Capa de datos híbrida real: OKX WS → OKX REST → Kraken WS → Kraken REST.
El scanner solo ve dicts normalizados; nunca sabe de qué proveedor vienen.
No usa API keys privadas.
"""

import json
import threading
import time
from collections import deque
from typing import Optional

import pandas as pd
import requests
import websocket  # websocket-client (síncrono, estable en Streamlit y Actions)

from config import (
    OKX_INSTRUMENTS, KRAKEN_FUTURES_PAIRS, OKX_REST, OKX_WS,
    KRAKEN_FUTURES_REST, KRAKEN_FUTURES_WS,
    CANDLE_LIMIT, WS_FRESHNESS_S,
)

# ---------------------------------------------------------------------------
# Estado global del feed (visible para Streamlit)
# ---------------------------------------------------------------------------
_STATE = {
    "started": False,
    "okx_ws_ok": False,
    "kraken_ws_ok": False,
    "last_source": "init",
    "last_source_type": "init",
    "last_latency_ms": 0,
}
_LOCK = threading.Lock()

# Buffers WebSocket: {symbol: {"candles": [...], "trades": deque, "orderbook": dict, "ts": ms}}
_OKX_BUF: dict = {}
_KRAKEN_BUF: dict = {}


# ---------------------------------------------------------------------------
# Normalizadores (mismos formatos para WS y REST)
# ---------------------------------------------------------------------------
def _okx_candles_to_df(raw: list) -> pd.DataFrame:
    """OKX candles: [ts, o, h, l, c, vol, volCcy, volCcyQuote, confirm]."""
    if not raw:
        return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])
    rows = []
    for r in raw:
        if len(r) > 8 and r[8] != "1":   # solo velas cerradas
            continue
        rows.append({
            "timestamp": int(r[0]),
            "open": float(r[1]), "high": float(r[2]),
            "low": float(r[3]), "close": float(r[4]),
            "volume": float(r[5]),
        })
    if not rows:
        return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])
    return pd.DataFrame(rows).sort_values("timestamp").reset_index(drop=True)


def _okx_trades_to_df(raw: list) -> pd.DataFrame:
    if not raw:
        return pd.DataFrame(columns=["timestamp", "price", "quantity", "side"])
    rows = []
    for t in raw:
        rows.append({
            "timestamp": int(t["ts"]),
            "price": float(t["px"]),
            "quantity": float(t["sz"]),
            "side": "buy" if t.get("side") == "buy" else "sell",
        })
    return pd.DataFrame(rows).sort_values("timestamp").reset_index(drop=True)


def _okx_orderbook_to_dict(raw: dict) -> dict:
    if not raw:
        return {}
    data = raw.get("data")
    if not data:
        return {}
    d = data[0]
    bids = [[float(p), float(q)] for p, q, *_ in d.get("bids", [])]
    asks = [[float(p), float(q)] for p, q, *_ in d.get("asks", [])]
    if not bids or not asks:
        return {}
    mid = (bids[0][0] + asks[0][0]) / 2
    return {
        "bids": bids, "asks": asks, "mid_price": mid,
        "spread_bps": (asks[0][0] - bids[0][0]) / mid * 10_000,
        "depth_bid_usd": sum(p * q for p, q in bids),
        "depth_ask_usd": sum(p * q for p, q in asks),
    }


def _kraken_candles_to_df(raw: dict) -> pd.DataFrame:
    """Kraken Futures /ohlc: {"candles": [{"time": s, "open":..}, ...]}."""
    if not raw or "candles" not in raw:
        return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])
    rows = []
    for c in raw["candles"]:
        rows.append({
            "timestamp": int(float(c["time"]) * 1000),
            "open": float(c["open"]), "high": float(c["high"]),
            "low": float(c["low"]), "close": float(c["close"]),
            "volume": float(c["volume"]),
        })
    if not rows:
        return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])
    return pd.DataFrame(rows).sort_values("timestamp").reset_index(drop=True)


def _kraken_trades_to_df(raw: dict) -> pd.DataFrame:
    if not raw or "history" not in raw:
        return pd.DataFrame(columns=["timestamp", "price", "quantity", "side"])
    rows = []
    for t in raw["history"]:
        ts = t.get("time")
        if ts is None:
            continue
        rows.append({
            "timestamp": int(float(ts) * 1000),
            "price": float(t["price"]),
            "quantity": float(t["size"]),
            "side": "buy" if t.get("side") == "buy" else "sell",
        })
    return pd.DataFrame(rows).sort_values("timestamp").reset_index(drop=True)


def _kraken_orderbook_to_dict(raw: dict) -> dict:
    if not raw or "orderBook" not in raw:
        return {}
    d = raw["orderBook"]
    bids = [[float(p), float(q)] for p, q in d.get("bids", [])]
    asks = [[float(p), float(q)] for p, q in d.get("asks", [])]
    if not bids or not asks:
        return {}
    mid = (bids[0][0] + asks[0][0]) / 2
    return {
        "bids": bids, "asks": asks, "mid_price": mid,
        "spread_bps": (asks[0][0] - bids[0][0]) / mid * 10_000,
        "depth_bid_usd": sum(p * q for p, q in bids),
        "depth_ask_usd": sum(p * q for p, q in asks),
    }


# ---------------------------------------------------------------------------
# WebSocket OKX (hilo daemon, con reconexión)
# ---------------------------------------------------------------------------
def _okx_ws_loop():
    global _STATE
    subs = []
    for inst in OKX_INSTRUMENTS.values():
        subs += [
            {"channel": "candle1m", "instId": inst},
            {"channel": "trades", "instId": inst},
            {"channel": "books5", "instId": inst},
        ]
    backoff = 1.0
    while True:
        try:
            ws = websocket.create_connection(OKX_WS, timeout=10)
            ws.send(json.dumps({"op": "subscribe", "args": subs}))
            with _LOCK:
                _STATE["okx_ws_ok"] = True
            backoff = 1.0
            while True:
                raw = ws.recv()
                if not raw:
                    break
                msg = json.loads(raw)
                if "data" not in msg or "arg" not in msg:
                    continue
                inst = msg["arg"].get("instId", "")
                sym = next((s for s, i in OKX_INSTRUMENTS.items() if i == inst), None)
                if not sym:
                    continue
                ch = msg["arg"].get("channel", "")
                now = int(time.time() * 1000)
                with _LOCK:
                    buf = _OKX_BUF.setdefault(
                        sym,
                        {"candles": [], "trades": deque(maxlen=2000),
                         "orderbook": {}, "ts": 0},
                    )
                    if ch.startswith("candle"):
                        for c in msg["data"]:
                            if len(c) > 8 and c[8] == "1":
                                buf["candles"].append(c)
                        buf["candles"] = buf["candles"][-CANDLE_LIMIT:]
                    elif ch == "trades":
                        for t in msg["data"]:
                            buf["trades"].append(t)
                    elif ch.startswith("books"):
                        d = msg["data"][0]
                        bids = [[float(p), float(q)] for p, q, *_ in d.get("bids", [])]
                        asks = [[float(p), float(q)] for p, q, *_ in d.get("asks", [])]
                        if bids and asks:
                            mid = (bids[0][0] + asks[0][0]) / 2
                            buf["orderbook"] = {
                                "bids": bids, "asks": asks, "mid_price": mid,
                                "spread_bps": (asks[0][0] - bids[0][0]) / mid * 10_000,
                                "depth_bid_usd": sum(p * q for p, q in bids),
                                "depth_ask_usd": sum(p * q for p, q in asks),
                            }
                    buf["ts"] = now
        except Exception:
            with _LOCK:
                _STATE["okx_ws_ok"] = False
            time.sleep(backoff)
            backoff = min(backoff * 2, 30.0)


# ---------------------------------------------------------------------------
# WebSocket Kraken Futures (intento; si no entrega datos, se ignora)
# ---------------------------------------------------------------------------
def _kraken_ws_loop():
    global _STATE
    products = list(KRAKEN_FUTURES_PAIRS.values())
    subs = [
        {"event": "subscribe", "feed": "trade", "product_ids": products},
        {"event": "subscribe", "feed": "book", "product_ids": products},
    ]
    backoff = 1.0
    while True:
        try:
            ws = websocket.create_connection(KRAKEN_FUTURES_WS, timeout=10)
            for s in subs:
                ws.send(json.dumps(s))
            with _LOCK:
                _STATE["kraken_ws_ok"] = True
            backoff = 1.0
            while True:
                raw = ws.recv()
                if not raw:
                    break
                msg = json.loads(raw)
                pid = msg.get("product_id")
                if not pid:
                    continue
                sym = next((s for s, p in KRAKEN_FUTURES_PAIRS.items() if p == pid), None)
                if not sym:
                    continue
                feed = msg.get("feed", "")
                now = int(time.time() * 1000)
                with _LOCK:
                    buf = _KRAKEN_BUF.setdefault(
                        sym,
                        {"candles": [], "trades": deque(maxlen=2000),
                         "orderbook": {}, "ts": 0},
                    )
                    if feed == "trade":
                        buf["trades"].append({
                            "ts": int(msg.get("time", now / 1000)) * 1000,
                            "px": str(msg.get("price")),
                            "sz": str(msg.get("size")),
                            "side": msg.get("side", "buy"),
                        })
                        buf["ts"] = now
                    elif feed in ("book_snapshot", "book"):
                        if feed == "book_snapshot":
                            bids = [[float(b["price"]), float(b["qty"])] for b in msg.get("bids", [])]
                            asks = [[float(a["price"]), float(a["qty"])] for a in msg.get("asks", [])]
                        else:
                            side = "bids" if msg.get("side") == "buy" else "asks"
                            price = float(msg["price"])
                            qty = float(msg["qty"])
                            prev = buf["orderbook"].get(side, [])
                            bids = prev if side == "bids" else buf["orderbook"].get("bids", [])
                            asks = prev if side == "asks" else buf["orderbook"].get("asks", [])
                            if side == "bids":
                                bids = [[price, qty]] + [b for b in bids if b[0] != price]
                                bids = sorted(bids, key=lambda x: -x[0])[:20]
                            else:
                                asks = [[price, qty]] + [a for a in asks if a[0] != price]
                                asks = sorted(asks, key=lambda x: x[0])[:20]
                        if bids and asks:
                            mid = (bids[0][0] + asks[0][0]) / 2
                            buf["orderbook"] = {
                                "bids": bids, "asks": asks, "mid_price": mid,
                                "spread_bps": (asks[0][0] - bids[0][0]) / mid * 10_000,
                                "depth_bid_usd": sum(p * q for p, q in bids),
                                "depth_ask_usd": sum(p * q for p, q in asks),
                            }
                        buf["ts"] = now
        except Exception:
            with _LOCK:
                _STATE["kraken_ws_ok"] = False
            time.sleep(backoff)
            backoff = min(backoff * 2, 30.0)


def _ensure_started():
    """Inicia los hilos una sola vez por proceso."""
    with _LOCK:
        if _STATE["started"]:
            return
        _STATE["started"] = True
    threading.Thread(target=_okx_ws_loop, daemon=True).start()
    threading.Thread(target=_kraken_ws_loop, daemon=True).start()


# ---------------------------------------------------------------------------
# REST OKX
# ---------------------------------------------------------------------------
def _okx_rest_candles(symbol: str) -> pd.DataFrame:
    inst = OKX_INSTRUMENTS[symbol]
    r = requests.get(f"{OKX_REST}/api/v5/market/candles",
                     params={"instId": inst, "bar": "1m", "limit": CANDLE_LIMIT},
                     timeout=8)
    r.raise_for_status()
    return _okx_candles_to_df(r.json().get("data", []))


def _okx_rest_trades(symbol: str) -> pd.DataFrame:
    inst = OKX_INSTRUMENTS[symbol]
    r = requests.get(f"{OKX_REST}/api/v5/market/trades",
                     params={"instId": inst, "limit": 500}, timeout=8)
    r.raise_for_status()
    return _okx_trades_to_df(r.json().get("data", []))


def _okx_rest_orderbook(symbol: str) -> dict:
    inst = OKX_INSTRUMENTS[symbol]
    r = requests.get(f"{OKX_REST}/api/v5/market/books",
                     params={"instId": inst, "sz": 20}, timeout=8)
    r.raise_for_status()
    return _okx_orderbook_to_dict(r.json())


# ---------------------------------------------------------------------------
# REST Kraken Futures
# ---------------------------------------------------------------------------
def _kraken_rest_candles(symbol: str) -> pd.DataFrame:
    pair = KRAKEN_FUTURES_PAIRS[symbol]
    r = requests.get(f"{KRAKEN_FUTURES_REST}/ohlc",
                     params={"symbol": pair, "tickType": "1m"}, timeout=8)
    r.raise_for_status()
    return _kraken_candles_to_df(r.json())


def _kraken_rest_trades(symbol: str) -> pd.DataFrame:
    pair = KRAKEN_FUTURES_PAIRS[symbol]
    try:
        r = requests.get(f"{KRAKEN_FUTURES_REST}/history",
                         params={"symbol": pair}, timeout=8)
        r.raise_for_status()
        return _kraken_trades_to_df(r.json())
    except Exception:
        return pd.DataFrame(columns=["timestamp", "price", "quantity", "side"])


def _kraken_rest_orderbook(symbol: str) -> dict:
    pair = KRAKEN_FUTURES_PAIRS[symbol]
    r = requests.get(f"{KRAKEN_FUTURES_REST}/orderbook",
                     params={"symbol": pair}, timeout=8)
    r.raise_for_status()
    return _kraken_orderbook_to_dict(r.json())


# ---------------------------------------------------------------------------
# Lectores de buffer WebSocket
# ---------------------------------------------------------------------------
def _okx_ws_snapshot(symbol: str) -> Optional[dict]:
    with _LOCK:
        buf = _OKX_BUF.get(symbol)
        if not buf or not buf["candles"]:
            return None
        age_ms = int(time.time() * 1000) - buf["ts"]
        if age_ms > WS_FRESHNESS_S * 1000:
            return None
        raw_candles = list(buf["candles"])
        raw_trades = list(buf["trades"])
        ob = dict(buf["orderbook"]) if buf["orderbook"] else {}
    return {
        "candles": _okx_candles_to_df(raw_candles),
        "trades": _okx_trades_to_df(raw_trades),
        "orderbook": ob,
        "source": "okx", "source_type": "websocket",
        "latency_ms": age_ms,
    }


def _kraken_ws_snapshot(symbol: str) -> Optional[dict]:
    with _LOCK:
        buf = _KRAKEN_BUF.get(symbol)
        if not buf or not buf["trades"]:
            return None
        age_ms = int(time.time() * 1000) - buf["ts"]
        if age_ms > WS_FRESHNESS_S * 1000:
            return None
        raw_trades = list(buf["trades"])
        ob = dict(buf["orderbook"]) if buf["orderbook"] else {}
    # Kraken WS no entrega velas ohlc en este feed; se marcan vacías.
    candles = pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])
    return {
        "candles": candles,
        "trades": _okx_trades_to_df(raw_trades),  # mismo formato {ts,px,sz,side}
        "orderbook": ob,
        "source": "kraken", "source_type": "websocket",
        "latency_ms": age_ms,
    }


# ---------------------------------------------------------------------------
# API pública
# ---------------------------------------------------------------------------
def get_snapshot(symbol: str) -> dict:
    """Cascada estricta. Devuelve siempre un dict con el mismo esquema."""
    _ensure_started()

    # 1) OKX WebSocket (con velas frescas)
    s = _okx_ws_snapshot(symbol)
    if s and not s["candles"].empty:
        _set_source(s)
        return s

    # 2) OKX REST
    t0 = time.time()
    try:
        candles = _okx_rest_candles(symbol)
        trades = _okx_rest_trades(symbol)
        ob = _okx_rest_orderbook(symbol)
        if not candles.empty:
            s = {
                "candles": candles, "trades": trades, "orderbook": ob,
                "source": "okx", "source_type": "rest",
                "latency_ms": int((time.time() - t0) * 1000),
            }
            _set_source(s)
            return s
    except Exception:
        pass

    # 3) Kraken WebSocket (solo trades + book; sin velas, no operable)
    s = _kraken_ws_snapshot(symbol)
    if s and not s["trades"].empty and s["orderbook"]:
        _set_source(s)
        return s

    # 4) Kraken REST
    t0 = time.time()
    try:
        candles = _kraken_rest_candles(symbol)
        trades = _kraken_rest_trades(symbol)
        ob = _kraken_rest_orderbook(symbol)
        if not candles.empty:
            s = {
                "candles": candles, "trades": trades, "orderbook": ob,
                "source": "kraken", "source_type": "rest",
                "latency_ms": int((time.time() - t0) * 1000),
            }
            _set_source(s)
            return s
    except Exception:
        pass

    # 5) Sin datos: snapshot vacío marcado
    empty = pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])
    s = {
        "candles": empty,
        "trades": pd.DataFrame(columns=["timestamp", "price", "quantity", "side"]),
        "orderbook": {},
        "source": "none", "source_type": "none", "latency_ms": 0,
    }
    _set_source(s)
    return s


def _set_source(s: dict):
    with _LOCK:
        _STATE["last_source"] = s["source"]
        _STATE["last_source_type"] = s["source_type"]
        _STATE["last_latency_ms"] = s["latency_ms"]


def get_feed_status() -> dict:
    _ensure_started()
    with _LOCK:
        return {
            "okx_ws": _STATE["okx_ws_ok"],
            "kraken_ws": _STATE["kraken_ws_ok"],
            "source": _STATE["last_source"],
            "source_type": _STATE["last_source_type"],
            "latency_ms": _STATE["last_latency_ms"],
        }
