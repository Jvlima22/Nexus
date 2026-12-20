"""
Interface de corretora e a conta simulada (PaperBroker).

Convenção de preço do paper/backtest: os candles são BID (como no export do
MT5); ASK = BID + spread do símbolo. Compra entra no ASK e sai no BID; venda
entra no BID e sai no ASK. Se um candle toca stop e alvo, o paper assume o stop
(pessimista). Gap além do stop sai no preço de abertura do candle.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Protocol

from ..data import price_move_value, spec_for
from ..models import Account, Candle, ClosedTrade, OrderIntent, Position, SymbolSpec, utcnow


class Broker(Protocol):
    name: str

    def account(self) -> Account: ...
    def spec(self, symbol: str) -> SymbolSpec: ...
    def quote(self, symbol: str) -> tuple[float, float]: ...
    def positions(self) -> list[Position]: ...
    def submit(self, intent: OrderIntent) -> Position: ...
    def modify_sl(self, position_id: str, sl: float) -> None: ...
    def close(self, position_id: str, reason: str) -> ClosedTrade | None: ...
    def closed_trades(self) -> list[ClosedTrade]: ...
    def prices(self) -> dict[str, float]: ...


class BrokerError(RuntimeError):
    pass


class PaperBroker:
    name = "paper"

    def __init__(self, initial_balance: float, commission_per_lot: float = 0.0,
                 book_path: Path | None = None, specs: dict[str, SymbolSpec] | None = None):
        self.balance = initial_balance
        self.commission_per_lot = commission_per_lot
        self.book_path = Path(book_path) if book_path else None
        self._specs = dict(specs or {})
        self._bid: dict[str, float] = {}
        self._positions: dict[str, Position] = {}
        self._closed: list[ClosedTrade] = []
        self._seq = 0
        self.now = utcnow()
        if self.book_path and self.book_path.is_file():
            self._load()

    # ── mercado ──
    def spec(self, symbol: str) -> SymbolSpec:
        if symbol not in self._specs:
            self._specs[symbol] = spec_for(symbol)
        return self._specs[symbol]

    def set_spec(self, spec: SymbolSpec) -> None:
        self._specs[spec.symbol] = spec

    def set_price(self, symbol: str, bid: float, when=None) -> None:
        self._bid[symbol] = bid
        if when is not None:
            self.now = when

    def quote(self, symbol: str) -> tuple[float, float]:
        if symbol not in self._bid:
            raise BrokerError(f"sem preço para {symbol}")
        s = self.spec(symbol)
        bid = self._bid[symbol]
        return bid, round(bid + s.spread_points * s.point, s.digits)

    def prices(self) -> dict[str, float]:
        return dict(self._bid)

    # ── conta ──
    def account(self) -> Account:
        return Account(balance=round(self.balance, 2), equity=round(self.balance + self.floating_pnl(), 2),
                       is_demo=True)

    def positions(self) -> list[Position]:
        return list(self._positions.values())

    def closed_trades(self) -> list[ClosedTrade]:
        return list(self._closed)

    def floating_pnl(self) -> float:
        total = 0.0
        for p in self._positions.values():
            if p.symbol in self._bid:
                total += self._pnl(p, self._exit_price(p))
        return total

    # ── ordens ──
    def submit(self, intent: OrderIntent) -> Position:
        s = intent.signal
        if s.sl <= 0:
            raise BrokerError("ordem sem stop recusada")
        bid, ask = self.quote(s.symbol)
        entry = ask if s.side == "BUY" else bid
        self._seq += 1
        pos = Position(
            id=f"P{self._seq:05d}", symbol=s.symbol, side=s.side, volume=intent.volume,
            entry=entry, sl=s.sl, tp=s.tp, opened_at=self.now, initial_sl=s.sl,
            signal_id=s.id, risk_amount=intent.risk_amount,
            commission=round(self.commission_per_lot * intent.volume, 2),
            notional=round(self.spec(s.symbol).notional(intent.volume, entry), 2),
        )
        self.balance -= pos.commission
        self._positions[pos.id] = pos
        self._save()
        return pos

    def modify_sl(self, position_id: str, sl: float) -> None:
        pos = self._positions.get(position_id)
        if not pos:
            raise BrokerError(f"posição {position_id} não existe")
        if sl <= 0:
            raise BrokerError("stop não pode ser removido")
        pos.sl = sl
        self._save()

    def close(self, position_id: str, reason: str = "manual") -> ClosedTrade | None:
        pos = self._positions.get(position_id)
        if not pos:
            return None
        return self._close(pos, self._exit_price(pos), reason)

    def on_bar(self, symbol: str, candle: Candle) -> list[ClosedTrade]:
        """Processa stop/alvo das posições do símbolo dentro de um candle novo."""
        self.now = candle.time
        out = []
        s = self.spec(symbol)
        spread = s.spread_points * s.point
        for pos in [p for p in self._positions.values() if p.symbol == symbol]:
            if pos.opened_at >= candle.time:
                continue
            if pos.side == "BUY":
                if candle.open <= pos.sl:
                    out.append(self._close(pos, candle.open, self._stop_reason(pos)))
                elif candle.low <= pos.sl:
                    out.append(self._close(pos, pos.sl, self._stop_reason(pos)))
                elif candle.high >= pos.tp:
                    out.append(self._close(pos, max(pos.tp, candle.open) if candle.open >= pos.tp else pos.tp, "tp"))
            else:
                hi, lo, op = candle.high + spread, candle.low + spread, candle.open + spread
                if op >= pos.sl:
                    out.append(self._close(pos, op, self._stop_reason(pos)))
                elif hi >= pos.sl:
                    out.append(self._close(pos, pos.sl, self._stop_reason(pos)))
                elif lo <= pos.tp:
                    out.append(self._close(pos, min(pos.tp, op) if op <= pos.tp else pos.tp, "tp"))
        self._bid[symbol] = candle.close
        return out

    # ── internos ──
    def _stop_reason(self, pos: Position) -> str:
        if pos.sl == pos.initial_sl:
            return "sl"
        s = self.spec(pos.symbol)
        if abs(pos.sl - pos.entry) <= s.point / 2:
            return "breakeven"
        return "trailing" if (pos.sl - pos.entry) * pos.direction > 0 else "sl"

    def _exit_price(self, pos: Position) -> float:
        bid, ask = self.quote(pos.symbol)
        return bid if pos.side == "BUY" else ask

    def _pnl(self, pos: Position, exit_price: float) -> float:
        """P&L bruto (sem comissão) na moeda da conta."""
        s = self.spec(pos.symbol)
        return price_move_value(s, (exit_price - pos.entry) * pos.direction, self._bid) * pos.volume

    def _close(self, pos: Position, price: float, reason: str) -> ClosedTrade:
        gross = self._pnl(pos, price)
        self.balance += gross  # a comissão já saiu do saldo na abertura
        pnl = round(gross - pos.commission, 2)  # líquido da comissão cobrada na abertura
        risk = pos.risk_amount or 0.0
        trade = ClosedTrade(
            position_id=pos.id, symbol=pos.symbol, side=pos.side, volume=pos.volume,
            entry=pos.entry, exit=price, opened_at=pos.opened_at, closed_at=self.now,
            pnl=pnl, reason=reason, r_multiple=round(pnl / risk, 3) if risk else 0.0,
            signal_id=pos.signal_id,
        )
        del self._positions[pos.id]
        self._closed.append(trade)
        self._save()
        return trade

    def _save(self) -> None:
        if not self.book_path:
            return
        from ..models import to_jsonable
        self.book_path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "balance": self.balance, "seq": self._seq,
            "positions": [to_jsonable(p) for p in self._positions.values()],
            "closed": [to_jsonable(t) for t in self._closed[-1000:]],
        }
        tmp = self.book_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        tmp.replace(self.book_path)

    def _load(self) -> None:
        from datetime import datetime
        data = json.loads(self.book_path.read_text(encoding="utf-8"))
        self.balance = float(data["balance"])
        self._seq = int(data.get("seq", 0))
        for p in data.get("positions", []):
            p["opened_at"] = datetime.fromisoformat(p["opened_at"])
            pos = Position(**p)
            self._positions[pos.id] = pos
        for t in data.get("closed", []):
            t["opened_at"] = datetime.fromisoformat(t["opened_at"])
            t["closed_at"] = datetime.fromisoformat(t["closed_at"])
            self._closed.append(ClosedTrade(**t))
