from dataclasses import replace
from datetime import date

from conftest import T0

from nexus_engine.config import EngineConfig
from nexus_engine.data import spec_for
from nexus_engine.models import Account, GateDecision, OrderIntent, Position, Signal
from nexus_engine.risk import RiskLimits, RiskState, SizerAgent, currency_exposure


def sig(symbol="EURUSD", side="BUY", entry=1.10000, sl=1.09800, tp=1.10240):
    return Signal(id=f"{symbol}-x", symbol=symbol, side=side, entry=entry, sl=sl, tp=tp, time=T0)


def pos(symbol, side):
    return Position(id=symbol, symbol=symbol, side=side, volume=0.1, entry=1.0, sl=0.9, tp=1.2,
                    opened_at=T0, initial_sl=0.9)


def codes(v):
    return {x.code for x in v}


def test_hard_caps_cannot_be_loosened(tmp_path):
    c = EngineConfig(risk_per_trade_pct=0.6, max_positions=40, daily_loss_cap_pct=0.5, runtime_dir=tmp_path)
    assert c.risk_per_trade_pct == 0.02
    assert c.max_positions == 5
    assert c.daily_loss_cap_pct == 0.06


def test_sizer_floors_and_never_exceeds_budget(cfg):
    spec = spec_for("EURUSD")
    vol, risk, _ = SizerAgent(cfg).size(sig(), spec, 10_000)
    # 1% de 10k = 100; 20 pips em 1 lote = 200 USD → 0.5 lote
    assert vol == 0.5 and risk == 100.0
    vol, risk, _ = SizerAgent(cfg).size(sig(sl=1.09777), spec, 10_000)
    assert risk <= 100.0


def test_sizer_refuses_when_min_lot_is_too_risky(cfg):
    vol, risk, why = SizerAgent(cfg).size(sig(sl=1.05000), spec_for("EURUSD"), 500)
    assert vol == 0 and "lote mínimo" in why


def test_jpy_quote_conversion(cfg):
    s = sig("USDJPY", "BUY", 150.000, 149.500, 150.600)
    vol, risk, _ = SizerAgent(cfg).size(s, spec_for("USDJPY"), 10_000, {"USDJPY": 150.0})
    # 0.5 JPY * 100k = 50k JPY = 333 USD por lote → 0.3 lote
    assert vol == 0.3 and risk <= 100


def _check(cfg, intent, positions=(), state=None, account=None, require_gate=False, floating=0.0):
    return RiskLimits(cfg).check(intent, spec_for(intent.signal.symbol), account or Account(10_000, 10_000),
                                 list(positions), state or RiskState(), floating_pnl=floating,
                                 require_gate=require_gate)


def test_valid_intent_passes(cfg):
    assert _check(cfg, OrderIntent(sig(), 0.5, 100.0)) == []


def test_stop_mandatory_and_on_right_side(cfg):
    assert "SL_INVALID" in codes(_check(cfg, OrderIntent(sig(sl=0), 0.5, 100.0)))
    assert "SL_INVALID" in codes(_check(cfg, OrderIntent(sig(sl=1.1010), 0.5, 100.0)))


def test_risk_cap_rechecked(cfg):
    assert "RISK_EXCEEDED" in codes(_check(cfg, OrderIntent(sig(), 0.6, 120.0)))


def test_rr_minimum(cfg):
    assert "RR_TOO_LOW" in codes(_check(cfg, OrderIntent(sig(tp=1.1010), 0.5, 100.0)))


def test_max_positions_and_duplicate(cfg):
    v = _check(cfg, OrderIntent(sig(), 0.5, 100.0), positions=[pos("AUDNZD", "BUY"), pos("CHFJPY", "SELL")])
    assert "MAX_POSITIONS" in codes(v)
    v = _check(cfg, OrderIntent(sig(), 0.5, 100.0), positions=[pos("EURUSD", "SELL")])
    assert "DUPLICATE_SYMBOL" in codes(v)


def test_correlation_blocks_same_currency_direction(cfg):
    assert currency_exposure("EURUSD", "BUY") == {"EUR": 1, "USD": -1}
    # comprado em GBPUSD já é vendido em USD; comprar EURUSD dobra a aposta contra o USD
    v = _check(cfg, OrderIntent(sig(), 0.5, 100.0), positions=[pos("GBPUSD", "BUY")])
    assert "CORRELATION" in codes(v)
    # vender USDJPY também é vendido em USD
    v = _check(cfg, OrderIntent(sig("USDJPY", "SELL", 150, 150.5, 149.3), 0.1, 30.0),
               positions=[pos("GBPUSD", "BUY")])
    assert "CORRELATION" in codes(v)
    # posição sem moeda em comum passa
    assert "CORRELATION" not in codes(_check(cfg, OrderIntent(sig(), 0.5, 100.0), positions=[pos("AUDNZD", "BUY")]))


def test_daily_loss_halt_counts_floating(cfg):
    st = RiskState(day=date(2026, 1, 5), day_start_balance=10_000, realized_today=-300)
    assert "DAILY_LOSS_HALT" not in codes(_check(cfg, OrderIntent(sig(), 0.5, 100.0), state=st))
    assert "DAILY_LOSS_HALT" in codes(_check(cfg, OrderIntent(sig(), 0.5, 100.0), state=st, floating=-120))


def test_loss_streak(cfg):
    st = RiskState(consecutive_losses=3)
    assert "LOSS_STREAK" in codes(_check(cfg, OrderIntent(sig(), 0.5, 100.0), state=st))


def test_gate_required_at_executor(cfg):
    intent = OrderIntent(sig(), 0.5, 100.0)
    assert "GATE_NOT_APPROVED" in codes(_check(cfg, intent, require_gate=True))
    intent.gate = GateDecision(False, "notícia contra", "claude")
    assert "GATE_NOT_APPROVED" in codes(_check(cfg, intent, require_gate=True))
    intent.gate = GateDecision(True, "ok", "claude")
    assert _check(cfg, intent, require_gate=True) == []


def test_margin_level(cfg):
    acc = Account(10_000, 10_000, margin_level=103.0)
    assert "MARGIN_LOW" in codes(_check(cfg, OrderIntent(sig(), 0.5, 100.0), account=acc))
    acc = replace(acc, margin_level=0.0)  # MT5 sem posição reporta 0
    assert "MARGIN_LOW" not in codes(_check(cfg, OrderIntent(sig(), 0.5, 100.0), account=acc))


def test_daily_halt_counts_balance_drop_before_position_closes(cfg):
    # saída parcial feita no terminal: o saldo caiu, mas a posição segue aberta
    st = RiskState(day=T0.date(), day_start_balance=10_000, realized_today=0.0)
    acc = Account(balance=9_590, equity=9_590, currency="USD")
    intent = OrderIntent(sig(), 0.1, 20.0, gate=GateDecision(True, "ok", "off"))
    v = RiskLimits(cfg).check(intent, spec_for("EURUSD"), acc, [], st, require_gate=False)
    assert "DAILY_LOSS_HALT" in codes(v)


def test_late_loss_from_yesterday_respects_streak_policy():
    from datetime import timedelta
    from nexus_engine.models import ClosedTrade
    today = (T0 + timedelta(days=1)).date()
    late = ClosedTrade("old", "EURUSD", "BUY", 0.1, 1.1, 1.09, T0, T0 + timedelta(hours=20), -50.0, "sl")
    daily = RiskState(day=today, day_start_balance=10_000)
    assert daily.record(late, daily_streak=True)
    assert daily.consecutive_losses == 0 and daily.realized_today == 0  # descoberta depois da virada
    manual = RiskState(day=today, day_start_balance=10_000)
    manual.record(late, daily_streak=False)
    assert manual.consecutive_losses == 1 and manual.realized_today == 0
