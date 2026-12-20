"""
Adaptador MetaTrader 5 — dados de mercado (feed) e, no modo `mt5`, ordens.

  * Credenciais só do ambiente (MT5_LOGIN, MT5_PASSWORD, MT5_SERVER) ou do
    terminal já logado. Nada fica no código.
  * Recusa conta real a menos que NEXUS_ALLOW_REAL_ACCOUNT=true.
  * Toda ordem sai com SL e TP no próprio request (o servidor guarda o stop
    mesmo que o robô caia).
  * Só enxerga/gerencia posições com o magic do NEXUS Engine.

A biblioteca MetaTrader5 só existe no Windows; o import é preguiçoso para o
resto do engine rodar em qualquer sistema.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from ..config import EngineConfig, Mt5Credentials
from ..models import Account, Candle, ClosedTrade, OrderIntent, Position, SymbolSpec
from .broker import BrokerError

logger = logging.getLogger("nexus.mt5")


def load_mt5():
    try:
        import MetaTrader5 as mt5  # type: ignore[import-not-found]
    except ImportError as exc:
        raise BrokerError(
            "Biblioteca MetaTrader5 indisponível (só Windows com o terminal instalado): "
            "pip install MetaTrader5"
        ) from exc
    return mt5


class Mt5Session:
    """Conexão compartilhada entre o feed e o broker."""

    def __init__(self, cfg: EngineConfig, mt5=None):
        self.cfg = cfg
        self.mt5 = mt5 or load_mt5()
        self._connected = False

    def connect(self) -> None:
        if self._connected and self.mt5.terminal_info() is not None:
            return
        creds = Mt5Credentials.from_env()
        ok = (self.mt5.initialize(login=creds.login, password=creds.password, server=creds.server)
              if creds else self.mt5.initialize())
        if not ok:
            raise BrokerError(f"MT5 não conectou: {self.mt5.last_error()}")
        self._connected = True

    def is_demo(self) -> bool:
        info = self.mt5.account_info()
        return info is not None and info.trade_mode == getattr(self.mt5, "ACCOUNT_TRADE_MODE_DEMO", 0)


class Mt5Feed:
    """Feed somente leitura. Usado no modo paper (ordens vão para o PaperBroker)."""

    name = "mt5"
    _TF = {"H1": "TIMEFRAME_H1", "H4": "TIMEFRAME_H4"}

    def __init__(self, session: Mt5Session):
        self.s = session

    def candles(self, symbol: str, timeframe: str, count: int) -> list[Candle]:
        mt5 = self.s.mt5
        self.s.connect()
        mt5.symbol_select(symbol, True)
        # pos=1 pula o candle em formação: só candles fechados entram na análise.
        rates = mt5.copy_rates_from_pos(symbol, getattr(mt5, self._TF[timeframe]), 1, count)
        if rates is None:
            return []
        return [Candle(time=datetime.fromtimestamp(int(r["time"]), tz=timezone.utc),
                       open=float(r["open"]), high=float(r["high"]), low=float(r["low"]),
                       close=float(r["close"]), volume=float(r["tick_volume"])) for r in rates]

    def spec(self, symbol: str) -> SymbolSpec:
        self.s.connect()
        info = self.s.mt5.symbol_info(symbol)
        if info is None:
            raise BrokerError(f"símbolo {symbol} não encontrado no MT5")
        return SymbolSpec(
            symbol=symbol, digits=info.digits, point=info.point, tick_size=info.trade_tick_size,
            contract_size=info.trade_contract_size, volume_min=info.volume_min,
            volume_max=info.volume_max, volume_step=info.volume_step, spread_points=float(info.spread),
            tick_value=float(info.trade_tick_value),
        )

    def account_currency(self) -> str:
        self.s.connect()
        info = self.s.mt5.account_info()
        return str(getattr(info, "currency", "") or "") if info is not None else ""

    def quote(self, symbol: str) -> tuple[float, float]:
        self.s.connect()
        tick = self.s.mt5.symbol_info_tick(symbol)
        if tick is None:
            raise BrokerError(f"sem cotação para {symbol}")
        return float(tick.bid), float(tick.ask)


class Mt5Broker:
    """Ordens reais na conta MT5. Só é criado pelo modo `mt5` (ver live.py)."""

    name = "mt5"

    def __init__(self, cfg: EngineConfig, session: Mt5Session):
        self.cfg = cfg
        self.s = session
        self.feed = Mt5Feed(session)
        self._closed_cache: dict[str, ClosedTrade] = {}
        self.s.connect()
        if not self.s.is_demo() and not cfg.allow_real_account:
            raise BrokerError(
                "A conta MT5 conectada é REAL. O engine recusa operar nela sem "
                "NEXUS_ALLOW_REAL_ACCOUNT=true."
            )

    @property
    def mt5(self):
        return self.s.mt5

    def account(self) -> Account:
        self.s.connect()
        a = self.mt5.account_info()
        return Account(balance=float(a.balance), equity=float(a.equity), currency=a.currency,
                       margin_level=float(a.margin_level) or None, is_demo=self.s.is_demo())

    def spec(self, symbol: str) -> SymbolSpec:
        return self.feed.spec(symbol)

    def quote(self, symbol: str) -> tuple[float, float]:
        return self.feed.quote(symbol)

    def prices(self) -> dict[str, float]:
        out = {}
        for sym in self.cfg.symbols:
            try:
                out[sym] = self.quote(sym)[0]
            except BrokerError:
                continue
        return out

    def positions(self) -> list[Position]:
        self.s.connect()
        rows = self.mt5.positions_get()
        if rows is None:
            # Falha de leitura não é "conta zerada": operar sem saber a exposição é pior que pular o ciclo.
            raise BrokerError(f"MT5 não listou as posições: {self.mt5.last_error()}")
        out = []
        for p in rows:
            if p.magic != self.cfg.magic:
                continue
            out.append(Position(
                id=str(p.ticket), symbol=p.symbol, side="BUY" if p.type == 0 else "SELL",
                volume=float(p.volume), entry=float(p.price_open), sl=float(p.sl), tp=float(p.tp),
                opened_at=datetime.fromtimestamp(int(p.time), tz=timezone.utc),
                initial_sl=float(p.sl), signal_id=(p.comment or ""),
            ))
        return out

    def submit(self, intent: OrderIntent) -> Position:
        s, mt5 = intent.signal, self.mt5
        if s.sl <= 0 or s.tp <= 0:
            raise BrokerError("ordem sem SL/TP recusada")
        bid, ask = self.quote(s.symbol)
        price = ask if s.side == "BUY" else bid
        deviation = 20
        if intent.limit_price is not None:
            # o risco foi aprovado no preço `limit_price`: nada pior que isso é enviado
            worse = (price - intent.limit_price) * (1 if s.side == "BUY" else -1)
            if worse > 1e-9:
                raise BrokerError(f"preço piorou de {intent.limit_price} para {price} antes do envio")
            info = mt5.symbol_info(s.symbol)
            point = float(getattr(info, "point", 0) or 0) if info is not None else 0.0
            deviation = int(-worse / point + 1e-9) if point > 0 else 0
        order_type = mt5.ORDER_TYPE_BUY if s.side == "BUY" else mt5.ORDER_TYPE_SELL
        last = None
        for filling in (mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_FOK):
            req = {
                "action": mt5.TRADE_ACTION_DEAL, "symbol": s.symbol, "volume": intent.volume,
                "type": order_type, "price": price, "sl": s.sl, "tp": s.tp, "deviation": deviation,
                "magic": self.cfg.magic, "comment": s.id[:31], "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": filling,
            }
            last = mt5.order_send(req)
            done_partial = getattr(mt5, "TRADE_RETCODE_DONE_PARTIAL", 10010)
            if last is not None and last.retcode in (mt5.TRADE_RETCODE_DONE, done_partial):
                filled = float(getattr(last, "volume", 0) or 0)
                if last.retcode == done_partial and filled <= 0:
                    break  # nada executado: não manda outra ordem cheia por cima
                # IOC parcial: o pedaço executado fica aberto e o resto é cancelado. Não
                # reenviar como FOK (abriria volume acima do aprovado pelo risco).
                return Position(
                    id=str(last.order), symbol=s.symbol, side=s.side, volume=filled or intent.volume,
                    entry=float(last.price or price), sl=s.sl, tp=s.tp,
                    opened_at=datetime.now(timezone.utc), initial_sl=s.sl,
                    signal_id=s.id, risk_amount=intent.risk_amount,
                )
        detail = f"{last.retcode} {last.comment}" if last is not None else str(mt5.last_error())
        raise BrokerError(f"MT5 recusou a ordem: {detail}")

    def modify_sl(self, position_id: str, sl: float) -> None:
        mt5 = self.mt5
        rows = mt5.positions_get(ticket=int(position_id)) or []
        if not rows:
            raise BrokerError(f"posição {position_id} não encontrada")
        p = rows[0]
        res = mt5.order_send({"action": mt5.TRADE_ACTION_SLTP, "symbol": p.symbol,
                              "position": p.ticket, "sl": sl, "tp": p.tp})
        if res is None or res.retcode != mt5.TRADE_RETCODE_DONE:
            raise BrokerError(f"MT5 não moveu o stop de {position_id}: {getattr(res, 'comment', '')}")

    def close(self, position_id: str, reason: str = "manual") -> ClosedTrade | None:
        mt5 = self.mt5
        rows = mt5.positions_get(ticket=int(position_id)) or []
        if not rows:
            return None
        p = rows[0]
        bid, ask = self.quote(p.symbol)
        res = mt5.order_send({
            "action": mt5.TRADE_ACTION_DEAL, "symbol": p.symbol, "volume": p.volume,
            "type": mt5.ORDER_TYPE_SELL if p.type == 0 else mt5.ORDER_TYPE_BUY,
            "position": p.ticket, "price": bid if p.type == 0 else ask, "deviation": 20,
            "magic": self.cfg.magic, "comment": f"nexus {reason}"[:31],
            "type_time": mt5.ORDER_TIME_GTC, "type_filling": mt5.ORDER_FILLING_IOC,
        })
        if res is None or res.retcode != mt5.TRADE_RETCODE_DONE:
            raise BrokerError(f"MT5 não fechou {position_id}: {getattr(res, 'comment', '')}")
        return None  # o fechamento entra pelo closed_trades() no próximo ciclo

    def closed_trades(self, days: int = 7) -> list[ClosedTrade]:
        """Posições do engine fechadas por COMPLETO nos últimos `days` dias.

        Cada posição vira um único ClosedTrade, somando todas as saídas (fechamento
        parcial feito no terminal inclusive). A entrada é buscada pela posição, então
        uma posição aberta antes da janela também é encontrada. Posição ainda aberta
        (parcialmente fechada) espera até fechar de vez.
        """
        mt5 = self.mt5
        now = datetime.now(timezone.utc)
        deals = mt5.history_deals_get(now - timedelta(days=days), now)
        if deals is None:
            raise BrokerError(f"MT5 não leu o histórico: {mt5.last_error()}")
        out_types = {mt5.DEAL_ENTRY_OUT, getattr(mt5, "DEAL_ENTRY_OUT_BY", mt5.DEAL_ENTRY_OUT)}
        pids = {str(d.position_id) for d in deals if d.entry in out_types}
        pending = pids - set(self._closed_cache)
        if pending:
            open_ids = {p.id for p in self.positions()}
            for pid in pending - open_ids:
                trade = self._resolve_position(int(pid), out_types)
                if trade:
                    self._closed_cache[pid] = trade
        return [self._closed_cache[p] for p in pids if p in self._closed_cache]

    def _resolve_position(self, position_id: int, out_types: set) -> ClosedTrade | None:
        mt5 = self.mt5
        deals = mt5.history_deals_get(position=position_id)
        if not deals:
            return None
        entry = next((d for d in deals if d.entry == mt5.DEAL_ENTRY_IN), None)
        if entry is None or entry.magic != self.cfg.magic:
            return None  # posição que não é do engine
        outs = sorted((d for d in deals if d.entry in out_types), key=lambda d: d.time)
        volume = sum(float(d.volume) for d in outs)
        if not outs or volume <= 0:
            return None
        def cost(d) -> float:
            return float(getattr(d, "commission", 0.0)) + float(getattr(d, "swap", 0.0)) + float(getattr(d, "fee", 0.0))
        pnl = sum(float(d.profit) + cost(d) for d in outs) + cost(entry)
        last = outs[-1]
        comment = (last.comment or "").lower()
        reason = "tp" if "tp" in comment else "sl" if "sl" in comment else "manual"
        return ClosedTrade(
            position_id=str(position_id), symbol=entry.symbol,
            side="BUY" if entry.type == mt5.DEAL_TYPE_BUY else "SELL", volume=volume,
            entry=float(entry.price), exit=sum(float(d.price) * float(d.volume) for d in outs) / volume,
            opened_at=datetime.fromtimestamp(int(entry.time), tz=timezone.utc),
            closed_at=datetime.fromtimestamp(int(last.time), tz=timezone.utc),
            pnl=round(pnl, 2), reason=reason, signal_id=entry.comment or "",
        )
