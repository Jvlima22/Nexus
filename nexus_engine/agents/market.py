"""
Agentes de mercado, todos determinísticos:

  ScannerAgent — ranqueia os símbolos por força de tendência × volatilidade e
                 devolve os N melhores candidatos do ciclo.
  VolumeAgent  — confirma que o último H1 fechado teve volume ≥ X% da média.
  SignalAgent  — a estratégia do nexus_bot_24h, sem mudança de regra:
                 H4: EMA20 vs EMA50 define a direção;
                 H1: fechamento acima/abaixo da EMA20 confirma;
                 SL no swing dos últimos 5 H1 ± 2 pips; TP = distância × TP_RR.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from ..config import EngineConfig
from ..indicators import atr, avg_volume, ema, ema_slope
from ..models import Candle, Signal, SymbolSpec


@dataclass
class ScanResult:
    symbol: str
    score: float
    atr_pct: float
    trend: float


class ScannerAgent:
    name = "scanner"

    def __init__(self, cfg: EngineConfig):
        self.cfg = cfg

    def rank(self, market: dict[str, tuple[list[Candle], list[Candle]]], skip: set[str]) -> list[ScanResult]:
        """`market`: símbolo → (h4 fechados, h1 fechados)."""
        results = []
        for symbol, (h4, h1) in market.items():
            if symbol in skip or len(h1) < 30 or len(h4) < 55:
                continue
            last = h1[-1].close
            a = atr(h1, 14)
            slope = ema_slope([c.close for c in h4], 20, 5)
            if not a or slope is None or last <= 0:
                continue
            atr_pct = a / last
            score = abs(slope) * 1000 + atr_pct * 100
            results.append(ScanResult(symbol, round(score, 4), round(atr_pct, 6), round(slope, 6)))
        results.sort(key=lambda r: r.score, reverse=True)
        return results[: self.cfg.scan_top]


class VolumeAgent:
    name = "volume"

    def __init__(self, cfg: EngineConfig):
        self.cfg = cfg

    def confirm(self, h1: list[Candle]) -> tuple[bool, str]:
        avg = avg_volume(h1, 10)
        last = h1[-1].volume
        if avg <= 0:
            return True, "sem dado de volume (não bloqueia)"
        ratio = last / avg
        if ratio < self.cfg.volume_min_ratio:
            return False, f"volume {ratio:.2f}x da média (< {self.cfg.volume_min_ratio:.2f}x)"
        return True, f"volume {ratio:.2f}x da média"


class SignalAgent:
    name = "signals"

    def __init__(self, cfg: EngineConfig):
        self.cfg = cfg

    def evaluate(
        self, symbol: str, h4: list[Candle], h1: list[Candle], spec: SymbolSpec,
        bid: float, ask: float,
    ) -> tuple[Signal | None, str]:
        closes_h4 = [c.close for c in h4]
        e20_h4, e50_h4 = ema(closes_h4, 20), ema(closes_h4, 50)
        if e20_h4 is None or e50_h4 is None:
            return None, "H4 insuficiente"
        if e20_h4 > e50_h4:
            side = "BUY"
        elif e20_h4 < e50_h4:
            side = "SELL"
        else:
            return None, "H4 sem tendência"

        closes_h1 = [c.close for c in h1]
        e20_h1 = ema(closes_h1, 20)
        if e20_h1 is None:
            return None, "H1 insuficiente"
        last_close = closes_h1[-1]
        if side == "BUY" and last_close <= e20_h1:
            return None, "H1 não confirma alta (fechou abaixo da EMA20)"
        if side == "SELL" and last_close >= e20_h1:
            return None, "H1 não confirma baixa (fechou acima da EMA20)"

        recent = h1[-self.cfg.swing_lookback:]
        buffer = spec.pip * self.cfg.sl_buffer_pips
        tick = spec.tick_size or spec.point
        # Arredonda para o tick "para fora" (stop e alvo mais longe), assim o RR
        # efetivo nunca fica abaixo do configurado por causa de arredondamento.
        if side == "BUY":
            entry = round(ask, spec.digits)
            sl = math.floor((min(c.low for c in recent) - buffer) / tick) * tick
            dist = entry - sl
            tp = math.ceil((entry + dist * self.cfg.tp_rr) / tick) * tick
        else:
            entry = round(bid, spec.digits)
            sl = math.ceil((max(c.high for c in recent) + buffer) / tick) * tick
            dist = sl - entry
            tp = math.floor((entry - dist * self.cfg.tp_rr) / tick) * tick
        if dist <= 0:
            return None, "stop do lado errado do preço"

        bar = h1[-1].time
        signal = Signal(
            id=f"{symbol}-{side}-{bar:%Y%m%d%H}",
            symbol=symbol, side=side,
            entry=round(entry, spec.digits), sl=round(sl, spec.digits), tp=round(tp, spec.digits),
            time=bar,
            reasons=[
                f"H4 EMA20 {'>' if side == 'BUY' else '<'} EMA50",
                f"H1 fechou {'acima' if side == 'BUY' else 'abaixo'} da EMA20",
            ],
            context={
                "ema20_h4": round(e20_h4, spec.digits + 1),
                "ema50_h4": round(e50_h4, spec.digits + 1),
                "ema20_h1": round(e20_h1, spec.digits + 1),
                "atr_h1": round(atr(h1, 14) or 0.0, spec.digits + 1),
                "spread_points": round((ask - bid) / spec.point, 1) if spec.point else None,
            },
        )
        return signal, "sinal gerado"
