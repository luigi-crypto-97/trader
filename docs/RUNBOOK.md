# Runbook operativo

## 1. Prerequisiti

- Python 3.12+ e [uv](https://docs.astral.sh/uv/).
- `uv sync --all-extras` (installa anche `ib_async` per IBKR).
- `.env` creato da `.env.example`; `config/restricted_list.txt` creato dall'esempio.
- `TRADER_SEC_USER_AGENT` con nome e contatto: la SEC lo richiede per l'accesso automatico
  (limite di 10 richieste/secondo; il client si ferma a 5).

## 2. Interactive Brokers (fase paper)

1. Conto IBKR Ireland, IBKR Pro con tariffa **Tiered**, tipo **cash**, azioni frazionarie attive,
   stato dati **non professional**, W-8BEN compilato. Conversione EUR→USD una tantum.
2. Installa **IB Gateway** (stabile) sulla macchina che esegue il sistema; accedi con
   l'utente **paper**.
3. In IB Gateway: *Configure → Settings → API*: abilita le API socket, porta **4002** (paper),
   accetta solo connessioni da 127.0.0.1, disattiva *Read-Only API* solo quando sei pronto a
   inviare ordini paper.
4. `.env`: `TRADER_BROKER=ibkr`, `TRADER_IBKR_PORT=4002`, `TRADER_IBKR_ACCOUNT=<DU...>`.
5. `uv run trader doctor` deve mostrare `ibkr_connection: ok`.
6. Dati di mercato: senza abbonamento usa `TRADER_IBKR_MARKET_DATA_TYPE=3` (ritardati). Con dati
   ritardati il controllo di freschezza (15 minuti) potrebbe respingere le entrate: è voluto.
7. IB Gateway richiede un nuovo login periodico con autenticazione a due fattori (indicativamente
   settimanale): pianificalo.

Il passaggio al conto reale cambia solo porta (4001) e account, dopo aver superato i criteri
della fase 3 in [ROADMAP.md](ROADMAP.md).

## 3. Telegram (approvazione da telefono)

1. Crea il bot con @BotFather e copia il token in `TRADER_TELEGRAM_BOT_TOKEN`.
2. Scrivi un messaggio al bot, poi ricava il tuo `chat_id` con
   `https://api.telegram.org/bot<TOKEN>/getUpdates` (campo `message.chat.id`) e impostalo in
   `TRADER_TELEGRAM_CHAT_ID`.
3. Comandi: `/status`, `/pending`, `/kill`. I pulsanti Approva/Rifiuta arrivano con ogni segnale.
   Il bot risponde solo alla tua chat.

## 4. Esecuzione continua

```bash
uv run trader run --interval 300
```

Ogni ciclo: comandi Telegram → acquisizione EDGAR (feed intraday + indice del giorno precedente
una volta al giorno) → generazione segnali → revisione e rischio → esecuzione degli approvati →
uscite → sincronizzazione dei fill. Su un server usa un servizio systemd con `Restart=on-failure`
e lo stesso utente che esegue IB Gateway.

## 5. Analisi LLM degli 8-K (facoltativa)

`.env`: `TRADER_LLM_ENABLED=true` e `ANTHROPIC_API_KEY`. Lo smistamento usa
`claude-haiku-5-5` sulle prime 20.000 battute; l'analisi completa usa `claude-opus-5-5` con
fallback lato server in caso di rifiuto. I filing oltre 400.000 battute vengono saltati e
registrati nell'audit, mai troncati. Ogni chiamata registra l'uso di token nell'audit.

## 6. Agenti Claude Code (lab)

Apri il repository con Claude Code: il server MCP `trader` (`.mcp.json`) e gli agenti in
`.claude/agents/` sono pronti. Esempi:

- "usa filings-analyst per esaminare gli 8-K di oggi e i cluster insider"
- "usa risk-guardian per rivedere le modifiche correnti"
- "usa ops-monitor per un controllo dello stato"

## 7. Emergenze

| Situazione | Azione |
|---|---|
| Comportamento anomalo | `/kill` da Telegram oppure `uv run trader kill on --reason "..."` |
| Posizione da chiudere a mano | Chiudila in IBKR; al ciclo successivo il piano di uscita viene rimosso |
| Audit non integro | `uv run trader audit verify` → fermati e indaga prima di riprendere |
| Riavvio | `uv run trader kill off --reason "..."` solo dopo aver capito la causa |

## 8. Ricerca (fase 2)

Prezzi storici da **Massive** (ex Polygon.io), piano gratuito: 5 richieste/minuto, circa 2 anni di
storico. La chiave va in `TRADER_MASSIVE_API_KEY` nel file `.env` ed è inviata come
`Authorization: Bearer`; in un ambiente cloud con proxy che inietta la chiave, lasciala vuota.

```bash
uv run trader data insider-history 2024q4 2025q1 2025q2 2025q3 2025q4 2026q1   # archivi SEC Form 4
uv run trader data prices 2024-12-02 2026-11-24                                  # prezzi giornalieri
uv run trader research insider 2024-12-02 2026-03-31 --split 2025-08-01          # studio + report
```

I dati di ricerca stanno in `var/research.sqlite` e `var/cache/` (esclusi da git); il report va in
`docs/research/`. Il protocollo (varianti, split, criterio di scelta) è fissato nel codice prima di
vedere i risultati: non aggiungere varianti dopo averli visti.

Opzioni dello studio: `--no-footnote-filters` riproduce i risultati anteriori al 30/11/2026, cioè
senza escludere gli acquisti P da piani per dipendenti, offerte dell'emittente e titoli esteri.
`--chosen C` fissa la variante per un periodo di verifica, senza nuova selezione. Per rieseguire
su dati già studiati usa sempre `--chosen C` e un `--out`/`--json-out` diverso: quelli predefiniti
sovrascrivono il report pubblicato `docs/research/fase2-insider.md`.

### Flag degli acquisti dalle note dei Form 4 (dal 30/11/2026)

Le righe salvate prima di questa versione hanno i flag a falso, quindi verrebbero ancora contate
nei cluster. Procedura dopo l'aggiornamento:

1. Al primo avvio il database aggiunge da solo le tre colonne nuove. Se nel log compare
   `schema migration failed`, l'avvio prosegue: uscite, approvazioni e kill switch funzionano, ma
   ingestione e segnale insider falliscono finché la migrazione non riesce. Indaga, per esempio un
   lock tenuto da un altro processo o i permessi su Postgres.
2. Rileggi i filing degli acquisti degli ultimi 30 giorni (un download per filing):

   ```bash
   uv run trader data reflag-insider --days 30
   ```

3. I segnali già in coda non vengono ritirati da soli. Elenca quelli `insider_cluster` in attesa,
   controlla le evidenze (per esempio TSM e WWB del 30/11/2026) e rifiuta quelli basati su acquisti
   ora esclusi:

   ```bash
   uv run trader signals list
   ```

   ```bash
   uv run trader reject <id> --note "acquisti da piano/IPO/titolo estero (note Form 4)"
   ```

Database di ricerca: **non cancellarlo**. Contiene i filing presi dal feed EDGAR con l'orario di
accettazione esatto, e gli archivi trimestrali li riporterebbero con l'orario di fine giornata.
I flag si aggiornano sul posto, in due passi:

```bash
uv run trader data insider-history 2024q4 2025q1 2025q2 2025q3 2025q4 2026q1 2026q2 2026q3 --refresh-flags
```

```bash
uv run trader data reflag-insider --research --days 240
```

- Il primo passo ricalcola i flag delle righe caricate dagli archivi, senza rete (gli archivi in
  `var/cache/form345/` sono già scaricati).
- Il secondo rilegge dal feed i filing degli acquisti P; scegli `--days` in modo da coprire il
  periodo del feed.

Lo studio avvisa se nel periodo restano acquisti senza flag. Dal 2026q2 la SEC pubblica gli
archivi in una cartella diversa, che il downloader prova da solo.

## 9. Fisco (bozza)

`uv run trader tax 2026` produce plusvalenze e minusvalenze in euro (cambio BCE del giorno,
costo medio ponderato, commissioni incluse) e una stima IVAFE con i periodi di detenzione per il
quadro RW. Da verificare con il commercialista. Non gestisce: riporto delle minusvalenze degli
anni precedenti, dividendi (quadro RM), operazioni societarie.
