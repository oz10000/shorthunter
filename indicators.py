# indicators.py
"""Indicadores con corrección matemática. Solo velas CERRADAS.
Cada indicador documenta su fórmula, interpretación y aporte al score.
"""

import numpy as np
import pandas as pd


def rma(series: pd.Series, length: int) -> pd.Series:
    """Wilder RMA.
    Fórmula: seed = SMA(primeros `length`), luego rma_t = alpha*x_t + (1-alpha)*rma_{t-1}
    con alpha = 1/length. Base del RSI y ATR de Wilder.
    """
    s = series.astype(float)
    out = np.full(len(s), np.nan)
    vals = s.to_numpy()
    if len(s) < length:
        return pd.Series(out, index=s.index)
    out[length - 1] = np.nanmean(vals[:length])
    alpha = 1.0 / length
    for i in range(length, len(s)):
        out[i] = alpha * vals[i] + (1 - alpha) * out[i - 1]
    return pd.Series(out, index=s.index)


def rsi_wilder(close: pd.Series, length: int = 14) -> pd.Series:
    """RSI de Wilder. Interpretación: >50 alcista, <50 bajista.
    Aporte al score: RSI < 50 y descendente suma al momentum bajista."""
    delta = close.astype(float).diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = rma(gain, length)
    avg_loss = rma(loss, length)
    rs = avg_gain / avg_loss.replace(0, np.nan)
    rsi = 100.0 - 100.0 / (1.0 + rs)
    return rsi.where(avg_loss != 0, 100.0)


def macd(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9):
    """MACD estándar. Interpretación: cruce bajista + histograma negativo.
    Aporte: confirma pérdida de momentum."""
    ema_fast = close.ewm(span=fast, adjust=False).mean()
    ema_slow = close.ewm(span=slow, adjust=False).mean()
    line = ema_fast - ema_slow
    sig = line.ewm(span=signal, adjust=False).mean()
    return line, sig, line - sig


def roc(close: pd.Series, period: int = 5) -> pd.Series:
    """Rate of Change porcentual. Aporte: confirma dirección bajista reciente."""
    return close.pct_change(period) * 100


def atr(df: pd.DataFrame, length: int = 14) -> pd.Series:
    """ATR de Wilder. TR = max(H-L, |H-C_prev|, |L-C_prev|).
    Aporte: mide volatilidad para contextualizar magnitud del movimiento."""
    h, l, c = df["high"].astype(float), df["low"].astype(float), df["close"].astype(float)
    prev_c = c.shift(1)
    tr = pd.concat([h - l, (h - prev_c).abs(), (l - prev_c).abs()], axis=1).max(axis=1)
    return rma(tr, length)


def adx(df: pd.DataFrame, length: int = 14):
    """ADX de Wilder. Devuelve (adx, +di, -di).
    Aporte: mide fuerza de tendencia; ADX alto confirma movimiento sostenido."""
    h, l = df["high"].astype(float), df["low"].astype(float)
    up = h.diff()
    down = -l.diff()
    plus_dm = np.where((up > down) & (up > 0), up, 0.0)
    minus_dm = np.where((down > up) & (down > 0), down, 0.0)
    tr = atr(df, length)
    plus_di = 100 * rma(pd.Series(plus_dm, index=df.index), length) / tr.replace(0, np.nan)
    minus_di = 100 * rma(pd.Series(minus_dm, index=df.index), length) / tr.replace(0, np.nan)
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
    return rma(dx, length), plus_di, minus_di


def vwap(df: pd.DataFrame) -> pd.Series:
    """VWAP acumulado sobre la ventana disponible (solo velas cerradas).
    Aporte: precio bajo VWAP indica presión vendedora neta."""
    tp = (df["high"] + df["low"] + df["close"]) / 3
    pv = tp * df["volume"]
    return pv.cumsum() / df["volume"].cumsum()


def momentum_features(df: pd.DataFrame) -> dict:
    """Features de momentum. Todas usan la última vela CERRADA.
    Devuelve score en [0,1] y motivos booleanos."""
    if df is None or len(df) < 26:
        return {"score": 0.0, "reasons": {}}

    close = df["close"]
    macd_line, signal, hist = macd(close)
    rsi = rsi_wilder(close, 14)
    r = roc(close, 5)
    ret_1 = close.pct_change()
    velocity = ret_1.rolling(3).mean()

    last, prev = df.iloc[-1], df.iloc[-2]

    macd_bear = bool(macd_line.iloc[-1] < signal.iloc[-1] and macd_line.iloc[-2] >= signal.iloc[-2])
    hist_falling = bool(hist.iloc[-1] < 0 and hist.iloc[-1] < hist.iloc[-2])
    rsi_weak = bool(rsi.iloc[-1] < 50 and rsi.iloc[-1] < rsi.iloc[-2])
    roc_neg = bool(r.iloc[-1] < 0 and r.iloc[-1] < r.iloc[-2])
    vel_neg = bool(velocity.iloc[-1] < 0 and abs(velocity.iloc[-1]) > abs(velocity.tail(20).mean()))

    checks = [macd_bear, hist_falling, rsi_weak, roc_neg, vel_neg]
    return {
        "score": sum(checks) / len(checks),
        "reasons": {
            "MACD bajista confirmado": macd_bear,
            "Histograma MACD cayendo": hist_falling,
            "RSI débil (<50 y bajando)": rsi_weak,
            "ROC negativo con aceleración": roc_neg,
            "Velocidad bajista": vel_neg,
        },
    }


def structure_features(df: pd.DataFrame, window: int = 20) -> dict:
    """Estructura de precio: techo local, rechazo, pérdida de soporte, lower highs.
    Solo velas cerradas. Devuelve score en [0,1] y motivos."""
    if df is None or len(df) < window:
        return {"score": 0.0, "reasons": {}}

    last = df.iloc[-1]
    win = df.tail(window)

    local_high = win["high"].max()
    price_below_high = bool(last["close"] < local_high * 0.999)

    high_idx = win["high"].idxmax()
    hc = win.loc[high_idx]
    rng = hc["high"] - hc["low"]
    upper_wick = hc["high"] - max(hc["open"], hc["close"])
    rejection = bool(rng > 0 and upper_wick / rng > 0.6)

    short_support = df["low"].tail(5).min()
    lost_support = bool(last["close"] < short_support)

    highs = win["high"].tail(5).values
    lower_highs = bool(len(highs) >= 3 and highs[-1] < highs[0] and highs[-2] < highs[-3])

    checks = [price_below_high, rejection, lost_support, lower_highs]
    return {
        "score": sum(checks) / len(checks),
        "reasons": {
            "Precio bajo máximo local": price_below_high,
            "Rechazo de máximo": rejection,
            "Pérdida de soporte corto": lost_support,
            "Máximos descendentes": lower_highs,
        },
    }
