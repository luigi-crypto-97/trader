# Architettura

## Principio guida

**L'LLM propone, il codice deterministico decide, l'umano approva.** Nessun modello linguistico
e nessun agente ha accesso a strumenti che inviano ordini.

## Componenti

```
            SEC EDGAR (Form 4, 8-K)              ECB (cambi)
                    |                                 |
            data/edgar (client, parser, ingest)   data/fx
                    |                                 |
                 database (SQLite / Postgres) <-------+
                    |
   +----------------+-----------------+
   |                |                 |
signals/insider  signals/llm      mcp_server (agenti: propose_signal)
   |                |                 |
   +-------> pipeline (PROPOSED) <----+
                    |
        risk/sizing + risk/engine (puri, deterministici)
                    |
        approval (CLI / Telegram)  <-- umano
                    |
        broker (simulato | IBKR)  --> fill --> piani di uscita
                    |
        audit (catena di hash)   tax/ledger (RT, IVAFE)
```

## Scelte principali

| Tema | Scelta | Motivo |
|---|---|---|
| Orizzonte | Swing (giorni-settimane) | Sulla latenza non si compete; l'LLM serve per la profondità di lettura |
| Dati | EDGAR con timestamp di accettazione | Point-in-time: nessuna informazione dal futuro |
| Segnale base | Cluster di acquisti discrezionali di insider | Anomalia documentata, spiegabile, nessun costo LLM |
| Segnale LLM | Smistamento con Haiku 5.5, analisi con Opus 5.5 | Costo basso sul volume, qualità sull'analisi |
| Output LLM | JSON vincolato da schema + citazioni verificate alla lettera | Niente testo libero eseguito, niente allucinazioni non rilevate |
| Rischio | Motore puro, ogni controllo riportato | Testabile, spiegabile, non aggirabile da prompt |
| Esecuzione | Solo ordini limite in entrata; ciò che si approva è ciò che si invia | Nessuna sorpresa di prezzo o quantità |
| Conto | Cash, solo long, solo contante regolato | Nessuna leva; niente good-faith violation |
| Broker | Interfaccia unica; simulatore e IBKR | Cambiare broker non tocca strategia e rischio |
| Persistenza | SQLAlchemy (SQLite di default) | Zero infrastruttura per partire; Postgres quando serve |
| Audit | Catena SHA-256 | Ogni modifica a posteriori è rilevabile |

## Qualità del segnale insider

Non ogni acquisto con codice "P" è una scelta discrezionale sul mercato. Il parser legge le note a
piè di pagina **di ciascuna transazione** (non quelle sulle partecipazioni dopo l'operazione) e
le classifica:

| Nota | Esempi reali | Effetto |
|---|---|---|
| Piano | ESPP, reinvestimento dei dividendi, 401(k), piani di incentivo, piano 10b5-1 dichiarato solo in nota | Esclusa dal cluster |
| Offerta | IPO, offerta sottoscritta, collocamento privato | Esclusa |
| Prezzo convertito | prezzo tradotto da TWD, EUR, ARS (emittenti esteri, che dal 2026 depositano i Form 4) | Esclusa |

Le stesse regole valgono per i dati del feed e per gli archivi trimestrali (colonne `*_FN`), così
ricerca e produzione restano identiche. Un acquisto le cui note non sono state lette non è
considerato pulito: resta fuori dal cluster finché `trader ingest refresh-flags` non lo classifica. Sui 30 giorni fino al 30/11/2026 il filtro ha marcato 277
acquisti su 2.520.

Un cluster viene proposto solo se è **fresco**: il suo filing qualificante più recente ha al
massimo una seduta NYSE chiusa. È ciò che fa lo studio (valutazione ogni giorno alla chiusura,
entrata all'apertura successiva); senza questa regola la prima esecuzione dopo un fermo
proporrebbe cluster vecchi di settimane. Un titolo già proposto non torna per 30 giorni.

## Capitale e dati di mercato

- `capital_cap` (1.000 USD) limita il capitale su cui si calcolano dimensione, peso della posizione
  ed esposizione: il conto paper IBKR, che parte da 1.000.000 USD, opera come il conto reale
  previsto. Drawdown e perdita giornaliera restano misurati sull'equity del conto.
- Le quotazioni IBKR ritardate (senza abbonamento in tempo reale) sono marcate come tali e datate
  15 minuti indietro: il controllo `realtime_quote` blocca le entrate invece di operare su prezzi
  vecchi. Le uscite restano sempre consentite: con dati non freschi o ritardati partono a mercato.
  Eccezione per la sola fase paper: con `TRADER_PAPER_ACCEPT_DELAYED_DATA` e un conto paper
  (codice `DU…`) le entrate accettano quotazioni ritardate fino a 15 minuti oltre il limite di
  freschezza; su qualunque altro conto l'impostazione è ignorata. Il volume medio, se IBKR non
  fornisce lo storico, viene dai prezzi giornalieri Massive aggiornati dal ciclo.
- Dopo un'installazione nuova o un fermo, il ciclo recupera un giorno di Form 4 per volta (fino a
  35 giorni) come ultima fase, senza mai ritardare ordini e uscite.

## Esecuzione

`docker-compose.yml` avvia due container: IB Gateway (immagine gnzsnz con login automatico,
versione e digest fissati) e `trader run`. L'API di IB Gateway è raggiungibile solo dentro la
rete Docker; le credenziali IBKR non entrano nel container del sistema; i dati restano in `./var`.

## Controlli del motore di rischio

Entrate (tutti obbligatori): kill switch spento · equity positiva · drawdown massimo (oltre la
soglia attiva il kill switch) · perdita giornaliera · restricted list · whitelist · ordini/giorno ·
solo ordini limite · passo di quantità · quotazione disponibile, recente e in tempo reale · quotazione a due lati ·
spread massimo · prezzo minimo · deviazione del limite dal prezzo di riferimento · controvalore
minimo · incidenza commissioni · contante regolato · peso massimo della posizione · esposizione
lorda (peso ed esposizione misurati su min(equity, capital_cap)) · numero di posizioni · liquidità
(quota del controvalore medio giornaliero).

Uscite: quantità non superiore a quella detenuta (niente scoperto) e controllo del prezzo limite
solo se esiste una quotazione recente. Le uscite non vengono mai bloccate da kill switch, limiti di
perdita o restricted list.

## Sicurezza del lab con agenti

- Server MCP senza connessione al broker e senza strumenti d'ordine; unica scrittura:
  `propose_signal` (accoda e basta).
- La restricted list (elenco personale) non è esposta via MCP, log o git; `.claude/settings.json`
  ne nega la lettura agli agenti.
- Il testo dei filing è trattato come dato non affidabile (prompt injection) in tutti i prompt.
- Dal telefono (Telegram) si può fermare il sistema (`/kill`) ma non riavviarlo: la riattivazione
  avviene solo da CLI. `/kill` viene applicato prima di ogni altro comando e di ogni scadenza; solo
  il titolare della chat configurata è autorizzato.
- Il registro di audit non è esposto agli agenti (né via MCP né in lettura su `var/`): via MCP
  arriva solo l'esito della verifica di integrità.

### Rischi residui accettati (restricted list)

Gli agenti vedono dati pubblici grezzi (Form 4, 8-K) e la coda dei segnali. Un agente che li
incrociasse deliberatamente potrebbe dedurre con buona probabilità che un titolo è nella
restricted list:

- ricalcolando un cluster di acquisti insider dai dati grezzi e notando che non compare in coda;
- proponendo un titolo mai proposto prima e osservando che non viene accodato (al massimo 20
  proposte al giorno);
- notando che un segnale già in coda sparisce quando il titolo viene aggiunto alla lista.

Chiudere questi canali richiederebbe di nascondere agli agenti la coda o i dati di mercato, cioè
il loro lavoro. Poiché la lista è personale e la sua riservatezza è di livello basso, il rischio è
accettato e dichiarato. Se servisse una riservatezza forte, la soluzione è non usare gli agenti
MCP con una restricted list attiva.

### Tempi del ciclo

Ordine: comandi Telegram → ciclo di trading (sincronizzazione, stop-loss e uscite a scadenza,
ordini approvati) → acquisizione EDGAR e analisi LLM.

| Fase | Limite |
|---|---|
| `/kill` | applicato per primo, prima di ogni altro comando e di ogni scadenza |
| Comandi Telegram prima del trading | 30 s, più al massimo un comando già avviato (chiamate Telegram da 5 s; dopo la scadenza si invia solo l'esito) |
| Inizio della fase di trading | entro circa 45-50 s dall'inizio del ciclo |
| Acquisizione EDGAR e LLM | si fermano 10 s prima del ciclo successivo; il lavoro rimasto riprende al ciclo dopo |
| Controlli Telegram tra un ciclo e l'altro | solo se mancano almeno 20 s al ciclo successivo; la pausa non supera mai l'ora del ciclo |

Intervallo minimo: 60 s. I timeout HTTP valgono per fase di rete: connessione al massimo 5 s, poi
lettura limitata al tempo rimasto. Con una rete anomala (connessione lenta seguita da lettura
lenta) acquisizione e LLM possono sforare la propria scadenza fino a circa 5 s oltre il margine di
10 s. Restano fuori da questi limiti l'I/O del broker durante il ciclo di trading, le notifiche
Telegram inviate durante il ciclo (fill, uscite, kill switch: fino a circa 10 s ciascuna) e la
risoluzione DNS.

Nota operativa: un `/kill` arrivato a scadenza già passata viene riapplicato al controllo
successivo finché Telegram non lo conferma; se nel frattempo il kill switch è stato spento da CLI,
si riaccende (scelta prudente: spegnilo di nuovo dopo qualche secondo).
