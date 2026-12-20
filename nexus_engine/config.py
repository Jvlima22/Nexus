"""
Configuração do NEXUS Engine — tudo por variável de ambiente (prefixo NEXUS_),
lidas também de um `.env` na raiz do repositório. Nenhuma credencial tem valor
padrão no código.

Segurança por padrão:
  * NEXUS_MODE=paper é o padrão. O modo `mt5` (ordens na conta MT5) só liga com
    NEXUS_MODE=mt5 **e** NEXUS_MT5_ENABLED=true.
  * Mesmo em `mt5`, conta real é recusada a menos que NEXUS_ALLOW_REAL_ACCOUNT=true.
  * O modo `mt5` exige um relatório de validação aprovado (backtest com expectativa
    positiva) — ver validation.py. NEXUS_SKIP_VALIDATION=true pula essa trava.
  * Risco por operação tem teto rígido de 2% (HARD_MAX_RISK_PCT): um valor maior
    no .env é rebaixado para 2%.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

HARD_MAX_RISK_PCT = 0.02          # teto inegociável por operação (CLAUDE.md)
HARD_MAX_POSITIONS = 5            # teto inegociável de posições simultâneas
HARD_MAX_DAILY_LOSS_PCT = 0.06    # teto inegociável da trava diária

DEFAULT_SYMBOLS = (
    "EURUSD,GBPUSD,USDJPY,USDCHF,AUDUSD,NZDUSD,USDCAD,EURJPY,GBPJPY,XAUUSD"
)
VALID_MODES = ("backtest", "paper", "mt5")


def load_dotenv(path: Path) -> None:
    """Leitor mínimo de .env (KEY=VALUE). Não sobrescreve variáveis já definidas."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if value[:1] in ('"', "'"):
            q = value[0]
            end = value.find(q, 1)
            value = value[1:end] if end > 0 else value[1:]
        else:
            # comentário inline: " # ..." fora de aspas (um # colado ao valor é mantido)
            for marker in (" #", "\t#"):
                if marker in value:
                    value = value.split(marker, 1)[0]
            value = value.strip()
        if key and key not in os.environ:
            os.environ[key] = value


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default).strip()


def _bool(name: str, default: bool) -> bool:
    return _env(name, "true" if default else "false").lower() in ("1", "true", "yes", "sim", "on")


def _float(name: str, default: float) -> float:
    return float(_env(name, str(default)))


def _int(name: str, default: int) -> int:
    return int(_env(name, str(default)))


@dataclass
class EngineConfig:
    mode: str = "paper"
    symbols: list[str] = field(default_factory=lambda: DEFAULT_SYMBOLS.split(","))

    # ── Risco (regras do ordem_segura: SL obrigatório, lote por risco, 2 posições,
    #    correlação e trava diária) ──
    risk_per_trade_pct: float = 0.01
    max_positions: int = 2
    max_currency_exposure: int = 1      # bloqueio por correlação (ver risk.py)
    daily_loss_cap_pct: float = 0.04
    max_consecutive_losses: int = 3
    streak_reset: str = "daily"         # daily: trava até o dia seguinte | manual: até `reset-risk`
    min_rr: float = 1.2
    min_margin_level_pct: float = 150.0

    # ── Estratégia (mesma lógica do nexus_bot_24h: EMA20/50 H4 + EMA20 H1 + volume) ──
    tp_rr: float = 1.2
    volume_min_ratio: float = 0.85
    swing_lookback: int = 5
    sl_buffer_pips: float = 2.0
    scan_top: int = 5

    # ── Gestão da posição ──
    breakeven_at_tp_fraction: float = 0.5   # move SL para a entrada a 50% do alvo
    trail_start_r: float = 0.6              # trailing liga a partir de +0.6R
    trail_atr_mult: float = 1.5             # distância do trailing em ATR(14) H1

    # ── Claude Gate ──
    gate: str = "claude"                    # claude | off
    claude_model: str = "claude-opus-5-5"
    claude_effort: str = "low"
    claude_timeout_s: float = 30.0
    claude_max_calls_per_hour: int = 20
    news_rss: list[str] = field(default_factory=list)
    news_max_age_h: float = 12.0

    # ── Execução ──
    mt5_enabled: bool = False
    allow_real_account: bool = False
    skip_validation: bool = False
    magic: int = 20261220
    poll_interval_s: int = 300

    # ── Paper / backtest ──
    paper_initial_balance: float = 10_000.0
    commission_per_lot: float = 0.0

    runtime_dir: Path = REPO_ROOT / "runtime"

    def __post_init__(self) -> None:
        if self.mode not in VALID_MODES:
            raise ValueError(f"NEXUS_MODE inválido: {self.mode!r} (use {', '.join(VALID_MODES)})")
        # Tetos rígidos: o .env não consegue afrouxar.
        self.risk_per_trade_pct = max(0.0, min(self.risk_per_trade_pct, HARD_MAX_RISK_PCT))
        self.max_positions = max(1, min(self.max_positions, HARD_MAX_POSITIONS))
        self.daily_loss_cap_pct = max(0.0, min(self.daily_loss_cap_pct, HARD_MAX_DAILY_LOSS_PCT))
        self.min_rr = max(self.min_rr, 1.0)
        if self.streak_reset not in ("daily", "manual"):
            raise ValueError("NEXUS_STREAK_RESET deve ser 'daily' ou 'manual'")
        if self.gate not in ("claude", "off"):
            raise ValueError("NEXUS_GATE deve ser 'claude' ou 'off'")
        self.symbols = [s.strip().upper() for s in self.symbols if s.strip()]
        self.runtime_dir = Path(self.runtime_dir)

    @property
    def journal_path(self) -> Path:
        return self.runtime_dir / f"journal-{self.mode}.jsonl"

    @property
    def state_path(self) -> Path:
        return self.runtime_dir / f"state-{self.mode}.json"

    @property
    def paper_book_path(self) -> Path:
        return self.runtime_dir / "paper-book.json"

    @property
    def reports_dir(self) -> Path:
        return self.runtime_dir / "reports"

    @classmethod
    def from_env(cls, **overrides) -> "EngineConfig":
        load_dotenv(REPO_ROOT / ".env")
        values = dict(
            mode=_env("NEXUS_MODE", "paper").lower(),
            symbols=_env("NEXUS_SYMBOLS", DEFAULT_SYMBOLS).split(","),
            risk_per_trade_pct=_float("NEXUS_RISK_PER_TRADE_PCT", 0.01),
            max_positions=_int("NEXUS_MAX_POSITIONS", 2),
            max_currency_exposure=_int("NEXUS_MAX_CURRENCY_EXPOSURE", 1),
            daily_loss_cap_pct=_float("NEXUS_DAILY_LOSS_CAP_PCT", 0.04),
            max_consecutive_losses=_int("NEXUS_MAX_CONSECUTIVE_LOSSES", 3),
            streak_reset=_env("NEXUS_STREAK_RESET", "daily").lower(),
            min_rr=_float("NEXUS_MIN_RR", 1.2),
            min_margin_level_pct=_float("NEXUS_MIN_MARGIN_LEVEL_PCT", 150.0),
            tp_rr=_float("NEXUS_TP_RR", 1.2),
            volume_min_ratio=_float("NEXUS_VOLUME_MIN_RATIO", 0.85),
            scan_top=_int("NEXUS_SCAN_TOP", 5),
            breakeven_at_tp_fraction=_float("NEXUS_BREAKEVEN_AT_TP_FRACTION", 0.5),
            trail_start_r=_float("NEXUS_TRAIL_START_R", 0.6),
            trail_atr_mult=_float("NEXUS_TRAIL_ATR_MULT", 1.5),
            gate=_env("NEXUS_GATE", "claude").lower(),
            claude_model=_env("NEXUS_CLAUDE_MODEL", "claude-opus-5-5"),
            claude_effort=_env("NEXUS_CLAUDE_EFFORT", "low"),
            claude_timeout_s=_float("NEXUS_CLAUDE_TIMEOUT_S", 30.0),
            claude_max_calls_per_hour=_int("NEXUS_CLAUDE_MAX_CALLS_PER_HOUR", 20),
            news_rss=[u.strip() for u in _env("NEXUS_NEWS_RSS", "").split(",") if u.strip()],
            mt5_enabled=_bool("NEXUS_MT5_ENABLED", False),
            allow_real_account=_bool("NEXUS_ALLOW_REAL_ACCOUNT", False),
            skip_validation=_bool("NEXUS_SKIP_VALIDATION", False),
            magic=_int("NEXUS_MAGIC", 20261220),
            poll_interval_s=_int("NEXUS_POLL_INTERVAL_S", 300),
            paper_initial_balance=_float("NEXUS_PAPER_BALANCE", 10_000.0),
            commission_per_lot=_float("NEXUS_COMMISSION_PER_LOT", 0.0),
            runtime_dir=Path(_env("NEXUS_RUNTIME_DIR", str(REPO_ROOT / "runtime"))),
        )
        values.update(overrides)
        return cls(**values)


@dataclass(frozen=True)
class Mt5Credentials:
    """Credenciais do terminal MT5 — só do ambiente, nunca do código."""

    login: int
    password: str
    server: str

    @classmethod
    def from_env(cls) -> "Mt5Credentials | None":
        login = _env("MT5_LOGIN", "")
        password = os.environ.get("MT5_PASSWORD", "")
        server = _env("MT5_SERVER", "")
        if not (login and password and server):
            return None
        return cls(int(login), password, server)
