import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from conftest import make_series

from nexus_engine.backtest import run_backtest, save_report
from nexus_engine.config import EngineConfig
from nexus_engine.data import load_csv, resample
from nexus_engine.execution.broker import BrokerError, PaperBroker
from nexus_engine.execution.executor import Executor
from nexus_engine.execution.mt5 import Mt5Broker, Mt5Session
from nexus_engine.journal import Journal
from nexus_engine.models import Account, GateDecision, OrderIntent, Signal
from nexus_engine.risk import RiskLimits, RiskState
from nexus_engine.data import spec_for
from nexus_engine.validation import NotAllowed, assert_mt5_allowed


def test_csv_formats(tmp_path):
    mt5 = tmp_path / "EURUSD_H1.csv"
    mt5.write_text("<DATE>\t<TIME>\t<OPEN>\t<HIGH>\t<LOW>\t<CLOSE>\t<TICKVOL>\n"
                   "2026.01.05\t01:00:00\t1.1\t1.2\t1.0\t1.15\t10\n"
                   "2026.01.05\t00:00:00\t1.0\t1.1\t0.9\t1.1\t5\n")
    c = load_csv(mt5)
    assert [x.time.hour for x in c] == [0, 1] and c[1].volume == 10
    gen = tmp_path / "x.csv"
    gen.write_text("time,open,high,low,close,volume\n2026-01-05 00:00,1,2,0.5,1.5,3\n")
    assert load_csv(gen)[0].close == 1.5


def test_resample_h4():
    h1 = make_series(8)
    h4 = resample(h1, 4)
    assert len(h4) == 2 and h4[0].open == h1[0].open and h4[0].close == h1[3].close
    assert h4[0].high == max(c.high for c in h1[:4])


def test_executor_refuses_without_gate_and_fills_with_it(cfg):
    broker = PaperBroker(10_000)
    broker.set_price("EURUSD", 1.1)
    ex = Executor(broker, RiskLimits(cfg), Journal(None))
    s = Signal(id="s", symbol="EURUSD", side="BUY", entry=1.10012, sl=1.098, tp=1.10267,
               time=datetime.now(timezone.utc))
    intent = OrderIntent(s, 0.4, 88.0)
    pos, v = ex.execute(intent, spec_for("EURUSD"), Account(10_000, 10_000), [], RiskState())
    assert pos is None and v[0].code == "GATE_NOT_APPROVED" and broker.positions() == []
    intent.gate = GateDecision(True, "ok", "claude")
    pos, v = ex.execute(intent, spec_for("EURUSD"), Account(10_000, 10_000), [], RiskState())
    assert pos is not None and v == []


def _data(n=2500):
    return {
        "EURUSD": make_series(n, 1.10, drift=0.00005, vol=0.0012, seed=11),
        "GBPUSD": make_series(n, 1.27, drift=-0.00004, vol=0.0013, seed=12),
        "USDJPY": make_series(n, 150.0, drift=0.00003, vol=0.0011, seed=13),
        "AUDNZD": make_series(n, 1.09, drift=0.0, vol=0.0009, seed=14),
    }


def test_backtest_respects_limits(cfg, tmp_path):
    c = replace(cfg, symbols=list(_data()), max_positions=2)
    report = run_backtest(c, _data(), journal_path=tmp_path / "j.jsonl")
    res = report["results"]
    assert res["trades"] > 10
    assert set(report) >= {"passed", "verdict", "results", "criteria"}
    # nenhuma operação perdeu muito mais que 1R (stop sempre presente; folga para gap)
    rows = [json.loads(line) for line in (tmp_path / "j.jsonl").read_text().splitlines()]
    losses = [r for r in rows if r["agent"] == "logger" and r["kind"] == "loss"]
    assert losses and all(r["r"] >= -1.6 for r in losses)
    # nunca mais posições abertas que o limite
    fills = [r for r in rows if r["kind"] == "filled"]
    assert fills
    opened, worst = set(), 0
    for r in rows:
        if r["kind"] == "filled":
            opened.add(r["position_id"])
        elif r["agent"] == "logger" and r["kind"] in ("win", "loss", "flat"):
            opened.discard(r["position_id"])
        worst = max(worst, len(opened))
    assert worst <= 2
    # cada ordem passou por sinal → sizer → gate antes do executor
    assert all(r.get("signal_id") for r in fills)
    path = save_report(report, tmp_path / "reports")
    assert path.is_file() and (tmp_path / "reports" / "latest-backtest.json").is_file()


def test_validation_gates_mt5_mode(tmp_path):
    base = EngineConfig(mode="mt5", gate="off", runtime_dir=tmp_path)
    with pytest.raises(NotAllowed, match="NEXUS_MT5_ENABLED"):
        assert_mt5_allowed(base)
    on = replace(base, mt5_enabled=True)
    with pytest.raises(NotAllowed, match="Nenhum backtest"):
        assert_mt5_allowed(on)
    reports = tmp_path / "reports"
    reports.mkdir()
    rep = {"passed": False, "verdict": "Sem vantagem", "created_at": datetime.now(timezone.utc).isoformat()}
    (reports / "latest-backtest.json").write_text(json.dumps(rep))
    with pytest.raises(NotAllowed, match="reprovado"):
        assert_mt5_allowed(on)
    rep.update(passed=True, created_at=(datetime.now(timezone.utc) - timedelta(days=40)).isoformat())
    (reports / "latest-backtest.json").write_text(json.dumps(rep))
    with pytest.raises(NotAllowed, match="30 dias"):
        assert_mt5_allowed(on)
    rep.update(created_at=datetime.now(timezone.utc).isoformat())
    (reports / "latest-backtest.json").write_text(json.dumps(rep))
    assert assert_mt5_allowed(on)["passed"] is True
    assert assert_mt5_allowed(replace(base, mode="paper")) is None


class FakeMt5:
    ACCOUNT_TRADE_MODE_DEMO = 0
    ORDER_TYPE_BUY, ORDER_TYPE_SELL = 0, 1
    ORDER_FILLING_IOC, ORDER_FILLING_FOK = 1, 0
    TRADE_ACTION_DEAL, TRADE_ACTION_SLTP = 1, 6
    ORDER_TIME_GTC = 0
    TRADE_RETCODE_DONE = 10009

    def __init__(self, trade_mode=0):
        self.trade_mode, self.sent = trade_mode, []

    def initialize(self, **kw):
        return True

    def terminal_info(self):
        return object()

    def account_info(self):
        return SimpleNamespace(trade_mode=self.trade_mode, balance=1000, equity=1000, currency="USD",
                               margin_level=0.0)

    def symbol_info_tick(self, s):
        return SimpleNamespace(bid=1.1, ask=1.1001)

    def order_send(self, req):
        self.sent.append(req)
        return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=42, price=req["price"], comment="")

    def last_error(self):
        return (0, "")


def test_mt5_refuses_real_account(tmp_path):
    cfg = EngineConfig(mode="mt5", gate="off", runtime_dir=tmp_path)
    with pytest.raises(BrokerError, match="REAL"):
        Mt5Broker(cfg, Mt5Session(cfg, mt5=FakeMt5(trade_mode=2)))
    Mt5Broker(replace(cfg, allow_real_account=True), Mt5Session(cfg, mt5=FakeMt5(trade_mode=2)))


def test_mt5_order_always_carries_stop_target_and_magic(tmp_path):
    cfg = EngineConfig(mode="mt5", gate="off", runtime_dir=tmp_path)
    fake = FakeMt5()
    broker = Mt5Broker(cfg, Mt5Session(cfg, mt5=fake))
    s = Signal(id="EURUSD-BUY-2026010501", symbol="EURUSD", side="BUY", entry=1.1001, sl=1.098, tp=1.103,
               time=datetime.now(timezone.utc))
    pos = broker.submit(OrderIntent(s, 0.1, 20.0))
    req = fake.sent[0]
    assert req["sl"] == 1.098 and req["tp"] == 1.103 and req["magic"] == cfg.magic and pos.id == "42"
    with pytest.raises(BrokerError):
        broker.submit(OrderIntent(replace(s, sl=0.0), 0.1, 20.0))


def test_engine_calls_claude_only_after_precheck(cfg):
    from test_agents import FakeClient
    from nexus_engine.agents.claude_gate import ClaudeGate
    from nexus_engine.engine import Engine, MarketView

    c = replace(cfg, gate="claude", symbols=["EURUSD"])
    client = FakeClient(json.dumps({"decision": "veto", "reason": "payroll em 30 min"}))
    broker = PaperBroker(10_000)
    journal = Journal(None)
    engine = Engine(c, broker, journal, gate=ClaudeGate(c, client))
    h1 = make_series(400, drift=0.0004, vol=0.0008, seed=3)
    h1 = h1[:-1] + [replace(h1[-1], volume=5000)]
    last = h1[-1].close
    broker.set_price("EURUSD", last, h1[-1].time)
    view = MarketView(h4=resample(h1, 4), h1=h1, spec=spec_for("EURUSD"), bid=last, ask=last + 0.00012)
    now = h1[-1].time + timedelta(hours=1)
    engine.cycle(now, {"EURUSD": view})
    assert len(client.calls) == 1 and broker.positions() == []
    assert engine.counters["vetoed"] == 1

    # com perda diária estourada, o Claude nem é chamado
    engine2 = Engine(c, PaperBroker(10_000), Journal(None), gate=ClaudeGate(c, client),
                     state=RiskState(day=now.date(), day_start_balance=10_000, realized_today=-500))
    engine2.broker.set_price("EURUSD", last, h1[-1].time)
    engine2.cycle(now, {"EURUSD": view})
    assert len(client.calls) == 1

    client.text = json.dumps({"decision": "approve", "reason": "sem evento"})
    engine3 = Engine(c, PaperBroker(10_000), Journal(None), gate=ClaudeGate(c, client))
    engine3.broker.set_price("EURUSD", last, h1[-1].time)
    engine3.cycle(now, {"EURUSD": view})
    assert len(engine3.broker.positions()) == 1
