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
    pos, v = ex.execute(intent, spec_for("EURUSD"), RiskState())
    assert pos is None and v[0].code == "GATE_NOT_APPROVED" and broker.positions() == []
    intent.gate = GateDecision(True, "ok", "claude")
    pos, v = ex.execute(intent, spec_for("EURUSD"), RiskState())
    assert pos is not None and v == []


def test_executor_rechecks_risk_at_execution_price(cfg):
    broker = PaperBroker(10_000)
    broker.set_price("EURUSD", 1.1010)  # preço andou enquanto o Claude respondia
    ex = Executor(broker, RiskLimits(cfg), Journal(None))
    s = Signal(id="s", symbol="EURUSD", side="BUY", entry=1.10000, sl=1.09800, tp=1.10240,
               time=datetime.now(timezone.utc))
    intent = OrderIntent(s, 0.5, 100.0, gate=GateDecision(True, "ok", "claude"))
    pos, v = ex.execute(intent, spec_for("EURUSD"), RiskState())
    assert pos is None and "RISK_EXCEEDED" in {x.code for x in v}
    broker.set_price("EURUSD", 1.0977)  # ask 1.09782: execução já abaixo do stop
    pos, v = ex.execute(OrderIntent(s, 0.1, 20.0, gate=GateDecision(True, "ok", "claude")),
                        spec_for("EURUSD"), RiskState())
    assert pos is None and "SL_INVALID" in {x.code for x in v}


def _data(n=2500):
    return {
        "EURUSD": make_series(n, 1.10, drift=0.00005, vol=0.0012, seed=11),
        "GBPUSD": make_series(n, 1.27, drift=-0.00004, vol=0.0013, seed=12),
        "USDJPY": make_series(n, 150.0, drift=0.00003, vol=0.0011, seed=13),
        "AUDNZD": make_series(n, 1.09, drift=0.0, vol=0.0009, seed=14),
    }


def test_env_inline_comments(tmp_path, monkeypatch):
    from nexus_engine.config import load_dotenv
    env = tmp_path / ".env"
    env.write_text('NEXUS_T1=0.01      # teto\nNEXUS_T2="a # b"\nNEXUS_T3=abc#def\nNEXUS_T4=daily\t# x\n')
    for k in ("NEXUS_T1", "NEXUS_T2", "NEXUS_T3", "NEXUS_T4"):
        monkeypatch.delenv(k, raising=False)
    load_dotenv(env)
    import os
    assert os.environ["NEXUS_T1"] == "0.01" and os.environ["NEXUS_T2"] == "a # b"
    assert os.environ["NEXUS_T3"] == "abc#def" and os.environ["NEXUS_T4"] == "daily"


def test_shipped_env_example_parses(tmp_path, monkeypatch):
    from pathlib import Path
    import nexus_engine.config as config
    example = Path(config.REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    for line in example.splitlines():
        if line.startswith("NEXUS_"):
            monkeypatch.delenv(line.split("=", 1)[0], raising=False)
    (tmp_path / ".env").write_text(example, encoding="utf-8")
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    cfg = config.EngineConfig.from_env(runtime_dir=tmp_path / "rt")
    assert cfg.risk_per_trade_pct == 0.01 and cfg.streak_reset == "daily" and cfg.mode == "paper"


def test_day_start_balance_excludes_todays_closures(cfg):
    from nexus_engine.engine import Engine
    from nexus_engine.models import ClosedTrade
    now = datetime(2026, 1, 6, 10, tzinfo=timezone.utc)

    class B(PaperBroker):
        def closed_trades(self):
            return [ClosedTrade("y1", "EURUSD", "BUY", 1, 1, 1, now, now - timedelta(days=1, hours=2), -50, "sl"),
                    ClosedTrade("t1", "EURUSD", "BUY", 1, 1, 1, now, now - timedelta(hours=1), -390, "sl")]

    b = B(9_560)  # saldo já com as duas perdas
    st = RiskState(day=(now - timedelta(days=1)).date(), day_start_balance=10_000, consecutive_losses=2)
    e = Engine(replace(cfg, streak_reset="daily"), b, Journal(None), state=st)
    e._sync_closed(now=now, account=b.account())
    assert st.day == now.date()
    assert st.day_start_balance == 9_950        # abertura de hoje, antes da perda de 390
    assert st.realized_today == -390
    assert st.consecutive_losses == 1           # a perda de ontem não conta na sequência de hoje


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


def test_mt5_positions_failure_is_not_flat(tmp_path):
    cfg = EngineConfig(mode="mt5", gate="off", runtime_dir=tmp_path)
    fake = FakeMt5()
    fake.positions_get = lambda **kw: None
    broker = Mt5Broker(cfg, Mt5Session(cfg, mt5=fake))
    with pytest.raises(BrokerError):
        broker.positions()


def test_mt5_partial_fill_is_not_resent(tmp_path):
    cfg = EngineConfig(mode="mt5", gate="off", runtime_dir=tmp_path)
    fake = FakeMt5()
    fake.order_send = lambda req: (fake.sent.append(req), SimpleNamespace(
        retcode=10010, order=7, price=req["price"], volume=0.04, comment="partial"))[1]
    broker = Mt5Broker(cfg, Mt5Session(cfg, mt5=fake))
    s = Signal(id="x", symbol="EURUSD", side="BUY", entry=1.1001, sl=1.098, tp=1.103, time=datetime.now(timezone.utc))
    pos = broker.submit(OrderIntent(s, 0.1, 20.0))
    assert len(fake.sent) == 1 and pos.volume == 0.04


def test_mt5_closed_trades_aggregates_and_finds_old_entry(tmp_path):
    cfg = EngineConfig(mode="mt5", gate="off", runtime_dir=tmp_path)
    fake = FakeMt5()
    fake.DEAL_ENTRY_IN, fake.DEAL_ENTRY_OUT, fake.DEAL_TYPE_BUY = 0, 1, 0
    now = datetime.now(timezone.utc).timestamp()
    entry = SimpleNamespace(entry=0, magic=cfg.magic, symbol="EURUSD", type=0, price=1.1, time=now - 20 * 86400,
                            comment="EURUSD-BUY", position_id=9, volume=0.2, profit=0, commission=-1.4, swap=0)
    out1 = SimpleNamespace(entry=1, magic=cfg.magic, symbol="EURUSD", type=1, price=1.102, time=now - 3600,
                           comment="", position_id=9, volume=0.1, profit=20.0, commission=-0.7, swap=0)
    out2 = SimpleNamespace(entry=1, magic=cfg.magic, symbol="EURUSD", type=1, price=1.098, time=now - 60,
                           comment="[sl 1.098]", position_id=9, volume=0.1, profit=-20.0, commission=-0.7, swap=-0.2)

    def deals(*a, position=None):
        return [entry, out1, out2] if position == 9 else [out1, out2]  # a janela não tem a entrada
    fake.history_deals_get = deals
    fake.positions_get = lambda **kw: []
    broker = Mt5Broker(cfg, Mt5Session(cfg, mt5=fake))
    trades = broker.closed_trades()
    assert len(trades) == 1
    t = trades[0]
    assert t.volume == 0.2 and t.reason == "sl" and abs(t.exit - 1.1) < 1e-9
    assert t.pnl == round(20 - 20 - 0.7 - 0.7 - 0.2 - 1.4, 2)


def test_supabase_sink_uses_practice_for_demo():
    from nexus_engine.sinks import SupabaseSink
    rows = []

    class T:
        def insert(self, row):
            rows.append(row)
            return SimpleNamespace(execute=lambda: None)

    sink = SupabaseSink(SimpleNamespace(table=lambda name: T()), "user", 1)
    sink.on_account(Account(1000, 1000, is_demo=True))
    sink.on_account(Account(1000, 1000, is_demo=False))
    assert [r["account_type"] for r in rows] == ["practice", "real"]


def test_journal_survives_unwritable_file(tmp_path):
    target = tmp_path / "dir_not_file"
    target.mkdir()
    j = Journal(target)  # abrir um diretório como arquivo falha com OSError
    j.event("logger", "error", "não pode derrubar o laço")
    assert j.recent[-1]["msg"] == "não pode derrubar o laço"


def test_paper_replays_missed_bars_for_restored_positions(tmp_path):
    from nexus_engine.engine import MarketView
    from nexus_engine.live import _update_paper
    book = tmp_path / "book.json"
    b = PaperBroker(10_000, book_path=book)
    h1 = make_series(80, 1.10, vol=0.0005, seed=2)
    b.set_price("EURUSD", h1[40].close, h1[40].time)
    s = Signal(id="s", symbol="EURUSD", side="BUY", entry=h1[40].close, sl=h1[40].close - 0.0004,
               tp=h1[40].close + 0.05, time=h1[40].time)
    b.submit(OrderIntent(s, 0.1, 4.0))
    restored = PaperBroker(10_000, book_path=book)        # reinício: posição volta do disco
    dip = replace(h1[45], low=s.sl - 0.001)               # stop tocado com o engine parado
    bars = h1[:45] + [dip] + h1[46:]
    view = MarketView(h4=[], h1=bars, spec=spec_for("EURUSD"), bid=bars[-1].close + 0.01, ask=bars[-1].close + 0.0101)
    _update_paper(restored, {"EURUSD": view}, {}, bars[-1].time + timedelta(hours=1))
    assert restored.positions() == [] and restored.closed_trades()[0].reason == "sl"


def test_run_once_failure_returns_nonzero(tmp_path, monkeypatch):
    import nexus_engine.live as live
    from nexus_engine.__main__ import cmd_run

    class Boom:
        journal = Journal(None)

    monkeypatch.setattr(live, "build", lambda cfg: (Boom(), None))
    monkeypatch.setattr(live, "fetch_market", lambda *a: (_ for _ in ()).throw(RuntimeError("x")))
    rc = cmd_run(SimpleNamespace(once=True), EngineConfig(mode="paper", gate="off", runtime_dir=tmp_path))
    assert rc == 1


def test_entries_wait_until_stop_guard_close_is_in_history(cfg):
    from nexus_engine.engine import Engine, MarketView

    class Delayed(PaperBroker):
        hide = True

        def closed_trades(self):
            return [] if self.hide else super().closed_trades()

    c = replace(cfg, symbols=["EURUSD"])
    b = Delayed(10_000)
    h1 = make_series(400, drift=0.0004, vol=0.0008, seed=3)
    h1 = h1[:-1] + [replace(h1[-1], volume=5000)]
    last = h1[-1].close
    b.set_price("EURUSD", last, h1[-1].time)
    b.set_price("GBPUSD", 1.27, h1[-1].time)
    g = Signal(id="g", symbol="GBPUSD", side="BUY", entry=1.27, sl=1.268, tp=1.2724, time=h1[-1].time)
    b.submit(OrderIntent(g, 0.1, 20.0, gate=GateDecision(True, "ok", "off")))
    e = Engine(c, b, Journal(None))
    e.positions_mgr.manage = lambda positions, *a: [b.close(p.id, "stop_guard") for p in positions]
    view = MarketView(h4=resample(h1, 4), h1=h1, spec=spec_for("EURUSD"), bid=last, ask=last + 0.00012)
    now = h1[-1].time + timedelta(hours=1)

    e.cycle(now, {"EURUSD": view})  # fechou, mas o histórico ainda não mostra
    assert b.positions() == []
    assert len(e.pending_closes) == 1

    b.hide = False
    e.positions_mgr.manage = lambda *a: None
    e.cycle(now + timedelta(minutes=1), {"EURUSD": view})
    assert e.pending_closes == {} and e.state.realized_today != 0
    assert [p.symbol for p in b.positions()] == ["EURUSD"]


def test_mt5_refuses_when_price_worsens_after_risk_check(tmp_path):
    cfg = EngineConfig(mode="mt5", gate="off", runtime_dir=tmp_path)
    fake = FakeMt5()
    fake.symbol_info = lambda s: SimpleNamespace(point=0.00001)
    broker = Mt5Broker(cfg, Mt5Session(cfg, mt5=fake))
    s = Signal(id="s", symbol="EURUSD", side="BUY", entry=1.1, sl=1.098, tp=1.103, time=datetime.now(timezone.utc))
    with pytest.raises(BrokerError, match="piorou"):
        broker.submit(OrderIntent(s, 0.1, 20.0, limit_price=1.1000))  # ask agora 1.1001
    assert fake.sent == []
    broker.submit(OrderIntent(s, 0.1, 20.0, limit_price=1.10015))
    assert fake.sent[-1]["deviation"] == 5  # nunca executa acima de 1.10015


def test_paper_keeps_commission_charged_at_open(tmp_path):
    book = tmp_path / "book.json"
    b = PaperBroker(10_000, commission_per_lot=7.0, book_path=book)
    b.set_price("EURUSD", 1.1)
    s = Signal(id="s", symbol="EURUSD", side="BUY", entry=1.1, sl=1.098, tp=1.103, time=datetime.now(timezone.utc))
    p = b.submit(OrderIntent(s, 1.0, 200.0, gate=GateDecision(True, "ok", "off")))
    b2 = PaperBroker(10_000, commission_per_lot=0.0, book_path=book)  # configuração mudou
    b2.set_price("EURUSD", 1.1)
    t = b2.close(p.id)
    gross = b2._pnl(p, t.exit)
    assert t.pnl == round(gross - 7.0, 2)
    assert b2.balance == pytest.approx(10_000 - 7.0 + gross)


def test_paper_ignores_tick_value_from_non_usd_terminal(tmp_path):
    from nexus_engine.execution.mt5 import Mt5Feed
    from nexus_engine.live import fetch_market

    class Feed(Mt5Feed):
        def __init__(self, ccy):
            self.ccy = ccy
        def account_currency(self):
            return self.ccy
        def candles(self, sym, tf, n):
            return make_series(n)
        def spec(self, sym):
            return replace(spec_for(sym), tick_value=5.4)
        def quote(self, sym):
            return 1.1, 1.1001

    cfg = EngineConfig(mode="paper", gate="off", runtime_dir=tmp_path, symbols=["EURUSD"])
    assert fetch_market(cfg, Feed("BRL"))["EURUSD"].spec.tick_value is None
    assert fetch_market(cfg, Feed("USD"))["EURUSD"].spec.tick_value == 5.4
