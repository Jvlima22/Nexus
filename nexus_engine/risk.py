"""
Risco: SizerAgent (lote por risco) e RiskLimits (as regras do ordem_segura).

RiskLimits.check() é chamado duas vezes por sinal:
  1. antes do Claude Gate (pré-checagem — não gasta token com sinal que seria
     recusado de qualquer jeito);
  2. dentro do Executor, imediatamente antes de enviar a ordem, agora exigindo
     também a aprovação do gate. O Executor recusa qualquer violação.

Regras (todas precisam passar):
  SL_INVALID        stop ausente ou do lado errado do preço (SL obrigatório)
  TP_INVALID        alvo ausente ou do lado errado
  RR_TOO_LOW        risco/retorno abaixo do mínimo
  VOLUME_INVALID    lote fora de min/max/step do símbolo
  RISK_EXCEEDED     perda no SL acima de RISK_PER_TRADE_PCT da banca
  DUPLICATE_SYMBOL  já existe posição no símbolo
  MAX_POSITIONS     limite de posições simultâneas (padrão 2)
  CORRELATION       aumentaria a exposição na mesma direção de uma moeda já exposta
  DAILY_LOSS_HALT   perda do dia (realizada + flutuante) atingiu o teto
  LOSS_STREAK       stops seguidos atingiram o limite
  MARGIN_LOW        margin level abaixo do mínimo
  LEVERAGE_EXCEEDED (cripto) nocional total passaria da alavancagem máxima × patrimônio
  FUNDING_ADVERSE   (cripto) funding contra a posição acima do limite por período
  GATE_NOT_APPROVED Claude Gate não aprovou (só na checagem do Executor)
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date

from .config import EngineConfig
from .data import loss_per_lot
from .models import (Account, ClosedTrade, OrderIntent, Position, Signal, SymbolSpec, is_crypto_symbol,
                     split_symbol)

EPS = 1e-9


@dataclass
class Violation:
    code: str
    message: str


@dataclass
class RiskState:
    """Estado diário do risco. Persistido no state.json pelo engine."""

    day: date | None = None
    day_start_balance: float = 0.0
    realized_today: float = 0.0
    consecutive_losses: int = 0
    trades_today: int = 0
    seen_closed: set[str] = field(default_factory=set)

    def roll_day(self, today: date, balance: float, reset_streak: bool = True) -> bool:
        """Vira o dia. Com reset_streak, a trava de perdas seguidas dura até o próximo dia."""
        if self.day != today:
            self.day = today
            self.day_start_balance = balance
            self.realized_today = 0.0
            self.trades_today = 0
            if reset_streak:
                self.consecutive_losses = 0
            return True
        return False

    def record(self, trade: ClosedTrade, daily_streak: bool = False) -> bool:
        """Contabiliza um fechamento uma única vez. True se era novo.

        Com `daily_streak`, um fechamento de dia anterior descoberto depois da
        virada não entra na sequência de perdas de hoje (que já foi zerada).
        """
        if trade.position_id in self.seen_closed:
            return False
        self.seen_closed.add(trade.position_id)
        if self.day is None or trade.closed_at.date() == self.day:
            self.realized_today += trade.pnl
            self.trades_today += 1
        if daily_streak and self.day is not None and trade.closed_at.date() < self.day:
            return True
        if trade.pnl < 0:
            self.consecutive_losses += 1
        elif trade.pnl > 0:
            self.consecutive_losses = 0
        return True

    def to_dict(self) -> dict:
        return {
            "day": self.day.isoformat() if self.day else None,
            "day_start_balance": self.day_start_balance,
            "realized_today": round(self.realized_today, 2),
            "consecutive_losses": self.consecutive_losses,
            "trades_today": self.trades_today,
            "seen_closed": sorted(self.seen_closed)[-2000:],
        }

    @classmethod
    def from_dict(cls, d: dict) -> "RiskState":
        return cls(
            day=date.fromisoformat(d["day"]) if d.get("day") else None,
            day_start_balance=float(d.get("day_start_balance", 0.0)),
            realized_today=float(d.get("realized_today", 0.0)),
            consecutive_losses=int(d.get("consecutive_losses", 0)),
            trades_today=int(d.get("trades_today", 0)),
            seen_closed=set(d.get("seen_closed", [])),
        )


class SizerAgent:
    """Lote pelo risco: arredonda PARA BAIXO, nunca força o lote mínimo acima do risco."""

    name = "sizer"

    def __init__(self, cfg: EngineConfig):
        self.cfg = cfg

    def size(self, signal: Signal, spec: SymbolSpec, balance: float,
             prices: dict[str, float] | None = None) -> tuple[float, float, str]:
        per_lot = loss_per_lot(spec, signal.entry, signal.sl, prices)
        if per_lot <= 0:
            return 0.0, 0.0, "sem valor de tick do símbolo ou distância de stop zero"
        budget = balance * self.cfg.risk_per_trade_pct
        raw = budget / per_lot
        steps = math.floor(raw / spec.volume_step + EPS)
        volume = round(steps * spec.volume_step, 8)
        volume = min(volume, spec.volume_max)
        if spec.asset_class == "crypto" and signal.entry > 0:
            # alavancagem baixa: o nocional de uma posição nunca passa de banca × alavancagem
            cap = balance * self.cfg.crypto_leverage / spec.notional(1.0, signal.entry)
            volume = min(volume, round(math.floor(cap / spec.volume_step + EPS) * spec.volume_step, 8))
        if volume < spec.volume_min - EPS:
            return 0.0, 0.0, (
                f"lote mínimo {spec.volume_min} arriscaria {spec.volume_min * per_lot:.2f}, "
                f"acima do orçamento de {budget:.2f}"
            )
        return volume, round(volume * per_lot, 2), f"{volume} lote(s), risco {volume * per_lot:.2f}"


def currency_exposure(symbol: str, side: str) -> dict[str, int]:
    """Comprar EURUSD = +EUR e -USD. Vender inverte. XAUUSD trata XAU como moeda."""
    base, quote = split_symbol(symbol)
    sign = 1 if side == "BUY" else -1
    return {base: sign, quote: -sign}


class RiskLimits:
    name = "risk"

    def __init__(self, cfg: EngineConfig):
        self.cfg = cfg

    def check(
        self,
        intent: OrderIntent,
        spec: SymbolSpec,
        account: Account,
        positions: list[Position],
        state: RiskState,
        *,
        floating_pnl: float = 0.0,
        require_gate: bool,
    ) -> list[Violation]:
        cfg, s = self.cfg, intent.signal
        v: list[Violation] = []

        # SL obrigatório e coerente
        if s.sl <= 0 or (s.side == "BUY" and s.sl >= s.entry) or (s.side == "SELL" and s.sl <= s.entry):
            v.append(Violation("SL_INVALID", f"stop {s.sl} inválido para {s.side} a {s.entry}"))
        if s.tp <= 0 or (s.side == "BUY" and s.tp <= s.entry) or (s.side == "SELL" and s.tp >= s.entry):
            v.append(Violation("TP_INVALID", f"alvo {s.tp} inválido para {s.side} a {s.entry}"))
        if s.rr + 1e-3 < cfg.min_rr:
            v.append(Violation("RR_TOO_LOW", f"RR {s.rr:.2f} < mínimo {cfg.min_rr}"))

        # Lote
        steps = intent.volume / spec.volume_step if spec.volume_step else 0
        if (intent.volume < spec.volume_min - EPS or intent.volume > spec.volume_max + EPS
                or abs(steps - round(steps)) > 1e-6):
            v.append(Violation("VOLUME_INVALID", f"lote {intent.volume} fora das regras do símbolo"))

        # Risco por operação (recalculado aqui — não confia no Sizer)
        cap = account.balance * cfg.risk_per_trade_pct
        if intent.risk_amount <= 0 or intent.risk_amount > cap * 1.0001:
            v.append(Violation("RISK_EXCEEDED", f"risco {intent.risk_amount:.2f} > teto {cap:.2f}"))

        # Posições
        if any(p.symbol == s.symbol for p in positions):
            v.append(Violation("DUPLICATE_SYMBOL", f"já existe posição em {s.symbol}"))
        if len(positions) >= cfg.max_positions:
            v.append(Violation("MAX_POSITIONS", f"{len(positions)} posições abertas (máx. {cfg.max_positions})"))

        # Correlação por moeda
        new_exp = currency_exposure(s.symbol, s.side)
        for ccy, sign in new_exp.items():
            same = sum(1 for p in positions if currency_exposure(p.symbol, p.side).get(ccy) == sign)
            if same >= cfg.max_currency_exposure:
                direction = "comprado" if sign > 0 else "vendido"
                v.append(Violation("CORRELATION", f"já {direction} em {ccy} em {same} posição(ões)"))
                break

        # Trava diária e sequência de perdas
        start = state.day_start_balance or account.balance
        # o saldo também conta: saídas parciais e custos entram antes do fechamento total
        realized = min(state.realized_today, account.balance - start) if state.day_start_balance else state.realized_today
        day_loss = realized + min(floating_pnl, 0.0)
        if day_loss <= -start * cfg.daily_loss_cap_pct:
            v.append(Violation("DAILY_LOSS_HALT",
                               f"perda do dia {day_loss:.2f} atingiu {cfg.daily_loss_cap_pct:.0%} de {start:.2f}"))
        if state.consecutive_losses >= cfg.max_consecutive_losses:
            v.append(Violation("LOSS_STREAK", f"{state.consecutive_losses} perdas seguidas"))

        # Margem (MT5 reporta 0 quando não há posição — ignora)
        if account.margin_level and account.margin_level < cfg.min_margin_level_pct:
            v.append(Violation("MARGIN_LOW", f"margin level {account.margin_level:.0f}%"))

        if spec.asset_class == "crypto":
            v += self._crypto_checks(intent, spec, account, positions)

        if require_gate and not (intent.gate and intent.gate.approved):
            reason = intent.gate.reason if intent.gate else "sem decisão do gate"
            v.append(Violation("GATE_NOT_APPROVED", reason))
        return v

    def _crypto_checks(self, intent: OrderIntent, spec: SymbolSpec, account: Account,
                       positions: list[Position]) -> list[Violation]:
        cfg, s = self.cfg, intent.signal
        v: list[Violation] = []
        price = intent.limit_price or s.entry
        new = spec.notional(intent.volume, price)
        open_notional = sum(p.notional or p.volume * p.entry for p in positions if is_crypto_symbol(p.symbol))
        base = min(account.balance, account.equity) if account.equity > 0 else account.balance
        cap = base * cfg.crypto_leverage
        if new + open_notional > cap * 1.0001:
            v.append(Violation("LEVERAGE_EXCEEDED",
                               f"nocional {new + open_notional:.2f} > {cfg.crypto_leverage:g}x de {base:.2f}"))
        rate = s.context.get("funding_rate")
        if rate is not None:
            paid = rate if s.side == "BUY" else -rate  # funding positivo: comprado paga, vendido recebe
            if paid > cfg.crypto_max_funding_rate:
                v.append(Violation("FUNDING_ADVERSE",
                                   f"funding {rate:+.4%} por período contra {s.side} (máx. {cfg.crypto_max_funding_rate:.4%})"))
        return v
