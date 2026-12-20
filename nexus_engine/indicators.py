"""Indicadores puros (sem pandas). Mesmas fórmulas do bot antigo, testáveis."""
from __future__ import annotations

from typing import Sequence

from .models import Candle


def ema(values: Sequence[float], period: int) -> float | None:
    """EMA com semente SMA — idêntica à ema() do nexus_bot_24h.py."""
    if period <= 0 or len(values) < period:
        return None
    k = 2.0 / (period + 1)
    val = sum(values[:period]) / period
    for v in values[period:]:
        val = v * k + val * (1 - k)
    return val


def atr(candles: Sequence[Candle], period: int = 14) -> float | None:
    if len(candles) < period + 1:
        return None
    trs = []
    for prev, cur in zip(candles[:-1], candles[1:]):
        trs.append(max(cur.high - cur.low, abs(cur.high - prev.close), abs(cur.low - prev.close)))
    window = trs[-period:]
    return sum(window) / len(window)


def avg_volume(candles: Sequence[Candle], lookback: int = 10) -> float:
    """Média do volume dos `lookback` candles ANTES do último."""
    subset = [c.volume for c in candles[-lookback - 1:-1]]
    return sum(subset) / len(subset) if subset else 0.0


def ema_slope(values: Sequence[float], period: int, bars: int = 5) -> float | None:
    """Variação relativa da EMA nas últimas `bars` barras (força da tendência)."""
    if len(values) < period + bars:
        return None
    now = ema(values, period)
    before = ema(values[:-bars], period)
    if now is None or before is None or before == 0:
        return None
    return (now - before) / before
