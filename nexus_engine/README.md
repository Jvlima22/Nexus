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
adaptador MT5 com um terminal falso (recusa conta real, SL/TP/magic em toda ordem).

## O que ainda não existe

- O painel React (`src/`) continua lendo o Supabase. O engine só espelha no
  Supabase no modo `mt5` (`sinks.py`); o paper aparece só no painel local.
- Sem MT5 (Linux/Mac), o modo paper não tem feed ao vivo — só backtest com CSV.
- Manchetes históricas para o backtest: o gate fica desligado no backtest.
