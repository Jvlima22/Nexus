"""
CLI do NEXUS Engine.

    python -m nexus_engine backtest --data dados/ [--from 2025-01-01] [--to 2026-01-01]
    python -m nexus_engine run [--once]          # paper (padrão) ou mt5, conforme NEXUS_MODE
    python -m nexus_engine dashboard [--port 8765]
    python -m nexus_engine export-mt5 --out dados/ [--bars 8000]   # só leitura do terminal
    python -m nexus_engine gate-test             # 1 chamada ao Claude com um sinal de exemplo
    python -m nexus_engine reset-risk            # zera a sequência de perdas (engine parado)
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

from .config import EngineConfig


def _date(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)


def cmd_backtest(args, cfg: EngineConfig) -> int:
    from .backtest import load_folder, run_backtest, save_report

    logging.getLogger("nexus.journal").setLevel(logging.ERROR)  # milhares de eventos: vão para o journal
    symbols = args.symbols.split(",") if args.symbols else cfg.symbols
    data = load_folder(Path(args.data), symbols)
    if not data:
        print(f"Nenhum CSV encontrado em {args.data} para {', '.join(symbols)}.", file=sys.stderr)
        return 2
    print(f"Backtest em {', '.join(data)} ...")
    report = run_backtest(cfg, data, _date(args.from_) if args.from_ else None, _date(args.to) if args.to else None,
                          journal_path=cfg.runtime_dir / "journal-backtest.jsonl" if args.journal else None)
    path = save_report(report, cfg.reports_dir)
    r = report["results"]
    print(json.dumps({k: r[k] for k in ("trades", "win_rate", "expectancy_r", "profit_factor",
                                         "net_pnl", "return_pct", "max_drawdown_pct")}, indent=1))
    print(("APROVADO: " if report["passed"] else "REPROVADO: ") + report["verdict"])
    print(f"Relatório: {path}")
    return 0


def cmd_run(args, cfg: EngineConfig) -> int:
    from .live import run
    from .validation import NotAllowed
    from .execution.broker import BrokerError

    try:
        run(cfg, once=args.once)
    except (NotAllowed, BrokerError) as exc:
        logging.getLogger("nexus").error("Engine não iniciou: %s", exc)
        print(f"Engine não iniciou: {exc}", file=sys.stderr)
        return 3
    except Exception as exc:  # noqa: BLE001 — só chega aqui no --once
        logging.getLogger("nexus").error("Ciclo único falhou: %s", exc)
        return 1
    return 0


def cmd_dashboard(args, cfg: EngineConfig) -> int:
    from .dashboard.server import serve

    serve(cfg, args.port)
    return 0


def cmd_export(args, cfg: EngineConfig) -> int:
    from .execution.mt5 import Mt5Feed, Mt5Session

    feed = Mt5Feed(Mt5Session(cfg))
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for sym in (args.symbols.split(",") if args.symbols else cfg.symbols):
        candles = feed.candles(sym, "H1", args.bars)
        path = out / f"{sym}_H1.csv"
        with path.open("w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["time", "open", "high", "low", "close", "tick_volume"])
            for c in candles:
                w.writerow([c.time.strftime("%Y-%m-%d %H:%M"), c.open, c.high, c.low, c.close, c.volume])
        print(f"{sym}: {len(candles)} candles → {path}")
    return 0


def cmd_reset_risk(args, cfg: EngineConfig) -> int:
    """Zera a sequência de perdas (modo NEXUS_STREAK_RESET=manual). Rode com o engine parado."""
    path = cfg.state_path
    if not path.is_file():
        print(f"Sem estado salvo em {path}.")
        return 0
    data = json.loads(path.read_text(encoding="utf-8"))
    data.setdefault("risk_state", {})["consecutive_losses"] = 0
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print("Sequência de perdas zerada. A trava diária de perda continua valendo até o fim do dia.")
    return 0


def cmd_gate_test(args, cfg: EngineConfig) -> int:
    from .agents.claude_gate import ClaudeGate
    from .models import Signal

    signal = Signal(id="TESTE-EURUSD", symbol="EURUSD", side="BUY", entry=1.08500, sl=1.08300, tp=1.08740,
                    time=datetime.now(timezone.utc), reasons=["exemplo do gate-test"])
    decision = ClaudeGate(cfg).review(signal, [])
    print(json.dumps(decision.__dict__, ensure_ascii=False, indent=1))
    return 0 if decision.source == "claude" else 4


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nexus_engine", description="NEXUS Engine")
    sub = parser.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("backtest", help="roda o engine sobre CSVs H1")
    b.add_argument("--data", required=True, help="pasta com um CSV H1 por símbolo")
    b.add_argument("--symbols", help="lista separada por vírgula (padrão: NEXUS_SYMBOLS)")
    b.add_argument("--from", dest="from_", help="data inicial AAAA-MM-DD")
    b.add_argument("--to", help="data final AAAA-MM-DD")
    b.add_argument("--journal", action="store_true", help="grava o journal de cada decisão")

    r = sub.add_parser("run", help="laço ao vivo (paper por padrão)")
    r.add_argument("--once", action="store_true", help="roda um único ciclo e sai")

    d = sub.add_parser("dashboard", help="painel local somente leitura")
    d.add_argument("--port", type=int, default=8765)

    e = sub.add_parser("export-mt5", help="exporta candles H1 do terminal MT5 para CSV")
    e.add_argument("--out", required=True)
    e.add_argument("--bars", type=int, default=8000)
    e.add_argument("--symbols")

    sub.add_parser("gate-test", help="testa a chamada ao Claude com um sinal de exemplo")
    sub.add_parser("reset-risk", help="zera a sequência de perdas (com o engine parado)")

    args = parser.parse_args(argv)
    fmt = "%(asctime)s | %(levelname)s | %(name)s | %(message)s"
    logging.basicConfig(level=logging.INFO, format=fmt)
    cfg = EngineConfig.from_env()
    if args.cmd == "run":
        # O iniciar_bot.vbs roda via pythonw (sem console): tudo também vai para arquivo.
        log_dir = cfg.runtime_dir / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(log_dir / f"engine-{datetime.now(timezone.utc):%Y%m%d}.log", encoding="utf-8")
        fh.setFormatter(logging.Formatter(fmt))
        logging.getLogger().addHandler(fh)
    handlers = {"backtest": cmd_backtest, "run": cmd_run, "dashboard": cmd_dashboard,
                "export-mt5": cmd_export, "gate-test": cmd_gate_test, "reset-risk": cmd_reset_risk}
    return handlers[args.cmd](args, cfg)


if __name__ == "__main__":
    sys.exit(main())
