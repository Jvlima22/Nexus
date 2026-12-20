"""
Stream de mercado em tempo real (websocket) para os perpétuos de cripto.

Roda o ccxt.pro numa thread própria com um laço asyncio e guarda o último estado
em memória: topo do livro (bid/ask) e os candles recentes de 1h e 4h, inclusive
o que está em formação. O feed lê daqui e só cai para a API REST quando o dado
do websocket está velho ou ausente.

Queda de conexão não derruba nada: cada assinatura reconecta sozinha com espera
crescente (1 s, 2 s, 4 s ... até 60 s).
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from datetime import datetime, timezone

from ..models import Candle

logger = logging.getLogger("nexus.crypto.stream")

TIMEFRAMES = {"H1": "1h", "H4": "4h"}
MAX_BACKOFF_S = 60.0
KEEP_CANDLES = 20


def make_pro_exchange(exchange_id: str, sandbox: bool):
    """Cliente websocket do ccxt.pro, sem credencial (só dado público)."""
    import ccxt.pro as ccxtpro  # noqa: PLC0415 — dependência opcional

    klass = getattr(ccxtpro, exchange_id, None)
    if klass is None:
        raise RuntimeError(f"ccxt.pro não tem websocket para {exchange_id}")
    options = {"defaultType": "swap"}
    if exchange_id == "bybit":
        options["fetchMarkets"] = {"types": ["linear"]}
    ex = klass({"enableRateLimit": True, "options": options})
    if sandbox:
        ex.set_sandbox_mode(True)
    return ex


class MarketStream:
    """`symbols`: símbolo do engine (BTCUSDT) → símbolo unificado do ccxt (BTC/USDT:USDT)."""

    def __init__(self, exchange_id: str, sandbox: bool, symbols: dict[str, str],
                 timeframes: tuple[str, ...] = ("H1", "H4"), factory=None, order_book: bool = True):
        self.exchange_id = exchange_id
        self.sandbox = sandbox
        self.symbols = dict(symbols)
        self.timeframes = timeframes
        self.order_book = order_book
        self._factory = factory or make_pro_exchange
        self._lock = threading.Lock()
        self._top: dict[str, tuple[float, float, float]] = {}  # sym -> (bid, ask, monotonic)
        self._candles: dict[tuple[str, str], dict[datetime, Candle]] = {}
        self._candle_seen: dict[tuple[str, str], float] = {}
        self._errors: dict[str, str] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._exchange = None

    # ── leitura (thread do engine) ──────────────────────────────────────────
    def top(self, symbol: str, max_age_s: float = 10.0) -> tuple[float, float] | None:
        with self._lock:
            row = self._top.get(symbol)
        if not row or time.monotonic() - row[2] > max_age_s:
            return None
        return row[0], row[1]

    def candles(self, symbol: str, timeframe: str, max_age_s: float = 120.0) -> list[Candle]:
        """Candles recentes do websocket (inclui o em formação). Vazio se o stream estiver parado."""
        key = (symbol, timeframe)
        with self._lock:
            seen = self._candle_seen.get(key)
            rows = sorted(self._candles.get(key, {}).values(), key=lambda c: c.time)
        if seen is None or time.monotonic() - seen > max_age_s:
            return []
        return rows

    def status(self) -> dict:
        with self._lock:
            return {"running": bool(self._thread and self._thread.is_alive()),
                    "symbols": sorted(self._top), "errors": dict(self._errors)}

    # ── ciclo de vida ───────────────────────────────────────────────────────
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="nexus-crypto-stream", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        loop = self._loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(lambda: None)
        if self._thread:
            self._thread.join(timeout)

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        try:
            loop.run_until_complete(self._main())
        except Exception:  # noqa: BLE001
            logger.exception("stream de cripto parou")
        finally:
            loop.close()

    async def _main(self) -> None:
        self._exchange = self._factory(self.exchange_id, self.sandbox)
        tasks = []
        for sym, unified in self.symbols.items():
            if self.order_book:
                tasks.append(asyncio.ensure_future(self._watch_book(sym, unified)))
            for tf in self.timeframes:
                tasks.append(asyncio.ensure_future(self._watch_ohlcv(sym, unified, tf)))
        try:
            while not self._stop.is_set():
                await asyncio.sleep(0.2)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            close = getattr(self._exchange, "close", None)
            if close:
                try:
                    await close()
                except Exception:  # noqa: BLE001
                    pass

    async def _forever(self, name: str, step) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            try:
                await step()
                backoff = 1.0
                with self._lock:
                    self._errors.pop(name, None)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — reconecta
                with self._lock:
                    self._errors[name] = f"{type(exc).__name__}: {exc}"[:200]
                logger.warning("stream %s caiu (%s); nova tentativa em %.0fs", name, exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, MAX_BACKOFF_S)

    async def _watch_book(self, sym: str, unified: str) -> None:
        async def step():
            book = await self._exchange.watch_order_book(unified, 5)
            bids, asks = book.get("bids") or [], book.get("asks") or []
            if bids and asks:
                with self._lock:
                    self._top[sym] = (float(bids[0][0]), float(asks[0][0]), time.monotonic())
        await self._forever(f"book:{sym}", step)

    async def _watch_ohlcv(self, sym: str, unified: str, tf: str) -> None:
        key = (sym, tf)

        async def step():
            rows = await self._exchange.watch_ohlcv(unified, TIMEFRAMES[tf])
            with self._lock:
                bucket = self._candles.setdefault(key, {})
                for r in rows:
                    c = row_to_candle(r)
                    bucket[c.time] = c
                for t in sorted(bucket)[:-KEEP_CANDLES]:
                    del bucket[t]
                self._candle_seen[key] = time.monotonic()
        await self._forever(f"ohlcv:{sym}:{tf}", step)


def row_to_candle(r) -> Candle:
    """[timestamp_ms, open, high, low, close, volume] do ccxt → Candle UTC."""
    return Candle(time=datetime.fromtimestamp(int(r[0]) / 1000, tz=timezone.utc), open=float(r[1]),
                  high=float(r[2]), low=float(r[3]), close=float(r[4]),
                  volume=float(r[5] or 0.0) if len(r) > 5 else 0.0)
