# Fase 2 — Effetto dei filtri sulle note dei Form 4

Data: 30/11/2026 · Classificatore congelato: commit `5d7e4eb` (vedi
[addendum in fase2-holdout.md](fase2-holdout.md#addendum-30112026--pulizia-dei-form-4-dichiarata-prima-di-rieseguire-lo-studio))
· Dati: `var/research/` (non versionati)

## Esito

**I risultati non cambiano nella sostanza.** Escludere gli acquisti P da piani per dipendenti,
offerte dell'emittente e titoli esteri toglie il 4–8% degli eventi. Nessuna variante, in nessun
periodo, arriva vicino a un t mensile di 2. La variante C resta la scelta in campione con e senza
filtri. La conclusione negativa della fase 2 resta valida. L'ipotesi dichiarata il 25/11/2026 non
cambia e si valuta solo sui dati futuri.

## Cosa cambia nel segnale

Il codice P del Form 4 ("open market or private purchase") comprende anche acquisti che non sono
acquisti discrezionali sul mercato del titolo quotato negli USA. Ora sono esclusi per
impostazione predefinita, in base alle note collegate alla transazione:

| Flag | Esempi di note | Acquisti P marcati (ott 2024 – nov 2026) |
|---|---|---|
| Piani per dipendenti/compensi | ESPP, DRIP, 401(k), compensi da consigliere in azioni | 1.299 su 43.799 |
| Offerte o accordi negoziati | IPO, offerta sottoscritta, collocamento privato, PIPE, SPA | 1.234 |
| Titoli esteri | prezzo in o convertito da valuta estera, linea domestica (2330.TW) | 450 |

Le note sulle posizioni dopo la transazione non contano. Per esempio "Includes 981 shares
acquired through the dividend reinvestment plan" riguarda altre azioni e non deve escludere un
acquisto vero.

## Dati

- **Ricostruzione del 30/11/2026:**
  - 8 archivi trimestrali SEC (2024q4–2026q3, 339.549 Form 4);
  - feed EDGAR dall'1/10 al 24/11/2026 (circa 48.000 filing; 1 non disponibile presso la SEC, 404);
  - prezzi Massive non rettificati dal 2/12/2024 al 24/11/2026.
- **Dove sono i nuovi archivi:** dal 2026q2 la SEC li pubblica in una cartella diversa. Prima il
  downloader li considerava "non ancora pubblicati".
- **Verifica di riproducibilità, periodo principale:** senza filtri il risultato coincide con il
  [report pubblicato](fase2-insider.md):
  - eventi entro ±2 per variante;
  - C fuori campione a 20 sedute: +0,66% (t 0,32) contro +0,67% (t 0,34).

  Il portafoglio da 1.000 USD fuori campione differisce: −6,5% contro −11,2%. Motivo: aprile e
  maggio 2026 ora vengono dagli archivi (disponibilità a fine giornata), non dal feed, e il
  portafoglio dipende dall'ordine delle operazioni.
- **Periodo di verifica non confrontabile con quello pubblicato:** senza filtri C ha 238 eventi
  contro i 200 di [fase2-holdout.md](fase2-holdout.md). Motivo: giugno–settembre ora vengono dagli
  archivi, che includono tutti i filing con un simbolo, invece che dal feed, che usa solo la
  mappa NYSE/Nasdaq del giorno. Il confronto valido è quindi **con e senza filtri sugli stessi
  dati**.

## Risultati: extra-rendimento medio per evento contro SPY

Variante C fissata in anticipo (`--chosen C`). Ogni cella: senza filtri → con filtri.

### Periodo principale, in campione (dic 2024 – lug 2025, con embargo)

| Variante | Eventi | 20 sedute: media (t mensile) | 60 sedute: media (t mensile) |
|---|---|---|---|
| A | 368 → 351 | −1,79% (−1,62) → −1,77% (−1,28) | −1,82% (−1,59) → −1,53% (−1,17) |
| B | 178 → 166 | −1,64% (−1,95) → −1,87% (−1,74) | −1,61% (−1,04) → −1,47% (−0,68) |
| **C** | 198 → 190 | −1,37% (0,35) → −1,46% (0,56) | −1,71% (0,06) → −1,40% (0,20) |
| D | 229 → 219 | −2,42% (−2,19) → −2,31% (−1,96) | −3,96% (−1,94) → −3,65% (−1,87) |

La media mensile in campione a 20 sedute, cioè la regola di scelta, resta massima per C:
+0,50% senza filtri, +1,15% con filtri.

### Periodo principale, fuori campione (ago 2025 – mag 2026)

| Variante | Eventi | 20 sedute: media (t mensile) | 60 sedute: media (t mensile) |
|---|---|---|---|
| A | 570 → 545 | +1,62% (1,29) → +1,65% (1,35) | −0,82% (−0,43) → −0,56% (−0,27) |
| B | 284 → 260 | +1,37% (1,07) → +1,34% (1,03) | −0,76% (0,07) → +0,12% (0,60) |
| **C** | 310 → 293 | +0,66% (0,32) → +0,71% (0,32) | −2,82% (−0,88) → −2,65% (−0,79) |
| D | 373 → 361 | +1,70% (1,81) → +1,57% (1,78) | −0,06% (0,14) → −0,14% (0,26) |

Portafoglio da 1.000 USD (C, con costi): da −6,50% (118 operazioni) a −7,47% (114 operazioni).
SPY nello stesso periodo: +19,55%.

### Periodo di verifica (giu – nov 2026)

| Variante | Eventi | 20 sedute: media (t mensile) | 60 sedute: media (t mensile) |
|---|---|---|---|
| A | 411 → 393 | +0,52% (−0,12) → +0,95% (−0,02) | +0,14% (0,29) → +0,63% (0,28) |
| B | 197 → 186 | +1,30% (0,09) → +1,64% (0,08) | +2,00% (0,50) → +2,61% (0,43) |
| **C** | 238 → 228 | +0,47% (−0,09) → +1,06% (0,13) | +1,40% (0,67) → +1,89% (0,73) |
| D | 262 → 252 | +1,04% (0,10) → +1,14% (0,10) | +2,26% (−0,07) → +2,56% (−0,08) |

Portafoglio da 1.000 USD (C, con costi): da −16,41% (75 operazioni) a −17,05% (78 operazioni).
SPY nello stesso periodo: −4,24%. Le finestre a 60 sedute degli eventi da settembre non sono
ancora osservabili.

Nel periodo di verifica C a 20 sedute passa da +0,47% a +1,06%, ma il t mensile è 0,13: è rumore.
Non è un motivo per cambiare qualcosa.

## Cosa tolgono i filtri (variante C)

- **Periodo principale: 28 eventi tolti:**
  - 18 offerte (per esempio MSTR, ZBIO, KYMR, PVLA);
  - 6 titoli esteri (AMRZ ×3, LNW ×2, TSM del 6/4/2026);
  - 3 piani (HTGC ×2, SPG);
  - 1 per effetto di calendario.

  Tre eventi rientrano pochi giorni dopo (AMRZ ×2, ZBIO), perché il cluster resta con gli altri
  acquirenti.
- **Periodo di verifica: 10 eventi tolti:**
  - 5 offerte (BCBP, BLSM, BRVE, QTTB, SCTX);
  - 4 titoli esteri (AMRZ, BABA, NYAX, TSM del 24/7/2026);
  - 1 piano (SPG).
- **Effetto sull'universo, dichiarato nella rettifica dell'addendum:** il filtro estero toglie
  anche acquisti di emittenti USA quotati all'estero (AMRZ su SIX, LNW su ASX), che erano
  nell'universo dello studio.

### I due casi del 30/11/2026, sui dati al 24/11/2026

- **WWB:** l'acquisto dei fondi OrbiMed nell'IPO è marcato come offerta. Il cluster sparisce.
- **TSM:**
  - l'acquisto del 20/11 di Lu Lee-Chung (coniuge, azioni 2330.TW, prezzo convertito da NT$) è
    marcato come titolo estero ed escluso;
  - TSM resta comunque un cluster, ma per un motivo diverso: due consiglieri hanno comprato ADS in
    USD (Splinter, 5/11, 300.000 USD; Burns, 17/11, 500.000 USD);
  - sono acquisti veri del titolo quotato negli USA, quindi il cluster è corretto.
- **Nota sulle ESPP/LTI di TSM:** le note citate nel giro del 30/11 sono collegate alle posizioni
  ("By ESPP Trust", "By LTI Trust"), non agli acquisti P. Non bastavano a escludere il caso; lo
  esclude il filtro sui titoli esteri.

## Controllo esplorativo sul prezzo (non usato nel segnale)

Tra gli eventi C rimasti dopo i filtri, alcuni hanno almeno un acquisto con prezzo lontano più del
25% dalla chiusura del giorno: 9 nel periodo principale e 8 nel periodo di verifica.

| Caso | Probabile causa |
|---|---|
| BRBR | Prezzo 1.300 volte la chiusura: errore nel dato |
| MSTR, HBAN, TCBI | Probabilmente azioni privilegiate registrate sul simbolo delle ordinarie |
| ASR | ADS senza nota di cambio |
| LILA | Da verificare |

Il controllo `max_price_deviation` esiste già nel codice ma è spento: in produzione manca una
fonte di prezzi storici. Usarlo nel segnale sarebbe una nuova ipotesi, da dichiarare prima di
guardare i dati.

## Limiti

- Il classificatore usa espressioni regolari. La precisione misurata su campioni del 2026q3 è
  riportata nell'addendum. Le note ambigue esistono, per esempio i piani di acquisto per il
  management eseguiti sul mercato.
- Gli archivi SEC arrotondano gli importi e non hanno la colonna delle note sul codice della
  transazione né il simbolo estero. Per questo i filing del feed (XML) sono classificati con un
  po' più di informazione di quelli degli archivi.
- Il periodo di verifica ricostruito usa fonti diverse da quello pubblicato (vedi "Dati").

## Riproduzione

```bash
uv run trader data insider-history 2024q4 2025q1 2025q2 2025q3 2025q4 2026q1 2026q2 2026q3
```

```bash
uv run trader data prices 2024-12-02 2026-11-24
```

```bash
uv run trader research insider 2024-12-02 2026-05-22 --split 2025-08-01 --chosen C --out var/research/main_on.md --json-out var/research/main_on.json
```

```bash
uv run trader research insider 2024-12-02 2026-05-22 --split 2025-08-01 --chosen C --no-footnote-filters --out var/research/main_off.md --json-out var/research/main_off.json
```

```bash
uv run trader research insider 2026-05-23 2026-11-24 --split 2026-05-23 --chosen C --out var/research/hold_on.md --json-out var/research/hold_on.json
```

```bash
uv run trader research insider 2026-05-23 2026-11-24 --split 2026-05-23 --chosen C --no-footnote-filters --out var/research/hold_off.md --json-out var/research/hold_off.json
```

Il feed dall'1/10 al 24/11/2026 è stato caricato con `EdgarIngestor.ingest_day` (solo Form 4) nel
database di ricerca.
