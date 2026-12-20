"""
"Validação antes de automação": travas que o modo `mt5` precisa passar antes
de enviar qualquer ordem para a conta.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from .config import EngineConfig

MAX_REPORT_AGE_DAYS = 30


class NotAllowed(RuntimeError):
    pass


def assert_mt5_allowed(cfg: EngineConfig) -> dict | None:
    """Levanta NotAllowed com o motivo; devolve o relatório usado quando passa."""
    if cfg.mode != "mt5":
        return None
    if not cfg.mt5_enabled:
        raise NotAllowed("NEXUS_MODE=mt5 exige também NEXUS_MT5_ENABLED=true.")
    if cfg.skip_validation:
        return None
    path = cfg.reports_dir / "latest-backtest.json"
    if not path.is_file():
        raise NotAllowed(
            "Nenhum backtest encontrado. Rode `python -m nexus_engine backtest --data <pasta>` "
            "e só ligue o mt5 com um relatório aprovado (ou NEXUS_SKIP_VALIDATION=true, por sua conta)."
        )
    report = json.loads(path.read_text(encoding="utf-8"))
    if not report.get("passed"):
        raise NotAllowed(f"Último backtest reprovado: {report.get('verdict')}")
    created = datetime.fromisoformat(report["created_at"])
    if datetime.now(timezone.utc) - created > timedelta(days=MAX_REPORT_AGE_DAYS):
        raise NotAllowed(f"Último backtest tem mais de {MAX_REPORT_AGE_DAYS} dias. Rode de novo.")
    return report
