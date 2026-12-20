"""
Executor — a última porta. No instante do envio ele relê da corretora a conta,
as posições e a cotação (o Claude pode ter levado segundos), recalcula o risco
no preço real de execução e refaz TODAS as checagens, agora exigindo a
aprovação do Claude Gate. Qualquer violação recusa a ordem. Nada chega à
corretora por outro caminho.
"""
from __future__ import annotations

from ..data import loss_per_lot
from ..journal import Journal
from ..models import OrderIntent, Position, SymbolSpec
from ..risk import RiskLimits, RiskState, Violation
from .broker import Broker, BrokerError


class Executor:
    name = "executor"

    def __init__(self, broker: Broker, limits: RiskLimits, journal: Journal):
        self.broker = broker
        self.limits = limits
        self.journal = journal

    def execute(self, intent: OrderIntent, spec: SymbolSpec, state: RiskState
                ) -> tuple[Position | None, list[Violation]]:
        s = intent.signal
        try:
            account = self.broker.account()
            positions = self.broker.positions()
            bid, ask = self.broker.quote(s.symbol)
            prices = self.broker.prices()
        except BrokerError as exc:
            return self._refuse(s, [Violation("BROKER_STATE", f"estado da corretora indisponível: {exc}")])

        exec_price = ask if s.side == "BUY" else bid
        extra: list[Violation] = []
        if (s.side == "BUY" and exec_price <= s.sl) or (s.side == "SELL" and exec_price >= s.sl):
            extra.append(Violation("SL_INVALID", f"preço de execução {exec_price} já passou do stop {s.sl}"))
        # risco no preço real de execução (nunca menor que o calculado no sinal)
        risk_now = round(loss_per_lot(spec, exec_price, s.sl, prices) * intent.volume, 2)
        intent.risk_amount = max(intent.risk_amount, risk_now)
        intent.limit_price = exec_price  # a corretora não pode executar pior que isto

        violations = extra + self.limits.check(
            intent, spec, account, positions, state,
            floating_pnl=account.equity - account.balance, require_gate=True,
        )
        if violations:
            return self._refuse(s, violations)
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

    def _refuse(self, s, violations: list[Violation]) -> tuple[None, list[Violation]]:
        self.journal.event("executor", "refused",
                           f"{s.symbol} {s.side} recusada: " + "; ".join(v.code for v in violations),
                           signal_id=s.id, violations=[v.__dict__ for v in violations])
        return None, violations
