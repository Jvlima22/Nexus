"""
NewsAgent — junta manchetes recentes ligadas às moedas do sinal, para o Claude
Gate ler. Fonte: feeds RSS/Atom configurados em NEXUS_NEWS_RSS (lista separada
por vírgula). Sem feeds configurados, o gate recebe "sem manchetes".

Falha de rede nunca derruba o ciclo: devolve lista vazia e registra o erro.
O texto das manchetes é tratado como dado (o prompt do gate deixa isso explícito).
"""
from __future__ import annotations

import logging
import re
import time
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from ..config import EngineConfig
from ..models import split_symbol

logger = logging.getLogger("nexus.news")

# Palavras que ligam uma manchete a uma moeda (além do próprio código ISO).
KEYWORDS = {
    "USD": ["dollar", "fed", "fomc", "powell", "payroll", "nfp", "cpi", "treasury", "u.s."],
    "EUR": ["euro", "ecb", "lagarde", "eurozone", "germany"],
    "GBP": ["pound", "sterling", "boe", "bank of england", "uk "],
    "JPY": ["yen", "boj", "bank of japan", "japan"],
    "CHF": ["franc", "snb", "swiss"],
    "AUD": ["aussie", "rba", "australia"],
    "NZD": ["kiwi", "rbnz", "new zealand"],
    "CAD": ["loonie", "boc", "bank of canada", "canada", "oil"],
    "XAU": ["gold", "bullion", "safe haven", "safe-haven"],
    # cripto: o código do ativo + nome + temas que movem o mercado inteiro
    "BTC": ["bitcoin", "crypto", "etf", "sec", "stablecoin", "liquidation", "liquidations"],
    "ETH": ["ethereum", "ether", "crypto", "etf", "sec", "stablecoin"],
    "SOL": ["solana", "crypto"],
    "XRP": ["ripple", "crypto", "sec"],
    "DOGE": ["dogecoin", "crypto", "musk"],
    "BNB": ["binance", "crypto"],
    "USDT": ["tether", "stablecoin"],
    "USDC": ["circle", "stablecoin"],
}


@dataclass
class Headline:
    title: str
    source: str
    published: datetime | None


class NewsAgent:
    name = "news"

    def __init__(self, cfg: EngineConfig, fetch=None, clock=None):
        self.cfg = cfg
        self._fetch = fetch or _http_get
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._cache: tuple[float, list[Headline]] = (0.0, [])

    def headlines_for(self, symbol: str, limit: int = 12) -> list[Headline]:
        ccys = set(split_symbol(symbol))
        terms = [c.lower() for c in ccys]
        for c in ccys:
            terms += KEYWORDS.get(c, [])
        # palavra inteira: "boe" não casa com "Boeing", "rba" não casa com "Urban"
        pattern = re.compile(r"(?<![a-z0-9])(" + "|".join(re.escape(t.strip()) for t in terms) + r")(?![a-z0-9])")
        out = [h for h in self._all() if pattern.search(h.title.lower())]
        return out[:limit]

    def _all(self) -> list[Headline]:
        ts, cached = self._cache
        if time.time() - ts < 300:
            return cached
        items: list[Headline] = []
        cutoff = self._clock() - timedelta(hours=self.cfg.news_max_age_h)
        for url in self.cfg.news_rss:
            try:
                items += [h for h in _parse_feed(self._fetch(url), url)
                          if h.published is None or h.published >= cutoff]
            except Exception as exc:  # noqa: BLE001 — feed ruim não para o robô
                logger.warning("feed %s falhou: %s", url, exc)
        items.sort(key=lambda h: h.published or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
        self._cache = (time.time(), items)
        return items


def _http_get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "nexus-engine/2.0"})
    with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 — URL vem da config
        return resp.read(2_000_000)


def _parse_feed(raw: bytes, source: str) -> list[Headline]:
    root = ET.fromstring(raw)
    out = []
    for item in root.iter():
        tag = item.tag.rsplit("}", 1)[-1]
        if tag not in ("item", "entry"):
            continue
        title, published = None, None
        for child in item:
            ctag = child.tag.rsplit("}", 1)[-1]
            if ctag == "title" and child.text:
                title = " ".join(child.text.split())[:240]
            elif ctag in ("pubDate", "published", "updated") and child.text and published is None:
                published = _parse_date(child.text)
        if title:
            out.append(Headline(title=title, source=source, published=published))
    return out


def _parse_date(s: str) -> datetime | None:
    try:
        d = parsedate_to_datetime(s)
    except (TypeError, ValueError):
        try:
            d = datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
