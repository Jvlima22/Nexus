"""Conector de perpétuos de cripto: tudo com uma corretora falsa (nenhuma chamada de rede)."""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from nexus_engine.backtest import run_backtest
from nexus_engine.config import HARD_MAX_LEVERAGE, EngineConfig
from nexus_engine.data import crypto_spec, spec_for
from nexus_engine.engine import Engine, MarketView
from nexus_engine.execution.broker import BrokerError, PaperBroker
from nexus_engine.execution.crypto import CryptoBroker, CryptoFeed, CryptoSession, client_order_id
from nexus_engine.execution.crypto_stream import MarketStream
from nexus_engine.execution.executor import Executor
from nexus_engine.journal import Journal
from nexus_engine.models import Account, GateDecision, OrderIntent, Position, Signal, is_crypto_symbol, split_symbol
from nexus_engine.risk import RiskLimits, RiskState, SizerAgent, currency_exposure
from nexus_engine.validation import NotAllowed, assert_live_allowed

from conftest import make_series

NOW = datetime(2026, 12, 20, 15, 30, tzinfo=timezone.utc)  # domingo: forex fechado, cripto aberta


# ── corretora falsa ──────────────────────────────────────────────────────────

def _market(base, tick, step, minimum, linear=True, swap=True, quote="USDT"):
    return {"id": f"{base}{quote}", "symbol": f"{base}/{quote}:{quote}", "base": base, "quote": quote,
            "settle": quote if linear else base, "swap": swap, "linear": linear, "active": True,
            "contractSize": 1.0, "precision": {"price": tick, "amount": step},
            "limits": {"amount": {"min": minimum, "max": 1000.0}}}


class FakeExchange:
    precisionMode = 4  # TICK_SIZE

    def __init__(self, exchange_id="bybit"):
        self.id = exchange_id
        self.apiKey = "k"
        self.markets = {
            "BTC/USDT:USDT": _market("BTC", 0.1, 0.001, 0.001),
            "ETH/USDT:USDT": _market("ETH", 0.01, 0.01, 0.01),
            "BTC/USD:BTC": _market("BTC", 0.5, 1, 1, linear=False, quote="USD"),  # inverso: fora
            "BTC/USDT": {**_market("BTC", 0.01, 0.0001, 0.0001), "swap": False, "symbol": "BTC/USDT"},
        }
        self.calls: list[tuple] = []
        self.bid, self.ask = 100_000.0, 100_000.5
        self.positions: dict[str, dict] = {}
        self.my_trades: list[dict] = []
        self.balance = 10_000.0
        self.fill_ratio = 1.0
        self.attach_stop = True       # bybit: stop anexado aparece na posição
        self.fail: set[str] = set()   # nomes de métodos que levantam erro
        self.ohlcv: list[list] = []
        self._oid = 0

    def _maybe_fail(self, name):
        self.calls.append((name,))
        if name in self.fail:
            raise RuntimeError(f"{name} recusado")

    def load_markets(self, reload=False):
        return self.markets

    def amount_to_precision(self, symbol, amount):
        step = self.markets[symbol]["precision"]["amount"]
        return str(int(amount / step + 1e-9) * step)

    def price_to_precision(self, symbol, price):
        tick = self.markets[symbol]["precision"]["price"]
        return str(round(round(price / tick) * tick, 8))

    def fetch_ticker(self, symbol):
        self._maybe_fail("fetch_ticker")
        return {"bid": self.bid, "ask": self.ask}

    def fetch_order_book(self, symbol, limit=None):
        return {"bids": [[self.bid, 1]], "asks": [[self.ask, 1]]}

    def fetch_ohlcv(self, symbol, timeframe, since=None, limit=None):
        self._maybe_fail("fetch_ohlcv")
        self.calls.append(("ohlcv", timeframe))
        step = 3600_000 if timeframe == "1h" else 4 * 3600_000
        return [r for r in self.ohlcv if r[6] == step][-(limit or 500):] if self.ohlcv else []

    def fetch_funding_rate(self, symbol):
        self.calls.append(("funding", symbol))
        return {"fundingRate": 0.0001}

    def set_position_mode(self, hedged, symbol=None):
        self.calls.append(("position_mode", hedged))

    def set_margin_mode(self, mode, symbol):
        self._maybe_fail("set_margin_mode")
        self.calls.append(("margin", mode, symbol))

    def set_leverage(self, lev, symbol):
        self._maybe_fail("set_leverage")
        self.calls.append(("leverage", lev, symbol))

    def create_order(self, symbol, type_, side, amount, price=None, params=None):
        params = dict(params or {})
        self.calls.append(("create_order", symbol, type_, side, amount, price, params))
        self._oid += 1
        oid = f"O{self._oid}"
        if "stopLossPrice" in params or "takeProfitPrice" in params:
            if "create_stop" in self.fail and "stopLossPrice" in params:
                raise RuntimeError("stop recusado")
            return {"id": oid, "status": "open"}
        if params.get("reduceOnly"):
            self.positions.pop(symbol, None)
            return {"id": oid, "status": "closed", "filled": amount}
        filled = round(amount * self.fill_ratio, 6)
        px = self.ask if side == "buy" else self.bid
        if filled > 0:
            self.positions[symbol] = {
                "symbol": symbol, "side": "long" if side == "buy" else "short", "contracts": filled,
                "entryPrice": px, "unrealizedPnl": 0.0,
                "stopLossPrice": params.get("stopLoss", {}).get("triggerPrice") if self.attach_stop else None,
                "takeProfitPrice": params.get("takeProfit", {}).get("triggerPrice") if self.attach_stop else None,
            }
            self.my_trades.append({"order": oid, "side": side, "amount": filled, "price": px,
                                   "timestamp": int(time.time() * 1000),
                                   "fee": {"cost": 0.5, "currency": "USDT"}})
        return {"id": oid, "status": "closed", "filled": filled, "average": px if filled else None}

    def fetch_order(self, oid, symbol, params=None):
        raise RuntimeError("não usado")

    def cancel_order(self, oid, symbol, params=None):
        self.calls.append(("cancel", oid, dict(params or {})))
        return {"id": oid}

    def fetch_positions(self, symbols=None):
        self.calls.append(("fetch_positions",))
        return [dict(p) for p in self.positions.values()]

    def fetch_balance(self):
        return {"total": {"USDT": self.balance}}

    def fetch_my_trades(self, symbol, since=None):
        return [t for t in self.my_trades if (t["timestamp"] or 0) >= (since or 0)]

    def private_post_v5_position_trading_stop(self, req):
        self._maybe_fail("trading_stop")
        self.calls.append(("trading_stop", req))
        u = next(k for k, m in self.markets.items() if m["id"] == req["symbol"] and m["linear"] and m["swap"])
        if u in self.positions:
            self.positions[u]["stopLossPrice"] = float(req["stopLoss"])
        return {"retCode": 0}

    # ajuda dos testes: o stop/alvo da corretora executou
    def hit_exit(self, symbol, price):
        p = self.positions.pop(symbol)
        self.my_trades.append({"order": "EXIT", "side": "sell" if p["side"] == "long" else "buy",
                               "amount": p["contracts"], "price": price, "timestamp": int(time.time() * 1000) + 5,
                               "fee": {"cost": 0.5, "currency": "USDT"}})

    def created(self, kind=None):
        rows = [c for c in self.calls if c[0] == "create_order"]
        return rows


@pytest.fixture
def ccfg(tmp_path) -> EngineConfig:
    return EngineConfig(mode="crypto", crypto_enabled=True, gate="off", symbols=["BTCUSDT", "ETHUSDT"],
                        runtime_dir=tmp_path / "runtime")


def _broker(ccfg, ex=None, **kw):
    ex = ex or FakeExchange()
    session = CryptoSession(ccfg, exchange=ex)
    feed = CryptoFeed(session)
    return CryptoBroker(ccfg, session, feed, sleep=lambda s: None, **kw), ex


def _intent(side="BUY", entry=100_000.5, sl=99_000.0, tp=101_500.0, volume=0.05, risk=50.0, limit=None):
    s = Signal(id=f"BTCUSDT-{side}-2026122015", symbol="BTCUSDT", side=side, entry=entry, sl=sl, tp=tp,
               time=NOW)
    return OrderIntent(s, volume, risk, gate=GateDecision(True, "ok", "claude"), limit_price=limit)


# ── símbolos, config e travas ────────────────────────────────────────────────

def test_symbol_helpers():
    assert split_symbol("EURUSD") == ("EUR", "USD") and split_symbol("XAUUSD") == ("XAU", "USD")
    assert split_symbol("BTCUSDT") == ("BTC", "USDT") and split_symbol("DOGEUSDT") == ("DOGE", "USDT")
    assert is_crypto_symbol("1000PEPEUSDT") and not is_crypto_symbol("EURUSD")
    assert currency_exposure("DOGEUSDT", "SELL") == {"DOGE": -1, "USDT": 1}
    spec = crypto_spec("BTCUSDT", tick_size=0.1, volume_step=0.001)
    assert spec.pip == 0.1 and spec.digits == 1 and spec.tick_value == pytest.approx(0.1)
    assert spec_for("ETHUSDT").asset_class == "crypto" and spec_for("EURUSD").asset_class == "fx"
    assert client_order_id("BTCUSDT-BUY-2026122015/x") == "nexus-BTCUSDT-BUY-2026122015x"


def test_config_caps_and_defaults(tmp_path):
    c = EngineConfig(mode="crypto", crypto_leverage=10, runtime_dir=tmp_path)
    assert c.market == "crypto" and c.crypto_leverage == HARD_MAX_LEVERAGE == 3.0
    assert c.symbols[0] == "BTCUSDT" and c.crypto_testnet is True and c.crypto_enabled is False
    with pytest.raises(ValueError):
        EngineConfig(market="crypto", symbols=["EURUSD"], runtime_dir=tmp_path)
    with pytest.raises(ValueError):
        EngineConfig(mode="mt5", market="crypto", runtime_dir=tmp_path)


def test_from_env_crypto(monkeypatch, tmp_path):
    import nexus_engine.config as config
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    for k in ("NEXUS_SYMBOLS", "NEXUS_POLL_INTERVAL_S", "NEXUS_CRYPTO_LEVERAGE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NEXUS_MODE", "paper")
    monkeypatch.setenv("NEXUS_MARKET", "crypto")
    monkeypatch.setenv("NEXUS_CRYPTO_LEVERAGE", "50")
    c = config.EngineConfig.from_env(runtime_dir=tmp_path / "rt")
    assert c.market == "crypto" and c.mode == "paper" and c.poll_interval_s == 15
    assert c.crypto_leverage == 3.0 and "ETHUSDT" in c.symbols


def test_live_gates_for_crypto(ccfg):
    with pytest.raises(NotAllowed):
        assert_live_allowed(replace(ccfg, crypto_enabled=False))
    assert assert_live_allowed(ccfg) is None  # testnet: só a flag
    real = replace(ccfg, crypto_testnet=False)
    with pytest.raises(NotAllowed):
        assert_live_allowed(real)  # sem NEXUS_ALLOW_REAL_ACCOUNT
    with pytest.raises(NotAllowed):
        assert_live_allowed(replace(real, allow_real_account=True))  # sem backtest aprovado
    ok = replace(real, allow_real_account=True)
    ok.reports_dir.mkdir(parents=True)
    (ok.reports_dir / "latest-backtest.json").write_text(json.dumps(
        {"passed": True, "verdict": "ok", "created_at": datetime.now(timezone.utc).isoformat()}))
    assert assert_live_allowed(ok)["passed"] is True


def test_broker_refuses_without_keys_or_on_mainnet(ccfg):
    ex = FakeExchange()
    ex.apiKey = ""
    with pytest.raises(BrokerError, match="CRYPTO_API_KEY"):
        CryptoBroker(ccfg, CryptoSession(ccfg, exchange=ex))
    with pytest.raises(BrokerError, match="REAL"):
        CryptoBroker(replace(ccfg, crypto_testnet=False), CryptoSession(replace(ccfg, crypto_testnet=False),
                                                                      exchange=FakeExchange()))


def test_paper_feed_uses_mainnet_public_data(tmp_path):
    paper = EngineConfig(mode="paper", market="crypto", runtime_dir=tmp_path)
    assert CryptoSession(paper, exchange=FakeExchange()).testnet is False
    live = EngineConfig(mode="crypto", runtime_dir=tmp_path)
    assert CryptoSession(live, exchange=FakeExchange()).testnet is True


# ── feed ─────────────────────────────────────────────────────────────────────

def _rows(n, step_h, end):
    step = step_h * 3600_000
    start = int(end.timestamp() * 1000) - n * step
    return [[start + i * step, 100.0 + i, 101.0 + i, 99.0 + i, 100.5 + i, 10.0, step] for i in range(n)]


def test_feed_maps_symbols_and_specs(ccfg):
    ex = FakeExchange()
    feed = CryptoFeed(CryptoSession(ccfg, exchange=ex))
    assert feed.s.unified("BTCUSDT") == "BTC/USDT:USDT"
    with pytest.raises(BrokerError):
        feed.s.unified("BTCUSD")  # só o inverso existe: fora
    spec = feed.spec("BTCUSDT")
    assert (spec.tick_size, spec.volume_step, spec.volume_min, spec.asset_class) == (0.1, 0.001, 0.001, "crypto")
    assert spec.spread_points == 5.0  # 0,5 de spread / tick 0,1
    assert feed.quote("ETHUSDT") == (100_000.0, 100_000.5)
    assert feed.funding_rate("BTCUSDT") == 0.0001
    feed.funding_rate("BTCUSDT")
    assert sum(1 for c in ex.calls if c[0] == "funding") == 1  # cache


def test_feed_returns_only_closed_candles_and_refetches_once_per_bar(ccfg):
    ex = FakeExchange()
    clock = {"now": datetime(2026, 12, 20, 15, 30, tzinfo=timezone.utc)}
    ex.ohlcv = _rows(310, 1, datetime(2026, 12, 20, 16, tzinfo=timezone.utc))  # inclui o 15h em formação
    feed = CryptoFeed(CryptoSession(ccfg, exchange=ex), clock=lambda: clock["now"])
    h1 = feed.candles("BTCUSDT", "H1", 300)
    assert len(h1) == 300 and h1[-1].time == datetime(2026, 12, 20, 14, tzinfo=timezone.utc)
    feed.candles("BTCUSDT", "H1", 300)
    assert sum(1 for c in ex.calls if c == ("ohlcv", "1h")) == 1  # nada novo fechou: cache
    clock["now"] = datetime(2026, 12, 20, 16, 0, 5, tzinfo=timezone.utc)
    ex.ohlcv = _rows(310, 1, datetime(2026, 12, 20, 17, tzinfo=timezone.utc))
    assert feed.candles("BTCUSDT", "H1", 300)[-1].time == datetime(2026, 12, 20, 15, tzinfo=timezone.utc)
    assert sum(1 for c in ex.calls if c == ("ohlcv", "1h")) == 2


def test_feed_falls_back_to_websocket_when_rest_fails(ccfg):
    ex = FakeExchange()
    ex.fail.add("fetch_ohlcv")
    ex.fail.add("fetch_ticker")

    class S:
        def top(self, sym, max_age_s=10.0):
            return (99.0, 99.5)

        def candles(self, sym, tf, max_age_s=120.0):
            from nexus_engine.execution.crypto_stream import row_to_candle
            return [row_to_candle(r) for r in _rows(3, 1, datetime(2026, 12, 20, 16, tzinfo=timezone.utc))]

    feed = CryptoFeed(CryptoSession(ccfg, exchange=ex), stream=S(), clock=lambda: NOW)
    assert feed.quote("BTCUSDT") == (99.0, 99.5)  # websocket, sem REST
    got = feed.candles("BTCUSDT", "H1", 300)
    assert [c.time.hour for c in got] == [13, 14]  # o 15h ainda está em formação


def test_stream_keeps_top_and_reconnects():
    class FakePro:
        def __init__(self):
            self.book_calls = 0

        async def watch_order_book(self, symbol, limit=None):
            self.book_calls += 1
            if self.book_calls == 1:
                raise ConnectionError("caiu")
            await asyncio.sleep(0.01)
            return {"bids": [[10.0, 1]], "asks": [[10.5, 1]]}

        async def watch_ohlcv(self, symbol, tf):
            await asyncio.sleep(0.01)
            return [[int(NOW.timestamp() * 1000), 1, 2, 0.5, 1.5, 7]]

        async def close(self):
            pass

    import nexus_engine.execution.crypto_stream as cs
    old = cs.MAX_BACKOFF_S
    st = MarketStream("bybit", True, {"BTCUSDT": "BTC/USDT:USDT"}, timeframes=("H1",),
                      factory=lambda *_: FakePro())
    st.start()
    try:
        deadline = time.time() + 5
        while time.time() < deadline and not (st.top("BTCUSDT") and st.candles("BTCUSDT", "H1")):
            time.sleep(0.05)
        assert st.top("BTCUSDT") == (10.0, 10.5)  # reconectou depois da queda
        assert st.candles("BTCUSDT", "H1")[0].close == 1.5
    finally:
        st.stop()
        cs.MAX_BACKOFF_S = old
    assert not st.status()["running"]


# ── ordens ───────────────────────────────────────────────────────────────────

def test_submit_bybit_sets_risk_controls_and_attaches_stop(ccfg):
    broker, ex = _broker(ccfg)
    pos = broker.submit(_intent(limit=100_000.5))
    assert ("margin", "isolated", "BTC/USDT:USDT") in ex.calls
    assert ("leverage", 2.0, "BTC/USDT:USDT") in ex.calls
    entry = ex.created()[0]
    _, symbol, type_, side, amount, price, params = entry
    assert (symbol, type_, side, amount, price) == ("BTC/USDT:USDT", "limit", "buy", 0.05, 100_000.5)
    assert params["timeInForce"] == "IOC" and params["clientOrderId"].startswith("nexus-")
    assert params["stopLoss"] == {"triggerPrice": 99_000.0} and params["takeProfit"] == {"triggerPrice": 101_500.0}
    assert pos.volume == 0.05 and pos.sl == 99_000.0 and pos.notional == pytest.approx(5_000.03, rel=1e-4)
    # registro sobrevive a reinício e a posição volta com stop lido da corretora
    again, _ = _broker(ccfg, ex)
    [p] = again.positions()
    assert p.id == pos.id and p.sl == 99_000.0 and p.initial_sl == 99_000.0


def test_submit_refuses_worse_price_and_unfilled_ioc(ccfg):
    broker, ex = _broker(ccfg)
    with pytest.raises(BrokerError, match="piorou"):
        broker.submit(_intent(limit=100_000.0))  # ask 100_000.5 > limite aprovado
    assert not ex.created()
    ex.fill_ratio = 0.0
    with pytest.raises(BrokerError, match="IOC"):
        broker.submit(_intent(limit=100_000.5))
    assert broker.positions() == [] and not broker._open


def test_partial_fill_scales_risk(ccfg):
    broker, ex = _broker(ccfg)
    ex.fill_ratio = 0.4
    pos = broker.submit(_intent(volume=0.05, risk=50.0))
    assert pos.volume == pytest.approx(0.02) and pos.risk_amount == pytest.approx(20.0)


def test_leverage_refused_blocks_order(ccfg):
    broker, ex = _broker(ccfg)
    ex.fail.add("set_leverage")
    with pytest.raises(BrokerError, match="alavancagem"):
        broker.submit(_intent())
    assert not ex.created()


def test_missing_attached_stop_is_set_or_position_closed(ccfg):
    broker, ex = _broker(ccfg)
    ex.attach_stop = False
    broker.submit(_intent())
    assert any(c[0] == "trading_stop" for c in ex.calls)
    assert ex.positions["BTC/USDT:USDT"]["stopLossPrice"] == 99_000.0

    broker2, ex2 = _broker(replace(ccfg, runtime_dir=ccfg.runtime_dir / "b"))
    ex2.attach_stop = False
    ex2.fail.add("trading_stop")
    with pytest.raises(BrokerError, match="posição fechada"):
        broker2.submit(_intent())
    closes = [c for c in ex2.created() if c[6].get("reduceOnly")]
    assert closes and closes[0][3] == "sell" and "BTC/USDT:USDT" not in ex2.positions


def test_other_exchanges_get_separate_reduce_only_exits(ccfg):
    broker, ex = _broker(ccfg, FakeExchange("binance"))
    broker.submit(_intent(side="SELL", entry=100_000.0, sl=101_000.0, tp=98_500.0))
    entry, stop, take = ex.created()
    assert "stopLoss" not in entry[6]
    assert stop[3] == "buy" and stop[6] == {"stopLossPrice": 101_000.0, "reduceOnly": True}
    assert take[6] == {"takeProfitPrice": 98_500.0, "reduceOnly": True}
    # trailing: novo stop entra antes de cancelar o antigo
    [p] = broker.positions()
    broker.modify_sl(p.id, 100_400.0)
    tail = ex.calls[-2:]
    assert tail[0][0] == "create_order" and tail[0][6]["stopLossPrice"] == 100_400.0
    assert tail[1] == ("cancel", "O2", {})  # O2 = stop antigo
    assert broker.positions()[0].sl == 100_400.0


def test_stop_refused_closes_position(ccfg):
    broker, ex = _broker(ccfg, FakeExchange("binance"))
    ex.fail.add("create_stop")
    with pytest.raises(BrokerError, match="posição fechada"):
        broker.submit(_intent())
    assert "BTC/USDT:USDT" not in ex.positions


def test_closed_trade_from_fills(ccfg):
    broker, ex = _broker(ccfg)
    pos = broker.submit(_intent(volume=0.05, risk=50.0))
    assert broker.closed_trades() == []
    # posição sumiu mas a execução de saída ainda não apareceu: fica pendente
    ex.positions.pop("BTC/USDT:USDT")
    broker._invalidate()
    assert broker.closed_trades() == [] and pos.id in broker._open
    ex.my_trades.append({"order": "EXIT", "side": "sell", "amount": 0.05, "price": 101_500.0,
                         "timestamp": int(time.time() * 1000) + 5, "fee": {"cost": 0.5, "currency": "USDT"}})
    [t] = broker.closed_trades()
    assert t.position_id == pos.id and t.reason == "tp"
    assert t.pnl == pytest.approx((101_500.0 - 100_000.5) * 0.05 - 1.0, abs=0.01)
    assert t.r_multiple == pytest.approx(t.pnl / 50.0, abs=1e-3)
    assert not broker._open


def test_close_sends_reduce_only_market(ccfg):
    broker, ex = _broker(ccfg)
    pos = broker.submit(_intent())
    assert broker.close(pos.id, "stop_guard") is None
    last = ex.created()[-1]
    assert last[2:4] == ("market", "sell") and last[6] == {"reduceOnly": True}


def test_book_from_other_network_is_refused(ccfg):
    broker, _ = _broker(ccfg)
    broker.submit(_intent())
    real = replace(ccfg, crypto_testnet=False, allow_real_account=True)
    with pytest.raises(BrokerError, match="outra rede"):
        CryptoBroker(real, CryptoSession(real, exchange=FakeExchange()), book_path=broker.book_path)


# ── risco específico de cripto ──────────────────────────────────────────────

def test_sizer_caps_volume_by_leverage(ccfg):
    spec = crypto_spec("BTCUSDT", tick_size=0.1, volume_step=0.001)
    s = Signal("x", "BTCUSDT", "BUY", 100_000.0, 99_990.0, 100_012.0, NOW)  # stop de 10 USDT: lote enorme
    vol, risk, _ = SizerAgent(ccfg).size(s, spec, 10_000.0)
    assert vol == pytest.approx(0.2)  # 2x de 10k = 20k nocional = 0,2 BTC
    assert risk <= 100.0


def test_leverage_and_funding_limits(ccfg):
    spec = crypto_spec("ETHUSDT", tick_size=0.01, volume_step=0.01)
    lim = RiskLimits(replace(ccfg, max_currency_exposure=5))
    acc = Account(balance=10_000.0, equity=10_000.0)
    s = Signal("e", "ETHUSDT", "BUY", 4_000.0, 3_960.0, 4_060.0, NOW, context={"funding_rate": 0.0001})
    ok = OrderIntent(s, 2.0, 80.0)
    assert lim.check(ok, spec, acc, [], RiskState(), require_gate=False) == []
    btc = Position("P1", "BTCUSDT", "BUY", 0.15, 100_000.0, 99_000.0, 101_500.0, NOW, 99_000.0,
                   notional=15_000.0)
    codes = {v.code for v in lim.check(ok, spec, acc, [btc], RiskState(), require_gate=False)}
    assert "LEVERAGE_EXCEEDED" in codes  # 15k + 8k > 20k
    s.context["funding_rate"] = 0.002  # 0,2% por período contra o comprado
    codes = {v.code for v in lim.check(ok, spec, acc, [], RiskState(), require_gate=False)}
    assert codes == {"FUNDING_ADVERSE"}
    short = OrderIntent(replace(s, side="SELL", sl=4_040.0, tp=3_940.0), 2.0, 80.0)
    assert lim.check(short, spec, acc, [], RiskState(), require_gate=False) == []  # vendido recebe


def test_executor_sends_to_crypto_broker_only_with_gate(ccfg):
    broker, ex = _broker(ccfg)
    exe = Executor(broker, RiskLimits(ccfg), Journal(None))
    spec = broker.spec("BTCUSDT")
    st = RiskState(day=NOW.date(), day_start_balance=10_000.0)
    no_gate = _intent(volume=0.05, risk=50.0)
    no_gate.gate = None
    pos, v = exe.execute(no_gate, spec, st)
    assert pos is None and "GATE_NOT_APPROVED" in {x.code for x in v} and not ex.created()
    pos, v = exe.execute(_intent(volume=0.05, risk=50.0), spec, st)
    assert v == [] and pos is not None
    assert ex.created()[0][5] == 100_000.5  # limite = ask relido pelo executor


# ── engine de ponta a ponta ─────────────────────────────────────────────────

def _crypto_data(n=2500):
    return {
        "BTCUSDT": make_series(n, 60_000.0, drift=0.00006, vol=0.006, seed=21),
        "ETHUSDT": make_series(n, 3_000.0, drift=-0.00005, vol=0.008, seed=22),
        "SOLUSDT": make_series(n, 150.0, drift=0.00004, vol=0.010, seed=23),
    }


def test_crypto_backtest_runs_24_7_within_leverage(tmp_path):
    cfg = EngineConfig(mode="paper", market="crypto", gate="off", symbols=list(_crypto_data()),
                       runtime_dir=tmp_path / "rt")
    specs = {"BTCUSDT": crypto_spec("BTCUSDT", 0.1, 0.001), "ETHUSDT": crypto_spec("ETHUSDT", 0.01, 0.01),
             "SOLUSDT": crypto_spec("SOLUSDT", 0.001, 0.1)}
    report = run_backtest(cfg, _crypto_data(), journal_path=tmp_path / "j.jsonl", specs=specs)
    rows = [json.loads(line) for line in (tmp_path / "j.jsonl").read_text().splitlines()]
    fills = [r for r in rows if r["kind"] == "filled"]
    assert report["results"]["trades"] > 10 and fills
    weekend = [r for r in fills if datetime.fromisoformat(r["t"]).weekday() >= 5]
    assert weekend, "cripto deve operar no fim de semana"
    assert not any(r["kind"] == "idle" for r in rows)
    losses = [r for r in rows if r["agent"] == "logger" and r["kind"] == "loss"]
    assert all(r["r"] >= -1.6 for r in losses)


def test_engine_puts_funding_in_signal_context(tmp_path):
    cfg = EngineConfig(mode="paper", market="crypto", gate="claude", symbols=["BTCUSDT"],
                       runtime_dir=tmp_path / "rt", max_currency_exposure=5)
    seen = []

    class Gate:
        def review(self, signal, headlines, extra=None):
            seen.append(signal)
            return GateDecision(False, "teste", "claude")

    class News:
        def headlines_for(self, symbol):
            return []

    h1 = make_series(400, 60_000.0, drift=0.002, vol=0.002, seed=3, t0=NOW - timedelta(hours=400))
    from nexus_engine.data import resample
    h4 = resample(h1, 4)
    spec = crypto_spec("BTCUSDT", 0.1, 0.001)
    broker = PaperBroker(10_000.0)
    broker.set_spec(spec)
    broker.set_price("BTCUSDT", h1[-1].close, NOW)
    eng = Engine(cfg, broker, Journal(None), gate=Gate(), news=News())
    view = MarketView(h4=h4, h1=h1, spec=spec, bid=h1[-1].close, ask=h1[-1].close + 0.1, funding_rate=0.0001)
    eng.cycle(NOW, {"BTCUSDT": view})
    assert seen and seen[0].context["funding_rate"] == 0.0001


def test_live_paper_cycle_with_crypto_feed(tmp_path, monkeypatch):
    """`run --once` em paper com o feed de cripto: candles, cotação e funding da corretora,
    ordens na conta simulada. Sem rede: a corretora é a falsa."""
    import nexus_engine.execution.crypto as crypto
    from nexus_engine import live

    ex = FakeExchange()
    end = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    ex.ohlcv = _rows(320, 1, end) + _rows(130, 4, end.replace(hour=(end.hour // 4) * 4) + timedelta(hours=4))
    monkeypatch.setattr(crypto.CryptoSession, "_make", lambda self, creds: ex)
    cfg = EngineConfig(mode="paper", market="crypto", gate="off", crypto_stream=False,
                       symbols=["BTCUSDT", "ETHUSDT"], runtime_dir=tmp_path / "rt")
    live.run(cfg, once=True)
    snap = json.loads(cfg.state_path.read_text(encoding="utf-8"))
    assert snap["broker"] == "paper" and snap["counters"]["cycles"] == 1
    assert ("funding", "BTC/USDT:USDT") in ex.calls
    assert not ex.created()  # paper: nada vai para a corretora
