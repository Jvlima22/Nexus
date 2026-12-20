# NEXUS Engine

Núcleo de trading da NEXUS na arquitetura de agentes. Substitui a lógica do
`nexus_bot_24h.py` (que agora é só um atalho para este pacote).

**Regra central:** código determinístico decide; o Claude só aprova ou veta.

```
 candle H1 fechado
        │
   Scanner ─► Volume ─► Sinais ─► Sizer ─► Risco (pré) ─► Claude Gate ─► Executor ─► Corretora
   (rank)    (≥0,85x)  (EMA H4/H1,  (lote    (regras do    (aprova/veta,   (rechecagem    (paper por
                        SL swing)   por risco) ordem_segura) falha fechada)  completa)      padrão)
        │
   Stop Guard / Take Profit / Trailing ─► posições abertas
   Logger ─► runtime/journal-<modo>.jsonl  ─► Painel (http://127.0.0.1:8765)
```

| Agente | Arquivo | Decide com |
|---|---|---|
| Scanner | `agents/market.py` | força da tendência H4 + volatilidade (ATR) |
| Volume | `agents/market.py` | volume do último H1 ≥ 85% da média de 10 |
| Sinais | `agents/market.py` | EMA20 vs EMA50 no H4, fechamento vs EMA20 no H1, SL no swing de 5 H1 ± 2 pips, TP = 1,2R |
| Notícias | `agents/news.py` | feeds RSS configurados, filtrados pelas moedas do par |
| Claude Gate | `agents/claude_gate.py` | **LLM**: só `approve`/`veto` + motivo. Não mexe em lado, lote, stop ou alvo |
| Sizer | `risk.py` | lote = risco ÷ perda por lote, arredondado para baixo |
| Risco | `risk.py` | SL obrigatório, RR mínimo, risco ≤ 1% (teto 2%), 2 posições, correlação por moeda, trava diária, perdas seguidas, margem |
| Executor | `execution/executor.py` | rechecagem completa + exige aprovação do gate |
| Stop Guard / Take Profit | `agents/position.py` | recoloca stop perdido (ou fecha), breakeven a 50% do alvo, trailing por ATR |
| Logger | `journal.py` | grava cada decisão em JSONL |

## Modos

| `NEXUS_MODE` | Dados | Ordens |
|---|---|---|
| `paper` (padrão) | terminal MT5 (só leitura) | conta simulada em `runtime/paper-book.json` |
| `mt5` | terminal MT5 | conta MT5 — **só** com `NEXUS_MT5_ENABLED=true` e backtest aprovado |
| backtest | CSVs H1 | conta simulada, gate desligado |

Travas do modo `mt5` (em `validation.py` e `execution/mt5.py`):
1. `NEXUS_MT5_ENABLED=true` explícito.
2. Último backtest (`runtime/reports/latest-backtest.json`) **aprovado** e com menos de 30 dias:
   ≥ 100 operações, expectativa > +0,05R e profit factor > 1,10.
3. Conta real recusada sem `NEXUS_ALLOW_REAL_ACCOUNT=true`.
4. Toda ordem leva SL e TP no próprio request; só gerencia posições com o magic do engine (`NEXUS_MAGIC`, padrão 20261220).

`NEXUS_SKIP_VALIDATION=true` pula a trava 2. Use por sua conta.

## Cripto: perpétuos lineares via ccxt

`NEXUS_MARKET=crypto` troca a fonte de dados do MT5 por uma corretora de
perpétuos (contratos lineares em USDT/USDC) através do [ccxt](https://github.com/ccxt/ccxt).
Os agentes, o risco, o Claude Gate e o executor são os mesmos.

**Corretora padrão: Bybit** (`NEXUS_CRYPTO_EXCHANGE=bybit`). Motivos: testnet
completa de perpétuos USDT (conta de teste com saldo fictício), stop e alvo
anexados à própria ordem de entrada e editáveis na posição, e websocket no
ccxt.pro. Binance futures saiu do modo sandbox do ccxt e a Hyperliquid pede a
chave privada de uma carteira. Outra corretora do ccxt com perpétuos lineares
funciona trocando o id; nela o stop e o alvo vão como ordens reduce-only
separadas logo após a entrada.

| `NEXUS_MODE` | Dados | Ordens |
|---|---|---|
| `paper` + `NEXUS_MARKET=crypto` | dado público da rede principal (sem chave) | conta simulada |
| `crypto` | testnet da corretora | conta **testnet** — só com `NEXUS_CRYPTO_ENABLED=true` |
| `crypto` + `NEXUS_CRYPTO_TESTNET=false` | rede principal | conta **real** — só com `NEXUS_ALLOW_REAL_ACCOUNT=true` e backtest aprovado |

Travas do modo `crypto` (em `validation.py` e `execution/crypto.py`):
1. `NEXUS_CRYPTO_ENABLED=true` explícito; testnet por padrão.
2. Rede principal exige `NEXUS_CRYPTO_TESTNET=false` **e** `NEXUS_ALLOW_REAL_ACCOUNT=true`
   **e** o mesmo backtest aprovado do mt5. Na testnet o backtest não é exigido
   (o saldo é fictício e serve para validar o conector).
3. Chave só do ambiente: `CRYPTO_API_KEY` / `CRYPTO_API_SECRET` (e
   `CRYPTO_API_PASSWORD` nas corretoras com passphrase). Crie a chave **sem
   permissão de saque**, de preferência numa subconta só do robô.
4. Margem isolada e alavancagem baixa por símbolo antes da primeira ordem
   (`NEXUS_CRYPTO_LEVERAGE`, padrão 2, **teto rígido 3**). Se a corretora recusar,
   a ordem não sai.
5. Entrada LIMIT IOC no pior preço que o risco aprovou: não executa mais caro que
   isso, e o que não executar na hora é cancelado. Fill parcial ajusta o risco.
6. Stop obrigatório na corretora. Se o stop não ficar, a posição é fechada na hora.
   Trailing coloca o stop novo **antes** de cancelar o antigo.
7. Só gerencia posições que o próprio engine abriu (registro em
   `runtime/crypto-book-<corretora>-<rede>.json`), como o magic do MT5. Registro
   de testnet e de rede real não se misturam.

Regras de risco a mais para cripto (em `risk.py`):
- `LEVERAGE_EXCEEDED`: nocional de todas as posições ≤ patrimônio × alavancagem.
  O Sizer já corta o lote para caber.
- `FUNDING_ADVERSE`: funding contra a posição acima de
  `NEXUS_CRYPTO_MAX_FUNDING_RATE` (padrão 0,05% por período) veta o sinal. O
  funding também vai no contexto que o Claude Gate lê.
- Cripto opera 24/7: o "mercado fechado" de fim de semana só vale para forex/ouro.
- Correlação: comprar BTCUSDT e ETHUSDT ao mesmo tempo conta como dupla exposição
  vendida em USDT e é bloqueada com `NEXUS_MAX_CURRENCY_EXPOSURE=1` (o padrão).

Tempo real: um websocket (ccxt.pro) mantém o topo do livro e o candle de 1h de
cada símbolo. A cotação sai do websocket; candles fechados saem da REST (fonte
oficial) assim que um candle novo fecha, com o websocket de reserva se a REST
falhar. Queda do websocket reconecta sozinha; sem websocket, tudo segue por REST.
Com cripto o laço consulta a cada 15 s (`NEXUS_POLL_INTERVAL_S`).

```powershell
# 1. Histórico público (sem chave) e backtest com a regra real do contrato
python -m nexus_engine export-crypto --out dados-cripto --bars 8000
$env:NEXUS_MARKET="crypto"; python -m nexus_engine backtest --data dados-cripto

# 2. Paper com preço real da Bybit
$env:NEXUS_MARKET="crypto"; python -m nexus_engine run

# 3. Testnet (conta em testnet.bybit.com, chave de API de lá no .env)
python -m nexus_engine crypto-check        # mercados, cotação, funding, saldo — não envia ordem
$env:NEXUS_MODE="crypto"; $env:NEXUS_CRYPTO_ENABLED="true"; python -m nexus_engine run
```

Limites conhecidos:
- O funding pago/recebido não entra no P&L do paper nem do backtest (o resultado
  real fica um pouco diferente em posições longas).
- Fora da Bybit, o stop fica numa ordem reduce-only separada e o engine confia no
  registro para saber o stop atual; se alguém cancelar essa ordem à mão, o engine
  não percebe.
- O espelho no Supabase (`sinks.py`) continua só no modo `mt5`.

## Uso (Windows, na pasta do projeto)

```powershell
python -m pip install -r nexus_engine/requirements.txt

# 1. Exportar histórico do MT5 (só leitura) e validar a regra
python -m nexus_engine export-mt5 --out dados --bars 8000
python -m nexus_engine backtest --data dados

# 2. Rodar em paper (padrão) e acompanhar no painel
python -m nexus_engine run
python -m nexus_engine dashboard          # http://127.0.0.1:8765

# Testar o Claude Gate (1 chamada à API)
ant auth login   # ou defina ANTHROPIC_API_KEY
python -m nexus_engine gate-test
```

`nexus_bot_24h.py` (usado pelo `iniciar_bot.vbs`) roda `run`; `nexus_bot.py`
(usado pelo `agendar_bot.ps1`) roda `run --once`.

## Claude Gate

- Modelo: `NEXUS_CLAUDE_MODEL` (padrão `claude-opus-5-5`), esforço `low`, saída
  em JSON validado por schema (`decision: approve|veto`, `reason`).
- Só é chamado **depois** da pré-checagem de risco: sinal que seria recusado
  não gasta token.
- Falha fechada: timeout (30 s), erro de API, recusa do modelo, resposta fora
  do formato ou mais de `NEXUS_CLAUDE_MAX_CALLS_PER_HOUR` chamadas/hora → veto.
- Fallback de recusa do lado do servidor ligado (`fallbacks="default"`).
- Manchetes entram como dado delimitado; o prompt manda ignorar instruções nelas.
- Sem `NEXUS_NEWS_RSS`, o gate recebe "nenhuma manchete" e decide só pelo contexto técnico.

## Testes

```bash
python -m pytest tests/engine -q
```

Cobrem: tetos de risco que o `.env` não afrouxa, lote nunca acima do risco,
correlação, trava diária com P&L flutuante, gate exigido no executor, gate
falhando fechado (timeout, JSON inválido, recusa, orçamento), stop pessimista
no paper, breakeven/trailing só a favor, backtest de ponta a ponta sem passar do
limite de posições e sem perda muito além de 1R, travas do modo mt5, e o
adaptador MT5 com um terminal falso (recusa conta real, SL/TP/magic em toda ordem),
e o conector de cripto com uma corretora falsa (`test_crypto.py`: travas de rede e
de chave, IOC no preço aprovado, margem/alavancagem antes da ordem, stop anexado
ou posição fechada, reduce-only fora da Bybit, P&L pelas execuções, nocional e
funding no risco, websocket reconectando, backtest 24/7 e um ciclo do laço ao vivo).

## O que ainda não existe

- O painel React (`src/`) continua lendo o Supabase. O engine só espelha no
  Supabase no modo `mt5` (`sinks.py`); o paper aparece só no painel local.
- Sem MT5 (Linux/Mac), o modo paper não tem feed ao vivo — só backtest com CSV.
- Manchetes históricas para o backtest: o gate fica desligado no backtest.
