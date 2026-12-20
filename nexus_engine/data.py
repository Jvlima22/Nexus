"""
Dados de mercado: leitura de CSV (export do MT5 ou genérico), reamostragem
H1→H4, especificações de símbolos e conversão de valor do tick para a moeda da
conta. Usado por backtest e paper; o modo MT5 lê specs e candles do terminal.
"""
from __future__ import annotations

import csv
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from .models import Candle, SymbolSpec, is_crypto_symbol

# Specs aproximadas para paper/backtest (contrato padrão de FX e ouro). No modo
# MT5 o engine usa symbol_info() do terminal, não esta tabela.
_FX = dict(digits=5, point=0.00001, tick_size=0.00001, contract_size=100_000, spread_points=12)
_JPY = dict(digits=3, point=0.001, tick_size=0.001, contract_size=100_000, spread_points=15)
DEFAULT_SPECS: dict[str, dict] = {
    "XAUUSD": dict(digits=2, point=0.01, tick_size=0.01, contract_size=100, spread_points=30),
}

# Fallback de câmbio (moeda → USD por 1 unidade) quando o feed não tem o par.
# Só serve para dimensionar lote em paper/backtest; ordens reais usam o MT5.
FALLBACK_USD_PER_UNIT = {
    "USD": 1.0, "EUR": 1.08, "GBP": 1.27, "JPY": 1 / 150, "CHF": 1 / 0.88,
    "AUD": 0.66, "NZD": 0.60, "CAD": 1 / 1.37, "XAU": 2400.0,
    # stablecoins de liquidação dos perpétuos: tratadas como 1 USD
    "USDT": 1.0, "USDC": 1.0,
}


def crypto_spec(symbol: str, tick_size: float = 0.01, volume_step: float = 0.001,
                volume_min: float | None = None, volume_max: float = 1_000_000.0,
                contract_size: float = 1.0, spread_ticks: float = 1.0) -> SymbolSpec:
    """Spec de perpétuo linear (USDT/USDC). tick_value = tick × contrato, em USD."""
    digits = max(0, -int(math.floor(math.log10(tick_size) + 1e-9))) if tick_size < 1 else 0
    return SymbolSpec(
        symbol=symbol.upper(), digits=digits, point=tick_size, tick_size=tick_size,
        contract_size=contract_size, volume_min=volume_min or volume_step, volume_max=volume_max,
        volume_step=volume_step, spread_points=spread_ticks, tick_value=tick_size * contract_size,
        asset_class="crypto",
    )


def load_spec_file(path: str | Path) -> SymbolSpec:
    """Spec salva pelo `export-crypto` (<SIMBOLO>_spec.json) para o backtest usar a regra real do contrato."""
    import json

    d = json.loads(Path(path).read_text(encoding="utf-8"))
    return SymbolSpec(**d)


def spec_for(symbol: str) -> SymbolSpec:
    symbol = symbol.upper()
    if is_crypto_symbol(symbol):
        return crypto_spec(symbol)  # genérica: o backtest prefere o <SIMBOLO>_spec.json do export
    base = DEFAULT_SPECS.get(symbol) or (_JPY if symbol.endswith("JPY") else _FX)
    return SymbolSpec(symbol=symbol, **base)


def usd_per_unit(ccy: str, prices: dict[str, float] | None = None) -> float:
    """Quantos USD vale 1 unidade de `ccy`, usando preços do feed quando houver."""
    ccy = ccy.upper()
    if ccy == "USD":
        return 1.0
    prices = prices or {}
    if f"{ccy}USD" in prices and prices[f"{ccy}USD"] > 0:
        return prices[f"{ccy}USD"]
    if f"USD{ccy}" in prices and prices[f"USD{ccy}"] > 0:
        return 1.0 / prices[f"USD{ccy}"]
    return FALLBACK_USD_PER_UNIT.get(ccy, 1.0)


def loss_per_lot(spec: SymbolSpec, entry: float, sl: float, prices: dict[str, float] | None = None) -> float:
    """Perda de 1 lote, na moeda da conta, se o preço for de `entry` até `sl`.

    Com `spec.tick_value` (vindo do MT5) usa o valor real do tick na moeda da
    conta. Sem ele (backtest/paper com specs aproximadas), converte para USD pela
    tabela de câmbio — só serve para simulação.
    """
    return price_move_value(spec, abs(entry - sl), prices)


def price_move_value(spec: SymbolSpec, distance: float, prices: dict[str, float] | None = None) -> float:
    """Valor (moeda da conta) de um movimento de `distance` no preço, para 1 lote."""
    if spec.tick_value is not None:
        if spec.tick_size <= 0 or spec.tick_value <= 0:
            return 0.0
        return distance / spec.tick_size * spec.tick_value
    return distance * spec.contract_size * usd_per_unit(spec.quote, prices)


# ── CSV ─────────────────────────────────────────────────────────────────────

def _parse_time(date_s: str, time_s: str | None) -> datetime:
    raw = f"{date_s} {time_s}" if time_s else date_s
    raw = raw.strip().replace(".", "-").replace("T", " ").rstrip("Z")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    if raw.isdigit():  # epoch em segundos
        return datetime.fromtimestamp(int(raw), tz=timezone.utc)
    raise ValueError(f"data/hora não reconhecida: {raw!r}")


def load_csv(path: str | Path) -> list[Candle]:
    """
    Aceita:
      * export do MT5: <DATE>\t<TIME>\t<OPEN>\t<HIGH>\t<LOW>\t<CLOSE>\t<TICKVOL>...
      * CSV genérico com cabeçalho: time,open,high,low,close[,volume|tick_volume]
    """
    text = Path(path).read_text(encoding="utf-8-sig")
    dialect = "excel-tab" if "\t" in text.splitlines()[0] else "excel"
    rows = list(csv.reader(text.splitlines(), dialect=dialect))
    header = [h.strip().strip("<>").lower() for h in rows[0]]
    idx = {name: i for i, name in enumerate(header)}

    def col(*names: str) -> int | None:
        for n in names:
            if n in idx:
                return idx[n]
        return None

    i_date, i_time = col("date", "time", "datetime", "timestamp"), col("time") if "date" in idx else None
    i_o, i_h, i_l, i_c = col("open"), col("high"), col("low"), col("close")
    i_v = col("tickvol", "tick_volume", "volume", "vol", "real_volume")
    if None in (i_date, i_o, i_h, i_l, i_c):
        raise ValueError(f"{path}: cabeçalho sem colunas de data/OHLC: {rows[0]}")

    candles = []
    for r in rows[1:]:
        if not r or not r[i_date].strip():
            continue
        t = _parse_time(r[i_date], r[i_time] if i_time is not None else None)
        candles.append(Candle(
            time=t, open=float(r[i_o]), high=float(r[i_h]), low=float(r[i_l]), close=float(r[i_c]),
            volume=float(r[i_v]) if i_v is not None and r[i_v] else 0.0,
        ))
    candles.sort(key=lambda c: c.time)
    return candles


def resample(candles: Iterable[Candle], hours: int) -> list[Candle]:
    """Agrega candles de 1h em blocos de `hours` alinhados à meia-noite UTC."""
    out: list[Candle] = []
    bucket: list[Candle] = []
    key = None
    for c in candles:
        k = c.time.replace(minute=0, second=0, microsecond=0, hour=(c.time.hour // hours) * hours)
        if key is not None and k != key:
            out.append(_merge(key, bucket))
            bucket = []
        key = k
        bucket.append(c)
    if bucket and key is not None:
        out.append(_merge(key, bucket))
    return out


def _merge(t: datetime, b: list[Candle]) -> Candle:
    return Candle(time=t, open=b[0].open, high=max(c.high for c in b), low=min(c.low for c in b),
                  close=b[-1].close, volume=sum(c.volume for c in b))


def market_closed(now: datetime) -> bool:
    """Forex fecha sexta 22:00 UTC e reabre domingo 22:00 UTC (regra do bot antigo)."""
    wd = now.weekday()
    return wd == 5 or (wd == 6 and now.hour < 22) or (wd == 4 and now.hour >= 22)


def h1_closed_before(candles: list[Candle], now: datetime) -> list[Candle]:
    """Só candles de 1h já fechados em `now` (evita olhar o candle em formação)."""
    return [c for c in candles if c.time + timedelta(hours=1) <= now]
