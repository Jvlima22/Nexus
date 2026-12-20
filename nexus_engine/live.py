"""
Laço ao vivo: `paper` (padrão — ordens na conta simulada), `mt5` (ordens na conta
MT5) ou `crypto` (ordens na corretora de perpétuos, testnet por padrão), os dois
últimos atrás das travas de validation.py. O feed vem do MT5 (NEXUS_MARKET=fx) ou
da corretora de cripto via ccxt (NEXUS_MARKET=crypto), com websocket de cotação.

A cada NEXUS_POLL_INTERVAL_S: atualiza preços e stops do paper, e quando fecha
um candle H1 novo roda um ciclo completo do Engine. O estado (risco do dia e
metadados das posições) é salvo em runtime/ para sobreviver a reinícios.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import time
from dataclasses import replace
from datetime import datetime, timezone

from .config import REPO_ROOT, CryptoCredentials, EngineConfig
from .engine import Engine, MarketView
from .execution.broker import BrokerError, PaperBroker
from .execution.crypto import CryptoBroker, CryptoFeed, CryptoSession
from .execution.mt5 import Mt5Broker, Mt5Feed, Mt5Session
from .journal import Journal
from .models import Candle
from .risk import RiskState
from .sinks import SupabaseSink
from .validation import assert_live_allowed

logger = logging.getLogger("nexus.live")


def build(cfg: EngineConfig) -> tuple[Engine, Mt5Feed | CryptoFeed]:
    if cfg.mode == "backtest":
        raise ValueError("Use `python -m nexus_engine backtest` para o modo backtest.")
    report = assert_live_allowed(cfg)
    if cfg.market == "crypto":
        session = CryptoSession(cfg, credentials=CryptoCredentials.from_env() if cfg.mode == "crypto" else None)
        feed = CryptoFeed(session)
        if cfg.mode == "crypto":
            broker = CryptoBroker(cfg, session, feed)  # recusa sem chave ou rede real sem liberação
            logger.warning("MODO CRYPTO: ordens vão para %s %s.", session.exchange_id,
                           "TESTNET" if session.testnet else "CONTA REAL")
        else:
            broker = PaperBroker(cfg.paper_initial_balance, cfg.commission_per_lot,
                                 book_path=cfg.paper_book_path)
        feed.start_stream(cfg.symbols)
        return _assemble(cfg, broker), feed
    session = Mt5Session(cfg)
    feed = Mt5Feed(session)
    if cfg.mode == "mt5":
        broker = Mt5Broker(cfg, session)
        logger.warning("MODO MT5: ordens vão para a conta %s.", "DEMO" if session.is_demo() else "REAL")
        if report:
            logger.info("Backtest que liberou o modo: %s", report.get("verdict"))
    else:
        broker = PaperBroker(cfg.paper_initial_balance, cfg.commission_per_lot, book_path=cfg.paper_book_path)
    return _assemble(cfg, broker), feed


def _assemble(cfg: EngineConfig, broker) -> Engine:
    state, pos_meta, paper_bars, saved = RiskState(), {}, {}, {}
    if cfg.state_path.is_file():
        saved = json.loads(cfg.state_path.read_text(encoding="utf-8"))
        state = RiskState.from_dict(saved.get("risk_state", {}))
        pos_meta = saved.get("pos_meta", {})
        paper_bars = {k: datetime.fromisoformat(v) for k, v in saved.get("paper_bars", {}).items()}
    journal = Journal(cfg.journal_path)
    journal.event("logger", "start", f"engine iniciado em modo {cfg.mode} (gate {cfg.gate})")
    sink = SupabaseSink.from_env(cfg.mode, cfg.magic)
    engine = Engine(cfg, broker, journal, state=state, pos_meta=pos_meta, sink=sink)
    engine.paper_bars = paper_bars
    if saved:
        engine.pending_closes = {k: datetime.fromisoformat(v)
                                 for k, v in saved.get("pending_closes", {}).items()}
    return engine


def fetch_market(cfg: EngineConfig, feed: Mt5Feed | CryptoFeed, journal: Journal | None = None) -> dict[str, MarketView]:
    market, failures = {}, []
    # O paper é em USD. O tick_value do MT5 vem na moeda da conta do terminal: só
    # serve ao paper se ela for USD; senão o paper usa a tabela aproximada.
    keep_tick_value = cfg.mode != "paper"
    if not keep_tick_value:
        try:
            # perpétuo linear liquida em stablecoin: o valor do tick já está em ~USD
            keep_tick_value = feed.account_currency().upper() in ("USD", "USDT", "USDC")
        except (BrokerError, AttributeError):
            keep_tick_value = False
    for sym in cfg.symbols:
        try:
            h1 = feed.candles(sym, "H1", 300)
            h4 = feed.candles(sym, "H4", 120)
            spec = feed.spec(sym)
            if not keep_tick_value:
                spec = replace(spec, tick_value=None)
            bid, ask = feed.quote(sym)
        except BrokerError as exc:
            failures.append(f"{sym}: {exc}")
            continue
        funding = feed.funding_rate(sym) if hasattr(feed, "funding_rate") else None
        if len(h1) >= 50 and len(h4) >= 55:
            market[sym] = MarketView(h4=h4, h1=h1, spec=spec, bid=bid, ask=ask, funding_rate=funding)
    if failures and journal is not None:
        journal.event("scanner", "error", f"{len(failures)} símbolo(s) sem dados ({feed.name}): {failures[0]}",
                      failures=failures)
    return market


def _update_paper(broker: PaperBroker, market: dict[str, MarketView], last_bar: dict[str, datetime],
                  now: datetime) -> None:
    """Atualiza stops/alvos do paper. Repõe os candles perdidos enquanto o engine
    esteve parado (marca d'água persistida), para posições restauradas do disco."""
    for sym, view in market.items():
        broker.set_spec(view.spec)
        seen = last_bar.get(sym)
        if seen is None:
            opened = [p.opened_at for p in broker.positions() if p.symbol == sym]
            seen = min(opened) if opened else view.h1[-1].time
        for c in view.h1:
            if c.time > seen:
                broker.on_bar(sym, c)  # on_bar ignora candles anteriores à abertura da posição
        last_bar[sym] = max(seen, view.h1[-1].time)
        tick = Candle(time=now, open=view.bid, high=view.bid, low=view.bid, close=view.bid)
        broker.on_bar(sym, tick)
        broker.set_price(sym, view.bid, now)


def run(cfg: EngineConfig, once: bool = False) -> None:
    """Laço ao vivo. Com `once`, roda um ciclo e levanta a exceção se ele falhar
    (o agendador do Windows vê o código de saída e tenta de novo)."""
    engine, feed = build(cfg)
    try:
        _loop(cfg, engine, feed, once)
    finally:
        if hasattr(feed, "stop_stream"):
            feed.stop_stream()


def _loop(cfg: EngineConfig, engine: Engine, feed, once: bool) -> None:
    last_cycle_bar: datetime | None = None
    while True:
        now = datetime.now(timezone.utc)
        try:
            market = fetch_market(cfg, feed, engine.journal)
            if isinstance(engine.broker, PaperBroker):
                _update_paper(engine.broker, market, engine.paper_bars, now)
            newest = max((v.h1[-1].time for v in market.values()), default=None)
            if once and newest is None:
                raise BrokerError(f"nenhum símbolo com dados ({feed.name})")
            if newest and (once or newest != last_cycle_bar):
                summary = engine.cycle(now, market)
                last_cycle_bar = newest
                logger.info("ciclo do candle %s: %s", newest.isoformat(), summary)
            engine.write_snapshot(cfg.state_path)
            notify_daily(cfg, engine, now)
        except Exception as exc:  # noqa: BLE001 — o laço contínuo não morre por um ciclo ruim
            engine.journal.event("logger", "error", f"ciclo falhou: {type(exc).__name__}: {exc}")
            logger.exception("ciclo falhou")
            if once:
                raise
        if once:
            return
        time.sleep(cfg.poll_interval_s)


def notify_daily(cfg: EngineConfig, engine: Engine, now: datetime) -> None:
    """E-mail diário (mesmo do bot antigo, via nexus_notifier) a partir das 22h UTC,
    uma vez por dia, só se GMAIL_APP_PASS estiver configurado. Falha não para o robô."""
    if not os.environ.get("GMAIL_APP_PASS") or now.hour < 22:
        return
    marker = cfg.runtime_dir / f"email-{cfg.mode}-{now.date().isoformat()}.sent"
    if marker.exists():
        return
    try:
        sys.path.insert(0, str(REPO_ROOT))
        from nexus_notifier import enviar_email  # noqa: PLC0415 — opcional, fica na raiz

        acc = engine.broker.account()
        ops = [{"symbol": p.symbol, "side": p.side, "lots": p.volume, "entry": p.entry, "sl": p.sl,
                "tp": p.tp, "rr": round(abs(p.tp - p.entry) / abs(p.entry - p.initial_sl), 2)
                if p.entry != p.initial_sl else 0, "ticket": p.id} for p in engine.broker.positions()]
        if enviar_email({"data": now.isoformat(), "saldo": acc.balance, "equity": acc.equity,
                         "operacoes": ops, "ignorados": [], "modo": cfg.mode}):
            marker.write_text("ok", encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        logger.warning("e-mail diário falhou: %s", exc)
