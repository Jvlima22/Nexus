"""
Executor — a última porta. Refaz TODAS as checagens de risco no instante do
envio (agora exigindo a aprovação do Claude Gate) e recusa qualquer ordem fora
dos limites. Só então chama a corretora. Nada chega à corretora por outro caminho.
"""
from __future__ import annotations

from ..journal import Journal
from ..models import Account, OrderIntent, Position, SymbolSpec
from ..risk import RiskLimits, RiskState, Violation
from .broker import Broker, BrokerError


class Executor:
    name = "executor"

    def __init__(self, broker: Broker, limits: RiskLimits, journal: Journal):
        self.broker = broker
        self.limits = limits
        self.journal = journal

    def execute(self, intent: OrderIntent, spec: SymbolSpec, account: Account,
                positions: list[Position], state: RiskState, floating_pnl: float = 0.0
                ) -> tuple[Position | None, list[Violation]]:
        s = intent.signal
        violations = self.limits.check(intent, spec, account, positions, state,
                                       floating_pnl=floating_pnl, require_gate=True)
        if violations:
            self.journal.event("executor", "refused",
                               f"{s.symbol} {s.side} recusada: " + "; ".join(v.code for v in violations),
                               signal_id=s.id, violations=[v.__dict__ for v in violations])
            return None, violations
        try:
            pos = self.broker.submit(intent)
        except BrokerError as exc:
            self.journal.event("executor", "error", f"{s.symbol}: {exc}", signal_id=s.id)
            return None, [Violation("BROKER_ERROR", str(exc))]
        self.journal.event(
            "executor", "filled",
            f"{pos.side} {pos.symbol} {pos.volume} lote(s) a {pos.entry} | SL {pos.sl} TP {pos.tp}",
            signal_id=s.id, position_id=pos.id, risk=intent.risk_amount, broker=self.broker.name,
        )
        return pos, []
