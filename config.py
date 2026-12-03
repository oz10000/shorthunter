# config.py
"""Configuración central del radar. Todos los parámetros auditables viven aquí."""

SYMBOLS = ["BTC", "ETH", "SOL", "XRP", "DOGE", "ADA", "AVAX", "LINK", "BNB", "LTC"]

# OKX perpetual swaps (USDT-margined)
OKX_INSTRUMENTS = {s: f"{s}-USDT-SWAP" for s in SYMBOLS}

# Kraken Futures perpetual swaps (USD-margined)
KRAKEN_FUTURES_PAIRS = {s: f"PF_{'XBT' if s == 'BTC' else s}USD" for s in SYMBOLS}

# --- Ventanas de datos ---
CANDLE_LIMIT = 50           # velas 1m cerradas de contexto
PATTERN_WINDOW = 20         # últimas N velas para estructura
FLOW_WINDOWS_S = [30, 60, 180]  # ventanas de order flow (segundos)
WS_FRESHNESS_S = 3          # si el buffer WS tiene menos de esto, se usa

# --- Pesos del Short Weakness Score (suman 1.0) ---
WEIGHTS = {
    "momentum": 0.65,
    "structure": 0.05,
    "orderflow": 0.30,
    "relative": 0.00,
}

# --- Filtros de liquidez (no son pesos; penalizan el score final) ---
MAX_SPREAD_BPS = 3.0
MIN_DEPTH_USD = 30_000

# --- Umbrales de score ---
SCORE_WATCH = 40
SCORE_POSSIBLE = 60
SCORE_HIGH = 75

# --- Endpoints públicos (sin autenticación) ---
OKX_REST = "https://www.okx.com"
OKX_WS = "wss://ws.okx.com:8443/ws/v5/public"
KRAKEN_FUTURES_REST = "https://futures.kraken.com/derivatives/api/v3"
KRAKEN_FUTURES_WS = "wss://futures.kraken.com/ws/v1"

# --- Archivo de registro ---
SIGNALS_CSV = "signals.csv"
