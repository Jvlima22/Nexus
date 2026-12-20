"""
Laço ao vivo: `paper` (padrão — dados do MT5, ordens na conta simulada) ou
`mt5` (ordens na conta MT5, atrás das travas de validation.py).

A cada NEXUS_POLL_INTERVAL_S: atualiza preços e stops do paper, e quando fecha
um candle H1 novo roda um ciclo completo do Engine. O estado (risco do dia e
metadados das posições) é salvo em runtime/ para sobreviver a reinícios.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone

from .config import EngineConfig
from .engine import Engine, MarketView
from .execution.broker import BrokerError, PaperBroker
from .execution.mt5 import Mt5Broker, Mt5Feed, Mt5Session
from .journal import Journal
from .models import Candle
from .risk import RiskState
from .sinks import SupabaseSink
from .validation import assert_mt5_allowed

logger = logging.getLogger("nexus.live")


def build(cfg: EngineConfig) -> tuple[Engine, Mt5Feed]:
    if cfg.mode == "backtest":
        raise ValueError("Use `python -m nexus_engine backtest` para o modo backtest.")
    report = assert_mt5_allowed(cfg)
    session = Mt5Session(cfg)
    feed = Mt5Feed(session)
    if cfg.mode == "mt5":
        broker = Mt5Broker(cfg, session)
        logger.warning("MODO MT5: ordens vão para a conta %s.", "DEMO" if session.is_demo() else "REAL")
        if report:
            logger.info("Backtest que liberou o modo: %s", report.get("verdict"))
    else:
        broker = PaperBroker(cfg.paper_initial_balance, cfg.commission_per_lot, book_path=cfg.paper_book_path)

    state, pos_meta = RiskState(), {}
    if cfg.state_path.is_file():
        saved = json.loads(cfg.state_path.read_text(encoding="utf-8"))
        state = RiskState.from_dict(saved.get("risk_state", {}))
        pos_meta = saved.get("pos_meta", {})
    journal = Journal(cfg.journal_path)
    journal.event("logger", "start", f"engine iniciado em modo {cfg.mode} (gate {cfg.gate})")
    sink = SupabaseSink.from_env(cfg.mode, cfg.magic)
    return Engine(cfg, broker, journal, state=state, pos_meta=pos_meta, sink=sink), feed


def fetch_market(cfg: EngineConfig, feed: Mt5Feed) -> dict[str, MarketView]:
    market = {}
    for sym in cfg.symbols:
        try:
            h1 = feed.candles(sym, "H1", 300)
            h4 = feed.candles(sym, "H4", 120)
            spec = feed.spec(sym)
            bid, ask = feed.quote(sym)
        except BrokerError as exc:
            logger.warning("%s fora do ciclo: %s", sym, exc)
            continue
        if len(h1) >= 50 and len(h4) >= 55:
            market[sym] = MarketView(h4=h4, h1=h1, spec=spec, bid=bid, ask=ask)
    return market


def _update_paper(broker: PaperBroker, market: dict[str, MarketView], last_bar: dict[str, datetime],
                  now: datetime) -> None:
    for sym, view in market.items():
        broker.set_spec(view.spec)
        seen = last_bar.get(sym)
        for c in view.h1:
            if seen is None or c.time > seen:
                if seen is not None:
                    broker.on_bar(sym, c)
                last_bar[sym] = c.time
        tick = Candle(time=now, open=view.bid, high=view.bid, low=view.bid, close=view.bid)
        broker.on_bar(sym, tick)
        broker.set_price(sym, view.bid, now)


def run(cfg: EngineConfig, once: bool = False) -> None:
    engine, feed = build(cfg)
    last_cycle_bar: datetime | None = None
    paper_bars: dict[str, datetime] = {}
    while True:
        now = datetime.now(timezone.utc)
        try:
            market = fetch_market(cfg, feed)
            if isinstance(engine.broker, PaperBroker):
                _update_paper(engine.broker, market, paper_bars, now)
            newest = max((v.h1[-1].time for v in market.values()), default=None)
            if newest and (once or newest != last_cycle_bar):
                summary = engine.cycle(now, market)
                last_cycle_bar = newest
                logger.info("ciclo do candle %s: %s", newest.isoformat(), summary)
            engine.write_snapshot(cfg.state_path)
        except Exception as exc:  # noqa: BLE001 — o laço não morre por um ciclo ruim
            engine.journal.event("logger", "error", f"ciclo falhou: {type(exc).__name__}: {exc}")
            logger.exception("ciclo falhou")
        if once:
            return
        time.sleep(cfg.poll_interval_s)

