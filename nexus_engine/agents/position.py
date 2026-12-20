"""
Gestão das posições abertas, determinística:

  StopGuard   — toda posição precisa ter stop. Sem stop: recoloca o stop
                original; se a corretora recusar, fecha a posição.
  TakeProfit  — toda posição precisa ter alvo do lado certo (o alvo fica na
                corretora; aqui só verificamos e recolocamos se sumir).
  Trailing    — breakeven quando o preço anda X% do caminho até o alvo; depois
                trailing por ATR(14) H1 a partir de +N R. O stop só anda a favor.
"""
from __future__ import annotations

from ..config import EngineConfig
from ..journal import Journal
from ..models import Candle, Position, SymbolSpec
from ..indicators import atr
from ..execution.broker import Broker, BrokerError


class PositionManager:
    def __init__(self, cfg: EngineConfig, broker: Broker, journal: Journal):
        self.cfg = cfg
        self.broker = broker
        self.journal = journal

    def manage(self, positions: list[Position], h1_by_symbol: dict[str, list[Candle]],
               specs: dict[str, SymbolSpec]) -> None:
        for pos in positions:
            # Uma falha numa posição não pode deixar as outras sem gestão neste ciclo.
            try:
                self._manage_one(pos, h1_by_symbol.get(pos.symbol, []), specs)
            except BrokerError as exc:
                self.journal.event("stop_guard", "error", f"{pos.symbol}: {exc} (tenta de novo no próximo ciclo)",
                                   position_id=pos.id)

    def _manage_one(self, pos: Position, h1: list[Candle], specs: dict[str, SymbolSpec]) -> None:
        spec = specs.get(pos.symbol) or self.broker.spec(pos.symbol)
        if not self._guard_stop(pos):
            return
        bid, ask = self.broker.quote(pos.symbol)
        price = bid if pos.side == "BUY" else ask
        new_sl = self.next_stop(pos, price, h1, spec)
        if new_sl is not None:
            self.broker.modify_sl(pos.id, new_sl)
            pos.sl = new_sl

    def next_stop(self, pos: Position, price: float, h1: list[Candle], spec: SymbolSpec) -> float | None:
        """Novo stop (só se melhorar), ou None. Puro — testável sem corretora."""
        d = pos.direction
        risk = abs(pos.entry - pos.initial_sl)
        if risk <= 0:
            return None
        profit = (price - pos.entry) * d
        candidates: list[tuple[float, str]] = []

        tp_dist = abs(pos.tp - pos.entry)
        if tp_dist > 0 and profit >= tp_dist * self.cfg.breakeven_at_tp_fraction:
            candidates.append((pos.entry, "breakeven"))

        a = atr(h1, 14) if h1 else None
        if a and profit >= risk * self.cfg.trail_start_r:
            candidates.append((price - d * a * self.cfg.trail_atr_mult, "trailing"))

        best = None
        for level, why in candidates:
            level = round(level, spec.digits)
            improves = (level - pos.sl) * d > spec.point / 2
            stays_behind_price = (price - level) * d > 0
            if improves and stays_behind_price and (best is None or (level - best[0]) * d > 0):
                best = (level, why)
        if best is None:
            return None
        agent = "take_profit" if best[1] == "breakeven" else "stop_guard"
        self.journal.event(agent, best[1], f"{pos.symbol} stop {pos.sl} → {best[0]}",
                           position_id=pos.id, price=price)
        return best[0]

    def _guard_stop(self, pos: Position) -> bool:
        """True se a posição segue aberta e protegida."""
        missing_sl = pos.sl <= 0
        missing_tp = pos.tp <= 0
        if not (missing_sl or missing_tp):
            return True
        if missing_sl and pos.initial_sl > 0:
            try:
                self.broker.modify_sl(pos.id, pos.initial_sl)
                pos.sl = pos.initial_sl
                self.journal.event("stop_guard", "restored", f"{pos.symbol} sem stop: stop recolocado",
                                   position_id=pos.id)
                return True
            except BrokerError:
                pass
        if missing_sl:
            self.broker.close(pos.id, "stop_guard")
            self.journal.event("stop_guard", "halt", f"{pos.symbol} sem stop e sem como recolocar: fechada",
                               position_id=pos.id)
            return False
        self.journal.event("take_profit", "warning", f"{pos.symbol} está sem alvo na corretora",
                           position_id=pos.id)
        return True
