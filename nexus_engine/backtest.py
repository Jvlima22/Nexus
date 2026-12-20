"""
Backtest — roda o MESMO Engine (mesmos agentes, mesmo risco, mesmo executor)
sobre candles H1 históricos, com o PaperBroker. O H4 é montado a partir do H1.

O Claude Gate fica desligado no backtest: não há manchetes históricas, e chamar
o modelo com o contexto de hoje para um sinal de meses atrás não mede nada.
O resultado mede só a vantagem das regras determinísticas — que é exatamente o
que precisa ser positivo antes de automatizar.

Critério de aprovação (validation.py usa este relatório para liberar o modo mt5):
  ≥ MIN_TRADES operações, expectativa > MIN_EXPECTANCY_R e profit factor > MIN_PF.
"""
from __future__ import annotations

import bisect
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import EngineConfig
from .data import load_csv, load_spec_file, resample, spec_for
from .engine import Engine, MarketView
from .execution.broker import PaperBroker
from .journal import Journal
from .models import Candle, SymbolSpec

MIN_TRADES = 100
MIN_EXPECTANCY_R = 0.05
MIN_PF = 1.10
H1_WINDOW = 300
H4_WINDOW = 120


def load_folder(folder: Path, symbols: list[str]) -> dict[str, list[Candle]]:
    """Procura um CSV por símbolo (nome do arquivo começando pelo símbolo)."""
    out = {}
    files = sorted(Path(folder).glob("*.csv"))
    for sym in symbols:
        match = next((f for f in files if f.name.upper().startswith(sym.upper())), None)
        if match:
            out[sym] = load_csv(match)
    return out


def load_specs(folder: Path, symbols: list[str]) -> dict[str, SymbolSpec]:
    """Specs reais salvas pelo `export-crypto` (<SIMBOLO>_spec.json), quando existirem."""
    out = {}
    for sym in symbols:
        path = Path(folder) / f"{sym.upper()}_spec.json"
        if path.is_file():
            out[sym] = load_spec_file(path)
    return out


def run_backtest(cfg: EngineConfig, data: dict[str, list[Candle]],
                 start: datetime | None = None, end: datetime | None = None,
                 journal_path: Path | None = None, specs: dict[str, SymbolSpec] | None = None) -> dict:
    cfg = replace(cfg, mode="backtest", gate="off")
    broker = PaperBroker(cfg.paper_initial_balance, cfg.commission_per_lot)
    journal = Journal(journal_path)
    engine = Engine(cfg, broker, journal)

    h1 = {s: c for s, c in data.items() if c}
    h4 = {s: resample(c, 4) for s, c in h1.items()}
    h1_times = {s: [c.time for c in cs] for s, cs in h1.items()}
    h4_ends = {s: [c.time + timedelta(hours=4) for c in cs] for s, cs in h4.items()}
    idx = {s: {c.time: i for i, c in enumerate(cs)} for s, cs in h1.items()}
    for s in h1:
        broker.set_spec((specs or {}).get(s) or spec_for(s))

    timeline = sorted({t for ts in h1_times.values() for t in ts})
    if start:
        timeline = [t for t in timeline if t >= start]
    if end:
        timeline = [t for t in timeline if t < end]
    if not timeline:
        raise ValueError("sem candles no período pedido")

    for t in timeline:
        now = t + timedelta(hours=1)  # o candle aberto em t fechou em t+1h
        journal.clock = now
        market: dict[str, MarketView] = {}
        for s, candles in h1.items():
            i = idx[s].get(t)
            if i is None:
                continue
            bar = candles[i]
            broker.on_bar(s, bar)
            j = bisect.bisect_right(h4_ends[s], now)
            if i < 50 or j < 55:
                continue
            spec = broker.spec(s)
            market[s] = MarketView(
                h4=h4[s][max(0, j - H4_WINDOW):j], h1=candles[max(0, i - H1_WINDOW + 1): i + 1],
                spec=spec, bid=bar.close, ask=round(bar.close + spec.spread_points * spec.point, spec.digits),
            )
        broker.now = t
        if market:
            engine.cycle(now, market)

    # fecha o que sobrou no último preço, para o relatório refletir tudo
    for p in broker.positions():
        broker.close(p.id, "end_of_test")
    engine._sync_closed()

    report = build_report(cfg, broker, engine, timeline[0], timeline[-1] + timedelta(hours=1), list(h1))
    return report


def build_report(cfg: EngineConfig, broker: PaperBroker, engine: Engine,
                 start: datetime, end: datetime, symbols: list[str]) -> dict:
    trades = broker.closed_trades()
    n = len(trades)
    wins = [t for t in trades if t.pnl > 0]
    losses = [t for t in trades if t.pnl < 0]
    gross_win = sum(t.pnl for t in wins)
    gross_loss = -sum(t.pnl for t in losses)
    rs = [t.r_multiple for t in trades]
    expectancy_r = sum(rs) / n if n else 0.0
    pf = gross_win / gross_loss if gross_loss > 0 else (float("inf") if gross_win > 0 else 0.0)

    # drawdown máximo pela curva de capital (fechamentos em ordem)
    equity, peak, max_dd = cfg.paper_initial_balance, cfg.paper_initial_balance, 0.0
    for t in sorted(trades, key=lambda x: x.closed_at):
        equity += t.pnl
        peak = max(peak, equity)
        max_dd = max(max_dd, (peak - equity) / peak if peak else 0.0)

    by_symbol: dict[str, dict] = {}
    for t in trades:
        b = by_symbol.setdefault(t.symbol, {"trades": 0, "pnl": 0.0, "r_sum": 0.0, "wins": 0})
        b["trades"] += 1
        b["pnl"] = round(b["pnl"] + t.pnl, 2)
        b["r_sum"] = round(b["r_sum"] + t.r_multiple, 3)
        b["wins"] += int(t.pnl > 0)
    for b in by_symbol.values():
        b["expectancy_r"] = round(b["r_sum"] / b["trades"], 3) if b["trades"] else 0.0

    reasons: dict[str, int] = {}
    for t in trades:
        reasons[t.reason] = reasons.get(t.reason, 0) + 1

    passed = n >= MIN_TRADES and expectancy_r > MIN_EXPECTANCY_R and pf > MIN_PF
    if n < MIN_TRADES:
        verdict = f"Amostra pequena: {n} operações (mínimo {MIN_TRADES}). Não dá para afirmar vantagem."
    elif passed:
        verdict = (f"Vantagem medida: expectativa {expectancy_r:+.3f}R por operação e profit factor {pf:.2f}. "
                   "Próximo passo: semanas em paper trading antes de qualquer conta.")
    else:
        verdict = (f"Sem vantagem: expectativa {expectancy_r:+.3f}R e profit factor {pf:.2f}. "
                   "Automatizar esta regra só perde mais rápido.")

    final = broker.account().balance
    return {
        "kind": "backtest",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "period": {"start": start.isoformat(), "end": end.isoformat()},
        "symbols": symbols,
        "config": {
            "risk_per_trade_pct": cfg.risk_per_trade_pct, "max_positions": cfg.max_positions,
            "tp_rr": cfg.tp_rr, "min_rr": cfg.min_rr, "daily_loss_cap_pct": cfg.daily_loss_cap_pct,
            "trail_start_r": cfg.trail_start_r, "trail_atr_mult": cfg.trail_atr_mult,
            "breakeven_at_tp_fraction": cfg.breakeven_at_tp_fraction, "gate": "off",
        },
        "results": {
            "trades": n, "wins": len(wins), "losses": len(losses),
            "win_rate": round(len(wins) / n, 4) if n else 0.0,
            "expectancy_r": round(expectancy_r, 4),
            "profit_factor": round(pf, 3) if pf != float("inf") else None,
            "net_pnl": round(final - cfg.paper_initial_balance, 2),
            "return_pct": round((final / cfg.paper_initial_balance - 1) * 100, 2),
            "max_drawdown_pct": round(max_dd * 100, 2),
            "initial_balance": cfg.paper_initial_balance, "final_balance": final,
            "exit_reasons": reasons, "by_symbol": by_symbol,
            "pipeline": engine.counters,
        },
        "criteria": {"min_trades": MIN_TRADES, "min_expectancy_r": MIN_EXPECTANCY_R, "min_profit_factor": MIN_PF},
        "passed": passed,
        "verdict": verdict,
    }


def save_report(report: dict, reports_dir: Path) -> Path:
    reports_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    path = reports_dir / f"backtest-{stamp}.json"
    text = json.dumps(report, ensure_ascii=False, indent=1)
    path.write_text(text, encoding="utf-8")
    tmp = reports_dir / "latest-backtest.json.tmp"
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(reports_dir / "latest-backtest.json")  # leitores nunca veem JSON pela metade
    return path
