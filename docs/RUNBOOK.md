# Runbook operativo

Stato attuale: **fase 3 (paper trading)**. Il sistema gira su un conto paper IBKR, propone gli
ordini su Telegram e invia solo quelli che approvi. Intanto raccoglie il forward test
dell'ipotesi dichiarata il 25/11/2026: nessun denaro reale finché il criterio non è superato
(vedi [ROADMAP.md](ROADMAP.md)).

## 1. Cosa devi fare tu (una volta sola)

Sono i passaggi che richiedono i tuoi dati, i tuoi account o una tua decisione. Tutto il resto è
automatico.

| # | Passaggio | Dove | Tempo |
|---|---|---|---|
| 1 | Scegliere il computer sempre acceso che esegue il sistema (consigliato un piccolo server Linux; va bene anche un Mac o un PC con Docker) e installare **Docker** | — | 15 min |
| 2 | Aprire il **conto paper** IBKR e annotare username e password del paper | Client Portal → Settings → Paper Trading Account | 5 min |
| 3 | Reimpostare il saldo paper a **1.000 USD** (consigliato: il dimensionamento usa comunque al massimo 1.000 USD grazie a `capital_cap`, ma drawdown e perdita giornaliera si misurano sul saldo del conto) | Client Portal → Settings → Paper Trading Account Reset | 2 min |
| 4 | **Solo per il denaro reale**: dati USA in tempo reale (stato non professional; *US Securities Snapshot and Futures Value Bundle (NP,L1)* + *US Equity and Options Add-On Streaming Bundle (NP)*, circa 15 USD/mese). Sul conto paper non servono: il sistema usa i dati ritardati gratuiti | Client Portal → Settings → Market Data Subscriptions | 10 min |
| 5 | Creare il **bot Telegram** con @BotFather (comando `/newbot`) e copiare il token | Telegram | 3 min |
| 6 | Creare la chiave gratuita **Massive** (prezzi per il forward test) | massive.com → Dashboard → API Keys | 3 min |
| 7 | Eseguire la configurazione guidata e rispondere alle domande | `./scripts/setup.sh` | 5 min |

Sul conto paper il sistema accetta le quotazioni ritardate di 15 minuti (gratuite) e calcola il
volume medio dai prezzi Massive: gli ordini paper li simula IBKR con i suoi prezzi. Sul conto reale
le quotazioni ritardate sono sempre rifiutate per le entrate: lì il punto 4 è obbligatorio.

Facoltativo: chiave API Anthropic per l'analisi degli 8-K con Claude (lo script la chiede).

## 2. Installazione

```bash
git clone -b feat/foundation https://github.com/luigi-crypto-97/trader.git && cd trader
```

```bash
./scripts/setup.sh
```

Lo script chiede le credenziali, ricava da solo l'id della chat Telegram (basta inviare `/start`
al bot), scrive `.env` con permessi 600, avvia i due container e mostra la diagnostica.
Risultato atteso in `doctor`: `ibkr_connection: ok`, `market_data: ok`, `telegram: ok`.

Su Windows esegui lo script dentro WSL2. Se IBKR chiede la conferma a due fattori, approvala
dall'app IBKR Mobile: IB Gateway la richiede al login e, per il conto reale, circa una volta a
settimana.

## 2b. Conto paper in EUR e senza abbonamento dati

Il conto paper di IBKR Ireland è in EUR e non permette la conversione in USD; senza abbonamento
le quotazioni sono ritardate di 15 minuti. Solo sulle sessioni in cui tutti i conti sono paper
(codice `DU…`) il sistema:

- valuta la liquidità in EUR in dollari al cambio BCE del giorno (ultimo cambio in cache se la BCE
  non risponde);
- accetta per le entrate le quotazioni ritardate (`TRADER_PAPER_ACCEPT_DELAYED_DATA`, attivo di
  default in docker-compose);
- calcola il volume medio dai prezzi Massive se IBKR non fornisce lo storico.

Sul conto reale nulla di questo si attiva: servono dollari veri e dati in tempo reale. Se IBKR
rifiuta un acquisto in USD sul paper in EUR, lo ricevi su Telegram ("NON accettato") e il segnale
risulta fallito.

## 3. Uso quotidiano

Il sistema gira da solo (`docker compose` lo riavvia anche dopo un riavvio del computer). Ogni
5 minuti: comandi Telegram → filing SEC (feed intraday e indice del giorno precedente) →
segnali → dimensionamento e rischio → ordini approvati → uscite → fill.

Su Telegram ricevi ogni segnale con titolo, quantità, prezzo limite, stop, tesi e link ai
filing, con i pulsanti **Approva** e **Rifiuta**. La richiesta scade dopo 4 ore. Comandi:
`/status`, `/pending`, `/kill`.

Comandi utili (dalla cartella del progetto):

| Cosa | Comando |
|---|---|
| Log in tempo reale | `docker compose logs -f trader` |
| Diagnostica | `docker compose run --rm --no-deps trader doctor` |
| Stato del conto | `docker compose run --rm --no-deps trader status` |
| Segnali in attesa | `docker compose run --rm --no-deps trader signals list --status PENDING_APPROVAL` |
| Fermare / riavviare | `docker compose stop` / `docker compose up -d` |
| Aggiornare il codice | `git pull && docker compose up -d --build` |
| Dopo una modifica a `config/` (rischio, segnali, restricted list) | `docker compose restart trader`: la configurazione si legge solo all'avvio |

## 4. Forward test (una volta al mese)

```bash
docker compose run --rm --no-deps trader research forward
```

Aggiorna i prezzi, misura l'extra-rendimento a 60 sedute contro IWM dei segnali proposti dal
sistema, mostra il report e lo salva in `var/research/forward-insider.md`. Esiti: `pending` (meno di 6 mesi di eventi
completi), `passed` o `failed`. Il criterio non va cambiato.

## 5. Emergenze

| Situazione | Azione |
|---|---|
| Comportamento anomalo | `/kill` da Telegram oppure `docker compose run --rm --no-deps trader kill on --reason "..."` |
| Posizione da chiudere a mano | Chiudila in IBKR; al ciclo successivo il piano di uscita viene rimosso |
| Audit non integro | `trader audit verify` → fermati e indaga prima di riprendere |
| Ripartenza | `trader kill off --reason "..."` solo dopo aver capito la causa (solo da terminale) |
| IB Gateway non si collega | `docker compose logs ib-gateway`; con `VNC_SERVER_PASSWORD` impostata puoi vedere la sua schermata con un client VNC su `127.0.0.1:5900` |

## 6. Configurazione

- `config/risk.yaml`: limiti del motore di rischio (tetto di capitale 1.000 USD, rischio per
  operazione 2%, peso massimo 12%, perdita giornaliera 3%, drawdown 15% con kill switch).
- `config/signals.yaml`: parametri del segnale insider (ipotesi del 25/11/2026). Ogni modifica
  va fatta prima di guardare i dati su cui verrà valutata.
- `config/restricted_list.txt`: titoli che non vuoi mai trattare (privato, escluso da git).
- `.env`: segreti, creato da `scripts/setup.sh`.

## 7. Analisi LLM degli 8-K (facoltativa)

Con `ANTHROPIC_API_KEY` impostata lo script attiva `TRADER_LLM_ENABLED=true`. Lo smistamento usa
`claude-haiku-5-5` sulle prime 20.000 battute; l'analisi completa usa `claude-opus-5-5` con
fallback lato server in caso di rifiuto. I filing oltre 400.000 battute vengono saltati e
registrati nell'audit, mai troncati. Ogni chiamata registra l'uso di token nell'audit. Il segnale
LLM non è stato validato: valutalo come un'idea, non come una raccomandazione.

## 8. Agenti Claude Code (lab)

Apri il repository con Claude Code: il server MCP `trader` (`.mcp.json`) e gli agenti in
`.claude/agents/` sono pronti. Esempi:

- "usa filings-analyst per esaminare gli 8-K di oggi e i cluster insider"
- "usa risk-guardian per rivedere le modifiche correnti"
- "usa ops-monitor per un controllo dello stato"

## 9. Sviluppo e ricerca senza Docker

Python 3.12+ e [uv](https://docs.astral.sh/uv/): `uv sync --all-extras`, poi `uv run trader ...`.
`TRADER_SEC_USER_AGENT` con nome e contatto è obbligatorio (la SEC limita a 10 richieste al
secondo; il client si ferma a 5, 8 per i comandi di massa).

```bash
uv run trader data insider-history 2024q4 2025q1 2025q2 2025q3 2025q4 2026q1   # archivi SEC Form 4
uv run trader data insider-flags 2024q4 2025q1 2025q2 2025q3 2025q4 2026q1     # note sugli acquisti
uv run trader ingest refresh-flags --research --days 0                         # note per i dati del feed
uv run trader data prices 2024-12-02 2026-11-24                                # prezzi giornalieri
uv run trader research insider 2024-12-02 2026-05-22 --split 2025-08-01        # studio + report
```

Prezzi da **Massive** (ex Polygon.io), piano gratuito: 5 richieste al minuto, circa 2 anni di
storico, chiave in `TRADER_MASSIVE_API_KEY`. I dati di ricerca stanno in `var/` (escluso da git).

## 10. Fisco (bozza)

`trader tax 2026` produce plusvalenze e minusvalenze in euro (cambio BCE del giorno, costo medio
ponderato, commissioni incluse) e una stima IVAFE con i periodi di detenzione per il quadro RW.
Da verificare con il commercialista. Non gestisce: riporto delle minusvalenze degli anni
precedenti, dividendi (quadro RM), operazioni societarie.
