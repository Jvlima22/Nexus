"""
Adaptador de perpétuos de cripto via ccxt — feed (dados) e, no modo `crypto`, ordens.

Corretora padrão: Bybit (NEXUS_CRYPTO_EXCHANGE=bybit), porque tem testnet completa
de perpétuos USDT, aceita stop e alvo anexados à ordem de entrada e tem websocket
no ccxt.pro. Outra corretora do ccxt com perpétuos lineares funciona trocando o id;
nelas o stop e o alvo vão como ordens reduce-only separadas logo após a entrada.

Segurança (o mesmo espírito do adaptador MT5):
  * Chave de API só do ambiente (CRYPTO_API_KEY / CRYPTO_API_SECRET). Use uma chave
    sem permissão de saque, de preferência numa subconta só do robô.
  * Testnet por padrão. Rede principal exige NEXUS_CRYPTO_TESTNET=false **e**
    NEXUS_ALLOW_REAL_ACCOUNT=true (e o backtest aprovado, ver validation.py).
  * Toda entrada tem stop. Se o stop não ficar na corretora, a posição é fechada
    na hora (falha fechada).
  * Entrada é LIMIT IOC no pior preço que o risco aprovou: a corretora não consegue
    executar mais caro que isso; o que não executar na hora é cancelado.
  * Margem isolada e alavancagem baixa (padrão 2x, teto rígido 3x) aplicadas por
    símbolo antes da primeira ordem; se a corretora recusar, a ordem não sai.
  * Só gerencia posições que o próprio engine abriu (registro em runtime/), como o
    magic do MT5. Posição aberta à mão na mesma conta é ignorada.

Símbolos: o engine usa BTCUSDT; o ccxt usa BTC/USDT:USDT. A tradução sai dos
mercados da corretora (perpétuo linear liquidado na moeda de cotação).
"""
from __future__ import annotations

import json
import logging
import math
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..config import CryptoCredentials, EngineConfig
from ..data import crypto_spec
from ..models import Account, Candle, ClosedTrade, OrderIntent, Position, SymbolSpec, to_jsonable
from .broker import BrokerError
from .crypto_stream import MarketStream, TIMEFRAMES, row_to_candle

logger = logging.getLogger("nexus.crypto")

TF_SECONDS = {"H1": 3600, "H4": 4 * 3600}
MARKETS_TTL_S = 6 * 3600
FUNDING_TTL_S = 300
POSITIONS_TTL_S = 2.0
TICK_SIZE_MODE = 4  # ccxt.TICK_SIZE


def _wrap(exc: Exception, what: str, exchange_id: str) -> BrokerError:
    return BrokerError(f"{exchange_id}: {what} falhou: {type(exc).__name__}: {str(exc)[:200]}")


def client_order_id(signal_id: str) -> str:
    """Id do cliente aceito pelas corretoras (letras, números, - e _; até 36)."""
    return ("nexus-" + re.sub(r"[^A-Za-z0-9_-]", "", signal_id))[:36]


class CryptoSession:
    """Cliente ccxt compartilhado entre feed e broker."""

    def __init__(self, cfg: EngineConfig, exchange=None, credentials: CryptoCredentials | None = None):
        self.cfg = cfg
        # Paper e backtest leem o dado público da rede principal (preço real, sem conta).
        # Só o modo `crypto` fala com a testnet — onde a conta de teste vive.
        self.testnet = cfg.mode == "crypto" and cfg.crypto_testnet
        self.private = credentials is not None or bool(getattr(exchange, "apiKey", ""))
        self.ex = exchange if exchange is not None else self._make(credentials)
        self.exchange_id = str(getattr(self.ex, "id", cfg.crypto_exchange))
        self._markets_at = 0.0
        self._to_unified: dict[str, str] = {}

    def _make(self, credentials: CryptoCredentials | None):
        try:
            import ccxt  # noqa: PLC0415
        except ImportError as exc:
            raise BrokerError("Biblioteca ccxt indisponível: pip install ccxt") from exc
        klass = getattr(ccxt, self.cfg.crypto_exchange, None)
        if klass is None:
            raise BrokerError(f"corretora {self.cfg.crypto_exchange!r} não existe no ccxt")
        opts: dict = {"enableRateLimit": True, "options": {"defaultType": "swap"}}
        if self.cfg.crypto_exchange == "bybit":
            opts["options"]["fetchMarkets"] = {"types": ["linear"]}  # só perpétuos USDT/USDC
        if credentials:
            opts.update(apiKey=credentials.api_key, secret=credentials.secret)
            if credentials.password:
                opts["password"] = credentials.password
        ex = klass(opts)
        if self.testnet:
            try:
                ex.set_sandbox_mode(True)
            except Exception as exc:  # noqa: BLE001
                raise BrokerError(
                    f"{self.cfg.crypto_exchange} não tem testnet no ccxt; use outra corretora "
                    "(bybit tem) ou rode em paper"
                ) from exc
        return ex

    def call(self, what: str, fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except BrokerError:
            raise
        except Exception as exc:  # noqa: BLE001 — erro do ccxt/rede vira BrokerError
            raise _wrap(exc, what, self.exchange_id) from exc

    def markets(self) -> dict:
        if not self._to_unified or time.time() - self._markets_at > MARKETS_TTL_S:
            markets = self.call("carregar mercados", self.ex.load_markets, bool(self._to_unified))
            mapping = {}
            for unified, m in markets.items():
                if not (m.get("swap") and m.get("linear")) or m.get("active") is False:
                    continue
                if m.get("settle") and m.get("settle") != m.get("quote"):
                    continue
                mapping[f"{m['base']}{m['quote']}".upper()] = unified
            self._to_unified = mapping
            self._markets_at = time.time()
        return self.ex.markets

    def unified(self, symbol: str) -> str:
        self.markets()
        u = self._to_unified.get(symbol.upper())
        if not u:
            raise BrokerError(f"{self.exchange_id} não tem perpétuo linear para {symbol}")
        return u

    def market(self, symbol: str) -> dict:
        return self.markets()[self.unified(symbol)]

    def tick(self, value) -> float | None:
        if value is None:
            return None
        if getattr(self.ex, "precisionMode", TICK_SIZE_MODE) == TICK_SIZE_MODE:
            return float(value)
        return 10.0 ** -int(value)


class CryptoFeed:
    """Dados de mercado: candles fechados (REST, com websocket de reserva), cotação
    em tempo real (livro de ordens via websocket, REST de reserva) e funding."""

    name = "crypto"

    def __init__(self, session: CryptoSession, stream: MarketStream | None = None, clock=None):
        self.s = session
        self.stream = stream
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._cache: dict[tuple[str, str], list[Candle]] = {}
        self._funding: dict[str, tuple[float, float | None]] = {}

    # ── websocket ───────────────────────────────────────────────────────────
    def start_stream(self, symbols: list[str]) -> None:
        if self.stream is not None or not self.s.cfg.crypto_stream:
            return
        mapping = {}
        for sym in symbols:
            try:
                mapping[sym] = self.s.unified(sym)
            except BrokerError as exc:
                logger.warning("%s fica fora do stream: %s", sym, exc)
        if not mapping:
            return
        try:
            self.stream = MarketStream(self.s.exchange_id, self.s.testnet, mapping, timeframes=("H1",))
            self.stream.start()
        except Exception as exc:  # noqa: BLE001 — sem websocket o feed segue por REST
            logger.warning("websocket indisponível (%s); seguindo só com REST", exc)
            self.stream = None

    def stop_stream(self) -> None:
        if self.stream is not None:
            self.stream.stop()

    # ── interface usada pelo live.fetch_market ──────────────────────────────
    def candles(self, symbol: str, timeframe: str, count: int) -> list[Candle]:
        """Só candles FECHADOS. Busca na REST quando um candle novo deveria ter fechado."""
        secs = TF_SECONDS[timeframe]
        now = self._clock()
        last_closed = datetime.fromtimestamp((int(now.timestamp()) // secs - 1) * secs, tz=timezone.utc)
        key = (symbol, timeframe)
        cached = self._cache.get(key, [])
        if len(cached) < count or cached[-1].time < last_closed:
            try:
                rows = self.s.call("buscar candles", self.s.ex.fetch_ohlcv, self.s.unified(symbol),
                                   TIMEFRAMES[timeframe], None, count + 2)
                cached = self._merge(cached, [row_to_candle(r) for r in rows or []])
            except BrokerError:
                if not (self.stream and self.stream.candles(symbol, timeframe)):
                    raise
            if self.stream and (not cached or cached[-1].time < last_closed):
                # REST atrasada ou fora do ar: completa com o websocket
                cached = self._merge(cached, self.stream.candles(symbol, timeframe))
        closed = [c for c in cached if c.time + timedelta(seconds=secs) <= now]
        self._cache[key] = closed[-max(count, 400):]
        return closed[-count:]

    @staticmethod
    def _merge(old: list[Candle], new: list[Candle]) -> list[Candle]:
        by_time = {c.time: c for c in old}
        by_time.update({c.time: c for c in new})
        return [by_time[t] for t in sorted(by_time)]

    def spec(self, symbol: str) -> SymbolSpec:
        m = self.s.market(symbol)
        tick = self.s.tick((m.get("precision") or {}).get("price")) or 0.01
        step = self.s.tick((m.get("precision") or {}).get("amount")) or 0.001
        amount = (m.get("limits") or {}).get("amount") or {}
        spec = crypto_spec(symbol, tick_size=tick, volume_step=step,
                           volume_min=float(amount.get("min") or step),
                           volume_max=float(amount.get("max") or 1_000_000.0),
                           contract_size=float(m.get("contractSize") or 1.0))
        try:
            bid, ask = self.quote(symbol)
            spread_ticks = max(1.0, round((ask - bid) / tick, 1))
        except BrokerError:
            spread_ticks = 1.0
        return SymbolSpec(**{**spec.__dict__, "spread_points": spread_ticks})

    def quote(self, symbol: str) -> tuple[float, float]:
        if self.stream:
            top = self.stream.top(symbol)
            if top:
                return top
        u = self.s.unified(symbol)
        t = self.s.call("buscar cotação", self.s.ex.fetch_ticker, u)
        bid, ask = t.get("bid"), t.get("ask")
        if not bid or not ask:
            book = self.s.call("buscar livro", self.s.ex.fetch_order_book, u, 5)
            bid = book["bids"][0][0] if book.get("bids") else None
            ask = book["asks"][0][0] if book.get("asks") else None
        if not bid or not ask:
            raise BrokerError(f"sem cotação para {symbol}")
        return float(bid), float(ask)

    def funding_rate(self, symbol: str) -> float | None:
        """Taxa de funding do período atual (0.0001 = 0,01%). None se a corretora não informar."""
        cached = self._funding.get(symbol)
        if cached and time.time() - cached[0] < FUNDING_TTL_S:
            return cached[1]
        try:
            f = self.s.call("buscar funding", self.s.ex.fetch_funding_rate, self.s.unified(symbol))
            rate = f.get("fundingRate")
            rate = float(rate) if rate is not None else None
        except BrokerError as exc:
            logger.warning("funding de %s indisponível: %s", symbol, exc)
            rate = None
        self._funding[symbol] = (time.time(), rate)
        return rate

    def account_currency(self) -> str:
        return "USDT"


class CryptoBroker:
    """Ordens na conta de perpétuos. Só é criado pelo modo `crypto` (ver live.py)."""

    name = "crypto"

    def __init__(self, cfg: EngineConfig, session: CryptoSession, feed: CryptoFeed | None = None,
                 book_path: Path | None = None, sleep=time.sleep):
        self.cfg = cfg
        self.s = session
        self.feed = feed or CryptoFeed(session)
        self.book_path = Path(book_path) if book_path else cfg.crypto_book_path
        self._sleep = sleep
        if not session.private:
            raise BrokerError("Modo crypto sem chave de API: defina CRYPTO_API_KEY e CRYPTO_API_SECRET.")
        if not session.testnet and not cfg.allow_real_account:
            raise BrokerError(
                "NEXUS_CRYPTO_TESTNET=false aponta para a conta REAL. O engine recusa operar nela "
                "sem NEXUS_ALLOW_REAL_ACCOUNT=true."
            )
        # Bybit: stop/alvo anexados à entrada e editáveis no endpoint de posição.
        # Outras: stop e alvo como ordens reduce-only separadas.
        self.attached = self.s.exchange_id == "bybit"
        self._prepared: set[str] = set()
        self._live_cache: tuple[float, dict[str, dict]] = (0.0, {})
        self._open: dict[str, dict] = {}
        self._closed: list[dict] = []
        self._load()

    # ── mercado ─────────────────────────────────────────────────────────────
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

    # ── conta ───────────────────────────────────────────────────────────────
    def _settle(self) -> str:
        for sym in self.cfg.symbols:
            try:
                return str(self.s.market(sym).get("settle") or "USDT")
            except BrokerError:
                continue
        return "USDT"

    def account(self) -> Account:
        bal = self.s.call("ler saldo", self.s.ex.fetch_balance)
        ccy = self._settle()
        total = (bal.get("total") or {}).get(ccy)
        if total is None:
            total = (bal.get(ccy) or {}).get("total")
        if total is None:
            raise BrokerError(f"saldo em {ccy} não veio da corretora")
        upnl = sum(float(p.get("unrealizedPnl") or 0.0) for p in self._live_positions().values())
        return Account(balance=round(float(total), 2), equity=round(float(total) + upnl, 2), currency=ccy,
                       margin_level=None, is_demo=self.s.testnet)

    def positions(self) -> list[Position]:
        live = self._live_positions()
        out = []
        for pid, rec in self._open.items():
            p = live.get(rec["unified"])
            if not p:
                continue
            side = "BUY" if str(p.get("side")).lower() == "long" else "SELL"
            if side != rec["side"]:
                logger.warning("posição %s em %s mudou de lado na corretora; ignorada", pid, rec["symbol"])
                continue
            if self.attached:
                sl = float(p.get("stopLossPrice") or 0.0)
                tp = float(p.get("takeProfitPrice") or 0.0)
            else:
                sl, tp = float(rec["sl"]), float(rec.get("tp") or 0.0)
            out.append(Position(
                id=pid, symbol=rec["symbol"], side=side, volume=float(p.get("contracts") or 0.0),
                entry=float(p.get("entryPrice") or rec["entry"]), sl=sl, tp=tp,
                opened_at=datetime.fromisoformat(rec["opened_at"]), initial_sl=float(rec["initial_sl"]),
                signal_id=rec.get("signal_id", ""), risk_amount=float(rec.get("risk_amount", 0.0)),
                notional=float(rec.get("notional", 0.0)),
            ))
        return out

    def _live_positions(self) -> dict[str, dict]:
        """Posições abertas na corretora (contratos > 0), por símbolo unificado."""
        at, cached = self._live_cache
        if time.monotonic() - at < POSITIONS_TTL_S:
            return cached
        symbols = sorted({rec["unified"] for rec in self._open.values()} |
                         {self._safe_unified(s) for s in self.cfg.symbols} - {None})
        rows = self.s.call("listar posições", self.s.ex.fetch_positions, symbols or None)
        if rows is None:
            # Falha de leitura não é "conta zerada": operar sem saber a exposição é pior que pular o ciclo.
            raise BrokerError("corretora não listou as posições")
        live = {}
        for p in rows:
            if float(p.get("contracts") or 0.0) > 0:
                live[p["symbol"]] = p
        self._live_cache = (time.monotonic(), live)
        return live

    def _safe_unified(self, symbol: str) -> str | None:
        try:
            return self.s.unified(symbol)
        except BrokerError:
            return None

    def _invalidate(self) -> None:
        self._live_cache = (0.0, {})

    # ── ordens ──────────────────────────────────────────────────────────────
    def _prepare(self, unified: str) -> None:
        """Margem isolada e alavancagem baixa no símbolo, uma vez por sessão."""
        if unified in self._prepared:
            return
        ex = self.s.ex
        if self.s.exchange_id == "bybit":
            try:
                ex.set_position_mode(False, unified)  # one-way: uma posição por símbolo
            except Exception as exc:  # noqa: BLE001 — já está em one-way na maioria das contas
                logger.debug("modo de posição: %s", exc)
        for what, fn, args in (
            ("margem", ex.set_margin_mode, (self.cfg.crypto_margin_mode, unified)),
            ("alavancagem", ex.set_leverage, (self.cfg.crypto_leverage, unified)),
        ):
            try:
                fn(*args)
            except Exception as exc:  # noqa: BLE001
                text = str(exc).lower()
                if "not modified" in text or "110043" in text or "110026" in text or "no need" in text:
                    continue  # já estava assim
                raise _wrap(exc, f"ajustar {what} de {unified}", self.s.exchange_id) from exc
        self._prepared.add(unified)

    def submit(self, intent: OrderIntent) -> Position:
        s = intent.signal
        if s.sl <= 0 or s.tp <= 0:
            raise BrokerError("ordem sem SL/TP recusada")
        if any(rec["symbol"] == s.symbol for rec in self._open.values()):
            raise BrokerError(f"já existe posição do engine em {s.symbol}")
        ex, u = self.s.ex, self.s.unified(s.symbol)
        self._prepare(u)
        bid, ask = self.quote(s.symbol)
        price = ask if s.side == "BUY" else bid
        d = 1 if s.side == "BUY" else -1
        limit = intent.limit_price if intent.limit_price is not None else price
        if (price - limit) * d > 1e-12:
            raise BrokerError(f"preço piorou de {limit} para {price} antes do envio")
        amount = float(ex.amount_to_precision(u, intent.volume))
        if amount <= 0:
            raise BrokerError(f"lote {intent.volume} abaixo da precisão de {s.symbol}")
        side = "buy" if s.side == "BUY" else "sell"
        params: dict = {"timeInForce": "IOC", "clientOrderId": client_order_id(s.id)}
        if self.attached:
            params["stopLoss"] = {"triggerPrice": float(ex.price_to_precision(u, s.sl))}
            params["takeProfit"] = {"triggerPrice": float(ex.price_to_precision(u, s.tp))}
        order = self.s.call("enviar ordem", ex.create_order, u, "limit", side, amount,
                            float(ex.price_to_precision(u, limit)), params)
        self._invalidate()
        filled, avg = self._fill_of(order, u, price)
        if filled <= 0:
            raise BrokerError("ordem IOC não executou: o preço andou além do limite aprovado")

        spec = self.spec(s.symbol)
        pid = str(order["id"])
        rec = {
            "id": pid, "symbol": s.symbol, "unified": u, "side": s.side, "volume": filled,
            "entry": avg, "sl": s.sl, "tp": s.tp, "initial_sl": s.sl,
            "opened_at": datetime.now(timezone.utc).isoformat(), "signal_id": s.id,
            "risk_amount": round(intent.risk_amount * filled / intent.volume, 2) if intent.volume else 0.0,
            "notional": round(spec.notional(filled, avg), 2), "contract_size": spec.contract_size,
            "stop_order": None, "tp_order": None,
        }
        self._open[pid] = rec
        self._save()  # registra antes de proteger: se o processo cair aqui, a posição não fica órfã
        self._protect(rec, side)
        return Position(
            id=pid, symbol=s.symbol, side=s.side, volume=filled, entry=avg, sl=rec["sl"], tp=rec["tp"],
            opened_at=datetime.fromisoformat(rec["opened_at"]), initial_sl=s.sl, signal_id=s.id,
            risk_amount=rec["risk_amount"], notional=rec["notional"],
        )

    def _fill_of(self, order: dict, unified: str, fallback_price: float) -> tuple[float, float]:
        """Quanto a IOC executou e a que preço médio."""
        for attempt in range(4):
            status = order.get("status")
            if order.get("filled") is not None and status in ("closed", "canceled", "cancelled", "expired"):
                filled = float(order["filled"])
                return filled, float(order.get("average") or order.get("price") or fallback_price)
            if attempt:
                self._sleep(0.5)
            params = {"acknowledged": True} if self.s.exchange_id == "bybit" else {}
            try:
                order = self.s.ex.fetch_order(order["id"], unified, params)
            except Exception as exc:  # noqa: BLE001
                logger.warning("não consegui ler a ordem %s: %s", order.get("id"), exc)
                break
        # Sem status final: confere a posição na corretora (fonte da verdade da exposição).
        self._invalidate()
        p = self._live_positions().get(unified)
        if p and float(p.get("contracts") or 0) > 0:
            return float(p["contracts"]), float(p.get("entryPrice") or fallback_price)
        return 0.0, fallback_price

    def _protect(self, rec: dict, entry_side: str) -> None:
        """Garante o stop na corretora; sem stop, fecha a posição na hora."""
        u = rec["unified"]
        if self.attached:
            self._invalidate()
            p = self._live_positions().get(u) or {}
            if float(p.get("stopLossPrice") or 0.0) > 0:
                return
            try:
                self._set_position_stop(rec, rec["sl"], with_tp=True)
                return
            except BrokerError as exc:
                self._emergency_close(rec, entry_side)
                raise BrokerError(f"stop não ficou na corretora ({exc}); posição fechada") from exc
        try:
            rec["stop_order"] = self._place_exit(u, entry_side, rec["volume"], rec["sl"], "stopLossPrice")
        except BrokerError as exc:
            self._emergency_close(rec, entry_side)
            raise BrokerError(f"stop recusado ({exc}); posição fechada") from exc
        try:
            rec["tp_order"] = self._place_exit(u, entry_side, rec["volume"], rec["tp"], "takeProfitPrice")
        except BrokerError as exc:
            logger.warning("alvo de %s não foi aceito: %s", rec["symbol"], exc)
            rec["tp"] = 0.0  # o PositionManager avisa que está sem alvo; o stop segue protegendo
        self._save()

    def _place_exit(self, unified: str, entry_side: str, amount: float, trigger: float, kind: str) -> str:
        ex = self.s.ex
        opp = "sell" if entry_side == "buy" else "buy"
        order = self.s.call("enviar ordem de saída", ex.create_order, unified, "market", opp, amount, None,
                            {kind: float(ex.price_to_precision(unified, trigger)), "reduceOnly": True})
        return str(order["id"])

    def _set_position_stop(self, rec: dict, sl: float, with_tp: bool = False) -> None:
        """Bybit: grava stop (e alvo) direto na posição — o servidor guarda mesmo se o robô cair."""
        ex, u = self.s.ex, rec["unified"]
        market = self.s.markets()[u]
        req = {"category": "linear", "symbol": market["id"], "positionIdx": 0, "tpslMode": "Full",
               "stopLoss": ex.price_to_precision(u, sl), "slTriggerBy": "LastPrice"}
        if with_tp and rec.get("tp"):
            req["takeProfit"] = ex.price_to_precision(u, rec["tp"])
        self.s.call("gravar stop na posição", ex.private_post_v5_position_trading_stop, req)
        self._invalidate()

    def _emergency_close(self, rec: dict, entry_side: str) -> None:
        opp = "sell" if entry_side == "buy" else "buy"
        try:
            self.s.call("fechar posição sem stop", self.s.ex.create_order, rec["unified"], "market", opp,
                        rec["volume"], None, {"reduceOnly": True})
            rec["close_reason"] = "stop_guard"
        except BrokerError as exc:
            logger.error("NÃO consegui fechar %s sem stop: %s — feche à mão", rec["symbol"], exc)
        self._invalidate()
        self._save()

    def modify_sl(self, position_id: str, sl: float) -> None:
        rec = self._open.get(position_id)
        if not rec:
            raise BrokerError(f"posição {position_id} não existe no registro do engine")
        if sl <= 0:
            raise BrokerError("stop não pode ser removido")
        u = rec["unified"]
        sl = float(self.s.ex.price_to_precision(u, sl))
        if self.attached:
            self._set_position_stop(rec, sl)
        else:
            # coloca o novo stop ANTES de tirar o antigo: a posição nunca fica sem stop
            entry_side = "buy" if rec["side"] == "BUY" else "sell"
            new_id = self._place_exit(u, entry_side, rec["volume"], sl, "stopLossPrice")
            old = rec.get("stop_order")
            rec["stop_order"] = new_id
            if old:
                self._cancel(old, u)
        rec["sl"] = sl
        self._save()

    def _cancel(self, order_id: str, unified: str) -> None:
        for params in ({}, {"trigger": True}, {"stop": True}):
            try:
                self.s.ex.cancel_order(order_id, unified, params)
                return
            except Exception:  # noqa: BLE001 — tenta como ordem condicional
                continue
        logger.warning("ordem %s em %s não foi cancelada (reduce-only: não abre posição)", order_id, unified)

    def close(self, position_id: str, reason: str = "manual") -> ClosedTrade | None:
        rec = self._open.get(position_id)
        if not rec:
            return None
        p = self._live_positions().get(rec["unified"])
        if not p:
            return None
        opp = "sell" if rec["side"] == "BUY" else "buy"
        self.s.call("fechar posição", self.s.ex.create_order, rec["unified"], "market", opp,
                    float(p.get("contracts") or rec["volume"]), None, {"reduceOnly": True})
        rec["close_reason"] = reason
        self._invalidate()
        self._save()
        return None  # o fechamento entra pelo closed_trades() no próximo ciclo (como no MT5)

    def closed_trades(self) -> list[ClosedTrade]:
        if self._open:
            live = self._live_positions()
            for pid, rec in list(self._open.items()):
                if rec["unified"] in live:
                    continue
                trade = self._build_closed(rec)
                if trade is None:
                    continue  # execução de saída ainda não apareceu: o engine segura novas entradas
                for oid in (rec.get("stop_order"), rec.get("tp_order")):
                    if oid:
                        self._cancel(oid, rec["unified"])
                self._closed.append(to_jsonable(trade))
                del self._open[pid]
                self._save()
        return [_trade_from_dict(t) for t in self._closed]

    def _build_closed(self, rec: dict) -> ClosedTrade | None:
        u = rec["unified"]
        opened = datetime.fromisoformat(rec["opened_at"])
        since = int(opened.timestamp() * 1000) - 60_000
        trades = self.s.call("ler execuções", self.s.ex.fetch_my_trades, u, since) or []
        exit_side = "sell" if rec["side"] == "BUY" else "buy"
        exits = [t for t in trades if t.get("side") == exit_side and str(t.get("order")) != rec["id"]
                 and (t.get("timestamp") or 0) >= since]
        entries = [t for t in trades if str(t.get("order")) == rec["id"]]
        qty = sum(float(t.get("amount") or 0) for t in exits)
        if qty < float(rec["volume"]) * 0.999:
            return None
        exit_px = sum(float(t["price"]) * float(t["amount"]) for t in exits) / qty
        fees = 0.0
        for t in entries + exits:
            fee = t.get("fee") or {}
            if fee.get("cost") and str(fee.get("currency", "")).upper() in ("USDT", "USDC", "USD"):
                fees += float(fee["cost"])
        d = 1 if rec["side"] == "BUY" else -1
        gross = (exit_px - float(rec["entry"])) * d * float(rec["volume"]) * float(rec.get("contract_size", 1.0))
        pnl = round(gross - fees, 2)
        closed_at = datetime.fromtimestamp(max(t.get("timestamp") or 0 for t in exits) / 1000, tz=timezone.utc)
        risk = float(rec.get("risk_amount") or 0.0)
        return ClosedTrade(
            position_id=rec["id"], symbol=rec["symbol"], side=rec["side"], volume=float(rec["volume"]),
            entry=float(rec["entry"]), exit=round(exit_px, 10), opened_at=opened, closed_at=closed_at,
            pnl=pnl, reason=rec.get("close_reason") or _exit_reason(rec, exit_px),
            r_multiple=round(pnl / risk, 3) if risk else 0.0, signal_id=rec.get("signal_id", ""),
        )

    # ── registro ────────────────────────────────────────────────────────────
    def _save(self) -> None:
        self.book_path.parent.mkdir(parents=True, exist_ok=True)
        data = {"exchange": self.s.exchange_id, "testnet": self.s.testnet,
                "open": self._open, "closed": self._closed[-1000:]}
        tmp = self.book_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.book_path)

    def _load(self) -> None:
        if not self.book_path.is_file():
            return
        data = json.loads(self.book_path.read_text(encoding="utf-8"))
        if bool(data.get("testnet")) != self.s.testnet:
            raise BrokerError(f"{self.book_path} é de outra rede (testnet={data.get('testnet')}); não misturo registros")
        self._open = dict(data.get("open") or {})
        self._closed = list(data.get("closed") or [])


def _exit_reason(rec: dict, exit_px: float) -> str:
    sl, tp, entry = float(rec["sl"]), float(rec.get("tp") or 0.0), float(rec["entry"])
    if tp and abs(exit_px - tp) < abs(exit_px - sl):
        return "tp"
    if math.isclose(sl, float(rec["initial_sl"])):
        return "sl"
    if math.isclose(sl, entry, rel_tol=1e-6):
        return "breakeven"
    d = 1 if rec["side"] == "BUY" else -1
    return "trailing" if (sl - entry) * d > 0 else "sl"


def _trade_from_dict(t: dict) -> ClosedTrade:
    t = dict(t)
    t["opened_at"] = datetime.fromisoformat(t["opened_at"])
    t["closed_at"] = datetime.fromisoformat(t["closed_at"])
    return ClosedTrade(**t)
