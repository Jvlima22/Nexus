---
tipo: ferramenta
categoria: biblioteca
status: ativa
tags:
  - ferramenta
criado: 2026-12-20
relacionado:
  - "[[NEXUS Engine]]"
  - "[[2026-12-20 Conector de perpetuos de cripto via ccxt]]"
---

# ccxt

## O que é
Biblioteca Python que fala com dezenas de corretoras de cripto pela mesma interface (REST e websocket via `ccxt.pro`).

## Para que uso
Conector de perpétuos do [[NEXUS Engine]] (`nexus_engine/execution/crypto.py` e `crypto_stream.py`): candles, cotação, funding, ordens e posições.

## Como acessar
- `pip install ccxt` (está em `nexus_engine/requirements.txt`)
- Auth: `CRYPTO_API_KEY` / `CRYPTO_API_SECRET` no `.env` (chave sem permissão de saque)

## Comandos / endpoints frequentes
```
python -m nexus_engine crypto-check
python -m nexus_engine export-crypto --out dados-cripto --bars 8000
```

## Pegadinhas
- Símbolo do engine é `BTCUSDT`; o ccxt usa `BTC/USDT:USDT`. A tradução sai dos mercados da corretora.
- `set_sandbox_mode(True)` = testnet. Paper usa dado público da rede principal (sem chave).
- Bybit: stop/alvo editados no endpoint de posição (trading-stop); outras corretoras usam ordens reduce-only.

## Alternativas consideradas
- pybit (só Bybit), SDK da Hyperliquid (chave de carteira). Ver a decisão.
