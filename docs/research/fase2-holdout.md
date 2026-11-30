# Fase 2 — Secondo periodo di verifica (giugno – novembre 2026)

Data: 25/11/2026 · Dati: `var/research/fase2-holdout.json` (non versionato)

Stesso protocollo dello studio principale, stesse quattro varianti, **nessuna nuova selezione**:
la variante C era stata scelta in precedenza sui dati in-sample. Segnali disponibili tra il
23/05/2026 e il 24/11/2026; i filing di questo periodo provengono dal feed EDGAR con l'orario di
accettazione esatto (entrata simulata fino a un giorno prima rispetto agli archivi trimestrali).
Le finestre a 20 e 60 sedute degli eventi più recenti non sono ancora osservabili.

## Extra-rendimento medio per evento rispetto a SPY

| Variante | Eventi | 5 sedute (media / mediana / % positivi) | 20 sedute | 60 sedute |
|---|---|---|---|---|
| A | 346 | −0,16% / −0,19% / 49% | −0,66% / +0,10% / 51% | −2,52% / −1,45% / 44% |
| B | 147 | −0,62% / −0,51% / 44% | −0,65% / −0,46% / 48% | +0,12% / −0,18% / 50% |
| **C (scelta)** | 200 | −0,26% / −0,56% / 46% | **−0,08% / +0,19% / 52%** | −0,83% / −0,10% / 49% |
| D | 210 | −0,52% / −0,20% / 49% | −0,59% / −0,79% / 48% | −1,29% / −1,49% / 48% |

Nessun t mensile supera 0,5 in valore assoluto a 20 o 60 sedute.

## Variante C: benchmark e portafoglio

| Verifica | Risultato |
|---|---|
| 20 sedute vs SPY | −0,08% medio, mediana +0,19% |
| 20 sedute vs IWM (esplorativo) | +1,10% medio, mediana +1,01% (nel periodo precedente: −1,25%) |
| Portafoglio 1.000 USD con costi | −16,3% contro SPY −4,2%; 75 operazioni, 28% positive, media −3,6% per operazione |

## Lettura

1. **Conferma l'esito negativo della fase 2.** Il segnale non mostra un vantaggio fuori campione
   in nessuno dei due periodi; il segno del risultato contro IWM cambia da un periodo all'altro,
   cioè è rumore.
2. **La gestione del portafoglio peggiora un segnale neutro.** A livello di evento il risultato è
   circa zero, ma il portafoglio perde: con uno stop al 10% su titoli piccoli e volatili, la
   maggior parte delle operazioni viene chiusa in perdita dal rumore di prezzo.

## Ipotesi dichiarata ora, non ancora verificata

Da testare solo su dati che arriveranno **dopo** oggi (25/11/2026), per non adattarla ai
risultati già visti: segnale C con orizzonte di 60 sedute, stop solo catastrofico (−25%) e
confronto con un benchmark di pari dimensione (IWM). Criterio: extra-rendimento medio positivo con
t mensile ≥ 2 dopo almeno 6 mesi di dati nuovi.

## Addendum 30/11/2026 — pulizia dei Form 4, dichiarata prima di rieseguire lo studio

Scritto **prima** di rieseguire lo studio sui dati passati e prima di qualunque rendimento dei
dati successivi al 25/11/2026 (la prima finestra a 60 sedute dei nuovi dati si chiude a febbraio
2027).

**Cosa cambia.** Il codice P del Form 4 è "open market or private purchase": comprende anche
acquisti che non sono acquisti discrezionali sul mercato del titolo quotato negli USA. Un giro
reale del 30/11/2026 ne ha mostrati due casi (TSM: acquisto di azioni ordinarie 2330.TW con prezzo
convertito da NT$, mentre 1 ADS = 5 azioni; WWB: fondi con un consigliere in CdA che comprano
nell'IPO). Da oggi il segnale esclude, in base alle note **collegate alla transazione** (non a
quelle sulle posizioni successive):

- acquisti tramite piani per dipendenti o compensi (ESPP, piani di incentivazione/LTI, 401(k),
  reinvestimento dei dividendi, compensi da consigliere in azioni);
- acquisti dall'emittente in un'offerta o con accordo negoziato (IPO, offerte sottoscritte o
  registrate, collocamenti privati, PIPE, offerte in opzione);
- titoli esteri: prezzo convertito da una valuta estera o linea del mercato domestico di un
  emittente estero. Dal 18/03/2026 anche amministratori e dirigenti degli emittenti esteri privati
  (FPI) depositano i Form 4 (Holding Foreign Insiders Accountable Act, in vigore dal 18/03/2026;
  fonte: pagina della Division of Corporation Finance della SEC sull'HFIA Act, regole finali
  Rel. 34-104903 del 27/02/2026). ~~Il filtro mantiene l'universo comparabile con quello dello
  studio~~: affermazione errata, vedi la rettifica qui sotto.

**Decisione sull'ipotesi dichiarata.** L'ipotesi resta identica: segnale C (2+ insider, almeno
500.000 USD, finestra di 30 giorni), 60 sedute, solo stop catastrofico −25%, confronto con IWM.
Il criterio è lo stesso: extra-rendimento medio positivo con t mensile ≥ 2 dopo almeno 6 mesi di
dati successivi al 25/11/2026. Si valuta sul segnale **con** i nuovi filtri, cioè la
definizione di produzione da oggi. Motivo: i filtri applicano la definizione già scritta nella
tesi del segnale ("acquisti discrezionali sul mercato aperto"). Nascono da difetti dei dati
osservati, non dai rendimenti, e nessun rendimento dei nuovi dati è stato ancora osservato.

**Rielaborazione dei dati passati.** Lo studio viene rieseguito sugli stessi dati con e senza
filtri (`--footnote-filters` / `--no-footnote-filters`) solo per misurare l'effetto della pulizia.
Qualunque sia il risultato, non cambia né l'ipotesi né il criterio. Non si scelgono varianti né
soglie su quei dati.

### Rettifica 30/11/2026, dopo le revisioni quant e rischio e prima di leggere il periodo di verifica

**Universo.** Il filtro sui titoli esteri è una scelta di definizione, non garantisce la
comparabilità. Il segnale conta gli acquisti P **non marcati dal classificatore congelato**, cioè
in pratica gli acquisti del titolo quotato negli USA in dollari, con le eccezioni note elencate più
sotto. Questo ha due effetti, dichiarati qui:

- dal 18/03/2026 entrano gli acquisti in USD di ADS fatti da insider di emittenti esteri (FPI).
  È un effetto della legge, non del filtro;
- escono gli acquisti su mercati esteri di emittenti USA quotati anche all'estero, che erano
  nell'universo dello studio. Prima del 18/03/2026 sono 64 acquisti P su 30.601 (14 emittenti, tra
  cui AMRZ su SIX, IAUX e CGC su TSX, LNW e RCEL su ASX, THRM e IMUX in euro, DIS con prezzo convertito da NZD). Il
  prezzo di alcuni non è nemmeno convertito in dollari (CGC: "Price is expressed in Canadian
  dollars"), quindi il loro controvalore in USD è sbagliato.

**Classificatore congelato.** Le regole sono in `src/trader/data/edgar/footnotes.py` al commit
`5d7e4eb`, sha256 `4008f3323cbaed3830d01bb21926fbc7dafa99bbd7f5b9db295136e912733814`. Sono state
scritte leggendo testi di note (2026q1, che cade nel periodo fuori campione dello studio) e le
formulazioni di prova del revisore, senza usare rendimenti.

- Prima delle correzioni chieste dalla revisione avevo già visto i risultati del periodo principale
  con la prima versione delle regole. Le correzioni riguardano solo la precisione delle formulazioni.
- Il periodo di verifica (giu–nov 2026) è letto solo con la versione congelata.
- Ogni modifica successiva alle regole va riportata come analisi di sensibilità, non sostituisce la
  versione congelata.

Precisione misurata su campioni casuali del 2026q3, controllati a mano:

| Flag | Campione | Esito |
|---|---|---|
| Offerte | 22/22 | Non acquisti sul mercato |
| Piani | 19/22 | Acquisti da piano; 3 ambigui |
| Esteri | 22/22 | Acquisti in valuta estera; 4 sono emittenti USA quotati anche all'estero |

**Altri parametri fissati ora:**

- il controllo di scostamento dal prezzo di chiusura (`max_price_deviation`) resta **spento**
  per l'ipotesi: il sistema di produzione non ha una fonte di prezzi storici;
- nel periodo di valutazione non devono esserci acquisti non classificati (righe con flag NULL).
  Se ce ne sono, prima si esegue il reflag;
- sul periodo di verifica si riportano C con e senza filtri. Il risultato principale è quello con
  i filtri.

**Dichiarazioni aggiunte prima di qualunque risultato dei nuovi dati** (dopo la seconda revisione
quant):

- **Fonte dei dati per la verifica futura:** il feed EDGAR con l'orario di accettazione esatto,
  come nel periodo di verifica pubblicato sopra. Universo: la mappa CIK → ticker NYSE/Nasdaq del
  giorno di acquisizione, come fa la produzione. Gli archivi trimestrali non si usano per la
  valutazione. La scelta conta: nella ricostruzione del 30/11 cambiare fonte ha spostato il
  periodo di verifica quanto i filtri (vedi [fase2-filtri-form4.md](fase2-filtri-form4.md)).
- **Titoli non ordinari:** gli acquisti di azioni privilegiate o di altre classi registrati sul
  simbolo delle ordinarie restano nella definizione (nessun filtro sul titolo). È una
  contaminazione nota. Un filtro sul titolo sarebbe una nuova ipotesi da dichiarare a parte.
- **Riproducibilità dei numeri pubblicati sopra (200 eventi C, −0,08%):** valgono sul database di
  ricerca originale, sulla macchina locale, che non è stato modificato. La ricostruzione dagli
  archivi nella sessione cloud usa fonti diverse e non li riproduce (238 eventi).
