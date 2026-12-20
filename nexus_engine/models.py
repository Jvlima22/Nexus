"""Tipos de dados compartilhados entre os agentes. Sem dependências externas."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

Side = Literal["BUY", "SELL"]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# Moedas de liquidação dos perpétuos de cripto (contratos lineares em stablecoin).
CRYPTO_QUOTES = ("USDT", "USDC")


def is_crypto_symbol(symbol: str) -> bool:
    """BTCUSDT, ETHUSDC, 1000PEPEUSDT... Pares de forex/ouro (EURUSD, XAUUSD) ficam de fora."""
    s = symbol.upper()
    return any(s.endswith(q) and len(s) > len(q) for q in CRYPTO_QUOTES)


def split_symbol(symbol: str) -> tuple[str, str]:
    """EURUSD → (EUR, USD); BTCUSDT → (BTC, USDT); DOGEUSDT → (DOGE, USDT)."""
    s = symbol.upper()
    for q in CRYPTO_QUOTES:
        if s.endswith(q) and len(s) > len(q):
            return s[: -len(q)], q
    return s[:3], s[3:6]


@dataclass(frozen=True)
class Candle:
    time: datetime  # abertura do candle, UTC
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


@dataclass(frozen=True)
class SymbolSpec:
    """Especificação do contrato, no formato do MT5 (symbol_info)."""

    symbol: str
    digits: int
    point: float
    tick_size: float
    contract_size: float
    volume_min: float = 0.01
    volume_max: float = 100.0
    volume_step: float = 0.01
    spread_points: float = 10.0  # usado só no paper/backtest
    # Valor de 1 tick para 1 lote NA MOEDA DA CONTA (symbol_info.trade_tick_value
    # do MT5). Quando presente, o lote e o P&L usam este valor e não a tabela
    # aproximada de câmbio — conta em BRL/EUR e pares cruzados ficam corretos.
    tick_value: float | None = None
    # "fx" (forex/ouro no MT5) ou "crypto" (perpétuo linear em USDT/USDC)
    asset_class: str = "fx"

    @property
    def pip(self) -> float:
        if self.asset_class == "crypto":
            return self.tick_size or self.point  # cripto não tem pip: o buffer do stop é em ticks
        # 5/3 dígitos → pip = 10 points (mesma convenção do bot antigo)
        return self.point * 10 if self.digits in (3, 5) else self.point

    @property
    def base(self) -> str:
        return split_symbol(self.symbol)[0]

    @property
    def quote(self) -> str:
        return split_symbol(self.symbol)[1]

    def notional(self, volume: float, price: float) -> float:
        """Valor nocional da posição na moeda de cotação (perpétuo linear: USDT)."""
        return volume * self.contract_size * price


@dataclass
class Signal:
    """Sinal gerado pelo código determinístico. O Claude não altera nenhum campo."""

    id: str
    symbol: str
    side: Side
    entry: float
    sl: float
    tp: float
    time: datetime
    timeframe: str = "H1"
    reasons: list[str] = field(default_factory=list)
    context: dict[str, Any] = field(default_factory=dict)

    @property
    def risk_distance(self) -> float:
        return abs(self.entry - self.sl)

    @property
    def rr(self) -> float:
        d = self.risk_distance
        return abs(self.tp - self.entry) / d if d > 0 else 0.0


@dataclass
class GateDecision:
    approved: bool
    reason: str
    source: str  # "claude" | "gate_off" | "fail_closed" | "budget"
    latency_ms: int = 0


@dataclass
class OrderIntent:
    signal: Signal
    volume: float
    risk_amount: float  # perda em moeda da conta se o SL for atingido
    gate: GateDecision | None = None
    # pior preço aceito no envio (fixado pelo executor ao recalcular o risco)
    limit_price: float | None = None


@dataclass
class Position:
    id: str
    symbol: str
    side: Side
    volume: float
    entry: float
    sl: float
    tp: float
    opened_at: datetime
    initial_sl: float
    signal_id: str = ""
    risk_amount: float = 0.0
    commission: float = 0.0  # comissão debitada na abertura (paper)
    notional: float = 0.0    # valor nocional na abertura (usado na trava de alavancagem da cripto)

    @property
    def direction(self) -> int:
        return 1 if self.side == "BUY" else -1


@dataclass
class ClosedTrade:
    position_id: str
    symbol: str
    side: Side
    volume: float
    entry: float
    exit: float
    opened_at: datetime
    closed_at: datetime
    pnl: float
    reason: str  # sl | tp | trailing | breakeven | manual | stop_guard
    r_multiple: float = 0.0
    signal_id: str = ""


@dataclass
class Account:
    balance: float
    equity: float
    currency: str = "USD"
    margin_level: float | None = None
    is_demo: bool = True


def to_jsonable(obj: Any) -> Any:
    """Converte dataclasses/datetimes para algo que json.dumps aceita."""
    if hasattr(obj, "__dataclass_fields__"):
        obj = asdict(obj)
    if isinstance(obj, dict):
        return {k: to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_jsonable(v) for v in obj]
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, float):
        return round(obj, 8)
    return obj
