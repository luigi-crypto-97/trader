# Fase 2 — Studio sugli acquisti in cluster degli insider

Periodo segnali: 2024-12-02 → 2026-05-22 · split in-sample/out-of-sample: 2025-08-01 · benchmark: SPY
Filtri: prezzo ≥ 5 USD, controvalore medio 20 sedute ≥ 1000000 USD, un evento per titolo ogni 30 giorni.
Regola di selezione (fissata prima dei risultati): max in-sample month-clustered mean excess return at 20 sessions.
**Variante scelta: C**

## Extra-rendimento medio per evento rispetto a SPY

| Variante | Campione | Eventi | 5 sedute (media / mediana / % positivi / t mensile) | 20 sedute (media / mediana / % positivi / t mensile) | 60 sedute (media / mediana / % positivi / t mensile) |
|---|---|---|---|---|---|
| A | IS | 303 | -0.50% / -0.37% / 47% / -0.66 | -1.62% / -2.16% / 41% / -1.21 | -2.02% / -4.56% / 39% / -1.83 |
| A | OOS | 489 | +0.78% / +0.58% / 56% / 1.96 | +1.75% / +0.39% / 52% / 1.36 | -0.42% / -2.85% / 43% / -0.11 |
| B | IS | 155 | -0.30% / -0.45% / 44% / -0.37 | -1.47% / -2.03% / 41% / -1.31 | -1.18% / -4.45% / 39% / -0.62 |
| B | OOS | 246 | +0.97% / +0.62% / 57% / 1.91 | +1.24% / -0.52% / 48% / 0.93 | -0.22% / -2.10% / 46% / 0.62 |
| C | IS | 176 | -0.09% / -0.33% / 47% / 0.36 | -1.25% / -2.07% / 42% / 0.39 | -2.19% / -5.14% / 33% / -0.23 |
| C | OOS | 268 | +0.35% / +0.35% / 53% / 1.01 | +0.22% / -0.41% / 47% / -0.17 | -3.17% / -5.89% / 38% / -1.06 |
| D | IS | 202 | -1.05% / -0.86% / 39% / -1.77 | -1.95% / -2.01% / 41% / -2.20 | -3.16% / -5.21% / 36% / -1.43 |
| D | OOS | 331 | +0.82% / +0.58% / 56% / 2.73 | +1.75% / +0.69% / 52% / 1.54 | -0.13% / -2.27% / 45% / 0.46 |

Varianti:
- **A**: 2+ insider, totale >= 100k USD (parametri di produzione) (segnali grezzi 1879, scartati {'illiquid': 169, 'no_price_at_entry': 32, 'below_min_price': 4})
- **B**: 3+ insider, totale >= 100k USD (segnali grezzi 959, scartati {'illiquid': 87, 'no_price_at_entry': 16, 'below_min_price': 1})
- **C**: 2+ insider, totale >= 500k USD (segnali grezzi 994, scartati {'illiquid': 77, 'no_price_at_entry': 13, 'below_min_price': 2})
- **D**: 2+ insider, totale >= 100k USD, almeno un CEO/CFO/Presidente/Chair (segnali grezzi 1239, scartati {'illiquid': 111, 'no_price_at_entry': 17, 'below_min_price': 3})

## Portafoglio simulato da 1.000 USD (variante C, stesso dimensionamento e motore di rischio della produzione, limiti di rischio della fase 2)

| Campione | Operazioni | Rendimento | SPY | Differenza | Max drawdown | Sharpe | % positive |
|---|---|---|---|---|---|---|---|
| IS | 47 | -17.86% | +9.02% | -26.87% | -18.73% | -2.29 | 23% |
| OOS | 116 | -12.46% | +19.55% | -32.01% | -15.26% | -1.01 | 37% |

## Lettura

Out-of-sample l'extra-rendimento a 20 sedute è positivo (+0.22%) ma non statisticamente robusto (t mensile -0.17): indizio, non prova.

Limiti dichiarati:

- costi e slippage sono inclusi solo nel portafoglio simulato, non nello studio per evento;
- prezzi non rettificati con split applicati alla data di esecuzione (nessun look-ahead sui filtri di prezzo); dividendi esclusi sia per i titoli sia per SPY;
- per i filing degli archivi trimestrali SEC la disponibilità è fissata alle 23:59 ET della data di deposito (prudenziale: entrata al massimo un giorno dopo il reale); dai filing acquisiti dal feed EDGAR si usa l'orario di accettazione esatto;
- in-sample con embargo: un evento conta a un orizzonte solo se l'uscita cade prima dello split;
- un cambio di ticker durante la detenzione chiude la finestra all'ultima chiusura disponibile;
- finestra di circa 2 anni; il t mensile tratta i mesi come indipendenti.
