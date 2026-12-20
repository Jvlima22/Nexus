"""
Orquestrador: um ciclo por candle H1 fechado, igual no backtest, no paper e no MT5.

    1. Logger      contabiliza fechamentos (trava diária, sequência de perdas)
    2. StopGuard   protege e ajusta posições abertas (breakeven/trailing)
    3. Scanner     escolhe os candidatos do ciclo
    4. Volume      confirma participação
    5. Signals     gera o sinal (entrada, stop, alvo) — regra fixa
    6. Sizer       lote pelo risco
    7. Risk        pré-checagem (não gasta token com sinal que já seria recusado)
    8. ClaudeGate  aprova ou veta (falha fechada)
    9. Executor    rechecagem completa + envio à corretora
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from .agents.claude_gate import ClaudeGate
from .agents.market import ScannerAgent, SignalAgent, VolumeAgent
from .agents.news import NewsAgent
from .agents.position import PositionManager
from .config import EngineConfig
from .data import market_closed
from .execution.broker import Broker
from .execution.executor import Executor
from .journal import Journal
from .models import Candle, OrderIntent, Position, SymbolSpec, to_jsonable
from .risk import RiskLimits, RiskState, SizerAgent


@dataclass
class MarketView:
    h4: list[Candle]
    h1: list[Candle]
    spec: SymbolSpec
    bid: float
    ask: float
    funding_rate: float | None = None  # perpétuos de cripto: taxa do período atual (0.0001 = 0,01%)


class Engine:
    def __init__(self, cfg: EngineConfig, broker: Broker, journal: Journal,
                 gate: ClaudeGate | None = None, news: NewsAgent | None = None,
                 state: RiskState | None = None, pos_meta: dict | None = None, sink=None):
        self.cfg = cfg
        self.sink = sink  # espelho opcional (SupabaseSink) — só no modo mt5
        self.broker = broker
        self.journal = journal
        self.state = state or RiskState()
        self.pos_meta: dict[str, dict] = pos_meta or {}
        self.scanner = ScannerAgent(cfg)
        self.volume = VolumeAgent(cfg)
        self.signals = SignalAgent(cfg)
        self.sizer = SizerAgent(cfg)
        self.limits = RiskLimits(cfg)
        self.gate = gate or ClaudeGate(cfg)
        self.news = news or NewsAgent(cfg)
        self.executor = Executor(broker, self.limits, journal)
        self.positions_mgr = PositionManager(cfg, broker, journal)
        self.equity_curve: list[tuple[str, float]] = []
        self.paper_bars: dict[str, datetime] = {}  # marca d'água de candles do paper ao vivo
        # posições que sumiram das abertas mas ainda não apareceram no histórico (id -> quando sumiu)
        self.pending_closes: dict[str, datetime] = {}
        self.counters = {"cycles": 0, "signals": 0, "gate_calls": 0, "approved": 0, "vetoed": 0, "filled": 0}

    # ── ciclo ───────────────────────────────────────────────────────────────
    def cycle(self, now: datetime, market: dict[str, MarketView]) -> dict:
        self.counters["cycles"] += 1
        self._sync_closed(now=now, account=self.broker.account())

        positions = self._positions()
        before = {p.id for p in positions}
        self.positions_mgr.manage(positions, {s: m.h1 for s, m in market.items()},
                                  {s: m.spec for s, m in market.items()})
        self._sync_closed()  # fechamentos feitos pelo Stop Guard entram antes de qualquer entrada
        account = self.broker.account()
        positions = self._positions()
        self._track_pending_closes(now, before - {p.id for p in positions})
        if self.sink:
            self.sink.on_account(account)
        self.equity_curve.append((now.isoformat(), account.equity))
        self.equity_curve = self.equity_curve[-3000:]

        if market_closed(now):
            # forex/ouro fecham no fim de semana; cripto opera 24/7
            market = {s: m for s, m in market.items() if m.spec.asset_class == "crypto"}
            if not market:
                self.journal.event("scanner", "idle", "mercado fechado (fim de semana)")
                return self._summary()
        if len(positions) >= self.cfg.max_positions:
            return self._summary()
        if self.pending_closes:
            self.journal.event("risk", "wait_close",
                               "entradas pausadas: fechamento ainda não apareceu no histórico da corretora",
                               positions=sorted(self.pending_closes))
            return self._summary()

        ranked = self.scanner.rank({s: (m.h4, m.h1) for s, m in market.items()},
                                   skip={p.symbol for p in positions})
        if ranked:
            self.journal.event("scanner", "ranked", ", ".join(f"{r.symbol}({r.score})" for r in ranked),
                               candidates=[r.__dict__ for r in ranked])

        floating = account.equity - account.balance
        prices = self.broker.prices()
        for r in ranked:
            view = market[r.symbol]
            ok, why = self.volume.confirm(view.h1)
            if not ok:
                self.journal.event("volume", "veto", f"{r.symbol}: {why}")
                continue
            signal, why = self.signals.evaluate(r.symbol, view.h4, view.h1, view.spec, view.bid, view.ask)
            if signal is None:
                self.journal.event("signals", "skip", f"{r.symbol}: {why}")
                continue
            if view.funding_rate is not None:
                signal.context["funding_rate"] = view.funding_rate
            self.counters["signals"] += 1
            self.journal.event("signals", "signal",
                               f"{signal.side} {signal.symbol} entrada {signal.entry} SL {signal.sl} "
                               f"TP {signal.tp} (RR {signal.rr:.2f})", signal_id=signal.id)

            volume, risk_amount, why = self.sizer.size(signal, view.spec, account.balance, prices)
            if volume <= 0:
                self.journal.event("sizer", "veto", f"{signal.symbol}: {why}", signal_id=signal.id)
                continue
            self.journal.event("sizer", "sized", f"{signal.symbol}: {why}", signal_id=signal.id)
            intent = OrderIntent(signal=signal, volume=volume, risk_amount=risk_amount)

            pre = self.limits.check(intent, view.spec, account, positions, self.state,
                                    floating_pnl=floating, require_gate=False)
            if pre:
                self.journal.event("risk", "veto", f"{signal.symbol}: " + "; ".join(v.message for v in pre),
                                   signal_id=signal.id, codes=[v.code for v in pre])
                if any(v.code in ("MAX_POSITIONS", "DAILY_LOSS_HALT", "LOSS_STREAK") for v in pre):
                    break
                continue

            headlines = self.news.headlines_for(signal.symbol) if self.cfg.gate == "claude" else []
            if self.cfg.gate == "claude":
                self.journal.event("news", "headlines", f"{signal.symbol}: {len(headlines)} manchete(s)",
                                   signal_id=signal.id)
            decision = self.gate.review(signal, headlines, {
                "posicoes_abertas": [f"{p.side} {p.symbol}" for p in positions],
            })
            if decision.source == "claude":
                self.counters["gate_calls"] += 1
            intent.gate = decision
            if not decision.approved:
                self.counters["vetoed"] += 1
                self.journal.event("claude_gate", "veto", f"{signal.symbol}: {decision.reason}",
                                   signal_id=signal.id, source=decision.source, latency_ms=decision.latency_ms)
                continue
            self.counters["approved"] += 1
            self.journal.event("claude_gate", "approve", f"{signal.symbol}: {decision.reason}",
                               signal_id=signal.id, source=decision.source, latency_ms=decision.latency_ms)

            self._sync_closed()
            pos, _ = self.executor.execute(intent, view.spec, self.state)
            if pos:
                if self.sink:
                    self.sink.on_fill(pos, intent)
                self.counters["filled"] += 1
                positions.append(pos)
                self.pos_meta[pos.id] = {"initial_sl": pos.initial_sl, "risk_amount": pos.risk_amount,
                                         "signal_id": pos.signal_id}
            if len(positions) >= self.cfg.max_positions:
                break
        return self._summary()

    # ── apoio ───────────────────────────────────────────────────────────────
    def _positions(self) -> list[Position]:
        out = self.broker.positions()
        for p in out:
            meta = self.pos_meta.get(p.id)
            if meta:
                p.initial_sl = meta.get("initial_sl", p.initial_sl)
                p.risk_amount = meta.get("risk_amount", p.risk_amount)
                p.signal_id = meta.get("signal_id", p.signal_id)
        return out

    def _sync_closed(self, now: datetime | None = None, account=None) -> None:
        """Contabiliza fechamentos novos. No início do ciclo (`now`), também vira o dia:

        * fechamentos de dias anteriores entram no dia em que aconteceram (antes da virada);
        * a banca de abertura do dia desconta o que já fechou hoje antes deste ciclo;
        * no primeiro uso (sem estado salvo), histórico antigo é só marcado como visto.
        """
        new = sorted((t for t in self.broker.closed_trades() if t.position_id not in self.state.seen_closed),
                     key=lambda t: t.closed_at)
        if now is None:
            for t in new:
                self._record(t)
            return
        today = now.date()
        before = [t for t in new if t.closed_at.date() < today]
        todays = [t for t in new if t.closed_at.date() >= today]
        for t in before:
            if self.state.day is None:
                self.state.seen_closed.add(t.position_id)
            else:
                self._record(t)
        start = account.balance - sum(t.pnl for t in todays)
        if self.state.roll_day(today, start, reset_streak=self.cfg.streak_reset == "daily"):
            self.journal.event("logger", "day", f"novo dia {today} | banca de abertura {start:.2f}")
        for t in todays:
            self._record(t)

    PENDING_CLOSE_TIMEOUT = timedelta(minutes=30)

    def _track_pending_closes(self, now: datetime, vanished: set[str]) -> None:
        """Bloqueia entradas enquanto um fechamento não estiver contabilizado no risco do dia."""
        for pid in vanished:
            if pid not in self.state.seen_closed:
                self.pending_closes.setdefault(pid, now)
        for pid, since in list(self.pending_closes.items()):
            if pid in self.state.seen_closed:
                del self.pending_closes[pid]
            elif now - since > self.PENDING_CLOSE_TIMEOUT:
                del self.pending_closes[pid]
                self.journal.event("risk", "error",
                                   f"posição {pid} fechada sem registro no histórico após 30 min; "
                                   "o resultado dela não entrou no limite diário", position_id=pid)

    def _record(self, t) -> None:
        meta = self.pos_meta.pop(t.position_id, None)
        if meta and not t.r_multiple and meta.get("risk_amount"):
            t.r_multiple = round(t.pnl / meta["risk_amount"], 3)
        if self.state.record(t, daily_streak=self.cfg.streak_reset == "daily"):
            if self.sink:
                self.sink.on_close(t)
            kind = "win" if t.pnl > 0 else "loss" if t.pnl < 0 else "flat"
            self.journal.event("logger", kind,
                               f"{t.side} {t.symbol} fechada ({t.reason}) | P&L {t.pnl:+.2f} ({t.r_multiple:+.2f}R)",
                               position_id=t.position_id, pnl=t.pnl, r=t.r_multiple, reason=t.reason)

    def _summary(self) -> dict:
        return dict(self.counters)

    def snapshot(self) -> dict:
        account = self.broker.account()
        return to_jsonable({
            "mode": self.cfg.mode,
            "broker": self.broker.name,
            "gate": self.cfg.gate,
            "model": self.cfg.claude_model if self.cfg.gate == "claude" else None,
            "updated_at": (self.journal.clock or datetime.now().astimezone()).isoformat(),
            "account": account,
            "positions": self._positions(),
            "risk": {**self.state.to_dict(), "limits": {
                "risk_per_trade_pct": self.cfg.risk_per_trade_pct,
                "max_positions": self.cfg.max_positions,
                "daily_loss_cap_pct": self.cfg.daily_loss_cap_pct,
                "max_consecutive_losses": self.cfg.max_consecutive_losses,
                "min_rr": self.cfg.min_rr,
            }},
            "counters": self.counters,
            "agents": self.journal.agents,
            "recent": list(self.journal.recent)[-80:],
            "equity_curve": self.equity_curve[-500:],
            "closed": [t for t in self.broker.closed_trades()][-50:],
        })

    def write_snapshot(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        snap = self.snapshot()
        snap["risk"].pop("seen_closed", None)
        snap["pos_meta"] = self.pos_meta
        snap["risk_state"] = self.state.to_dict()
        snap["paper_bars"] = {k: v.isoformat() for k, v in self.paper_bars.items()}
        snap["pending_closes"] = {k: v.isoformat() for k, v in self.pending_closes.items()}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(snap, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)
