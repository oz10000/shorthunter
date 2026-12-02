# app.py
"""Dashboard Streamlit. Solo visualización. No ejecuta órdenes."""

import streamlit as st
import plotly.graph_objects as go
import pandas as pd

from scanner import scan
from exchange import get_snapshot, get_feed_status

st.set_page_config(page_title="Short-Hunter-Scanner v2", layout="wide")
st.title("Short-Hunter-Scanner v2 — Radar SHORT")
st.caption("Solo análisis. Sin órdenes. Sin API keys privadas. "
           "El score NO es probabilidad; es un ordenamiento relativo de debilidad.")


@st.cache_data(ttl=8)
def _cached_scan():
    return scan()


@st.cache_data(ttl=8)
def _cached_status():
    return get_feed_status()


# --- Estado del feed ---
status = _cached_status()
c1, c2, c3, c4 = st.columns(4)
c1.metric("OKX WebSocket", "✅" if status["okx_ws"] else "❌ (REST)")
c2.metric("Kraken WebSocket", "✅" if status["kraken_ws"] else "❌ (REST)")
c3.metric("Fuente última señal", f"{status['source']} {status['source_type']}")
c4.metric("Latencia", f"{status['latency_ms']} ms")

st.divider()

# --- Ranking ---
df = _cached_scan()
if df.empty:
    st.warning("Sin datos en este ciclo. La cascada de fallback está reintentando.")
    st.stop()

show = df[[
    "symbol", "score", "price", "ret_3m_pct",
    "delta_3m", "cvd_60s", "spread_bps", "status",
]].copy()
show.columns = [
    "Activo", "Score", "Precio", "Δ 3m %",
    "Delta 3m", "CVD 1m", "Spread bps", "Estado",
]
st.dataframe(show, use_container_width=True, hide_index=True)

top = df.iloc[0]
st.markdown(
    f"### Activo más débil ahora: **{top['symbol']}** "
    f"({top['score']:.0f}/100) — {top['status']}"
)

st.divider()

# --- Detalle ---
sel = st.selectbox("Detalle del activo:", df["symbol"].tolist(), index=0)
row = df[df["symbol"] == sel].iloc[0]

a, b = st.columns([1, 2])
with a:
    st.metric("Score", f"{row['score']:.0f} / 100")
    st.metric("Score bruto", f"{row['raw_score']:.0f} / 100")
    st.metric("Multiplicador liquidez", f"×{row['liq_mult']:.2f}")
    st.metric("Δ 3m", f"{row['ret_3m_pct']:.2f} %")
    st.metric("Delta 3m", f"{row['delta_3m']:.0f}")
    st.metric("CVD 1m", f"{row['cvd_60s']:.0f}")
    st.metric("Imbalance", f"{row['imbalance']:.2%}")
    st.metric("Spread", f"{row['spread_bps']:.1f} bps")
    st.metric("Fuente", f"{row['source']} {row['source_type']}")

with b:
    snap = get_snapshot(sel)
    if snap["candles"] is not None and not snap["candles"].empty:
        fig = go.Figure(data=[go.Candlestick(
            x=pd.to_datetime(snap["candles"]["timestamp"], unit="ms"),
            open=snap["candles"]["open"], high=snap["candles"]["high"],
            low=snap["candles"]["low"], close=snap["candles"]["close"],
        )])
        fig.update_layout(
            height=420, xaxis_rangeslider_visible=False,
            margin=dict(l=0, r=0, t=20, b=0),
            title=f"{sel} — velas 1m cerradas",
        )
        st.plotly_chart(fig, use_container_width=True)

st.markdown("**Motivos del score:**")
reasons = [r.strip() for r in str(row["reasons"]).split(";") if r.strip()]
if reasons:
    for r in reasons:
        st.markdown(f"✓ {r}")
else:
    st.markdown("— Sin condiciones bajistas activas en este ciclo.")

st.sidebar.header("Info")
st.sidebar.info(
    "Este radar no garantiza predicciones. "
    "El score es un ordenamiento relativo de debilidad, no una probabilidad calibrada. "
    "No se ejecutan órdenes ni se usan claves API privadas."
)
