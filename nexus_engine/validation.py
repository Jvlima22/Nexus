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


def assert_live_allowed(cfg: EngineConfig) -> dict | None:
    """Travas dos modos que mandam ordem de verdade (mt5 e crypto)."""
    if cfg.mode == "crypto":
        return assert_crypto_allowed(cfg)
    return assert_mt5_allowed(cfg)


def assert_crypto_allowed(cfg: EngineConfig) -> dict | None:
    """Testnet: basta NEXUS_CRYPTO_ENABLED=true (dinheiro de teste, serve para validar o conector).
    Rede principal: também NEXUS_ALLOW_REAL_ACCOUNT=true e o mesmo backtest aprovado do mt5."""
    if cfg.mode != "crypto":
        return None
    if not cfg.crypto_enabled:
        raise NotAllowed("NEXUS_MODE=crypto exige também NEXUS_CRYPTO_ENABLED=true.")
    if cfg.crypto_testnet:
        return None
    if not cfg.allow_real_account:
        raise NotAllowed("NEXUS_CRYPTO_TESTNET=false é conta real: exige NEXUS_ALLOW_REAL_ACCOUNT=true.")
    return _require_backtest(cfg)


def assert_mt5_allowed(cfg: EngineConfig) -> dict | None:
    """Levanta NotAllowed com o motivo; devolve o relatório usado quando passa."""
    if cfg.mode != "mt5":
        return None
    if not cfg.mt5_enabled:
        raise NotAllowed("NEXUS_MODE=mt5 exige também NEXUS_MT5_ENABLED=true.")
    return _require_backtest(cfg)


def _require_backtest(cfg: EngineConfig) -> dict | None:
    if cfg.skip_validation:
        return None
    path = cfg.reports_dir / "latest-backtest.json"
    if not path.is_file():
        raise NotAllowed(
            "Nenhum backtest encontrado. Rode `python -m nexus_engine backtest --data <pasta>` "
            "e só ligue a conta com um relatório aprovado (ou NEXUS_SKIP_VALIDATION=true, por sua conta)."
        )
    report = json.loads(path.read_text(encoding="utf-8"))
    if not report.get("passed"):
        raise NotAllowed(f"Último backtest reprovado: {report.get('verdict')}")
    created = datetime.fromisoformat(report["created_at"])
    if datetime.now(timezone.utc) - created > timedelta(days=MAX_REPORT_AGE_DAYS):
        raise NotAllowed(f"Último backtest tem mais de {MAX_REPORT_AGE_DAYS} dias. Rode de novo.")
    return report
