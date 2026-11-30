# Roadmap e criteri di passaggio

| Fase | Stato | Contenuto | Criterio per passare alla successiva |
|---|---|---|---|
| 0. Decisioni | fatto | Conto proprio, USA, $1.000, conto personale IT, approvazione umana | — |
| 1. Piattaforma dati | fatto | EDGAR point-in-time, cambi BCE, database, audit | Ingestione giornaliera senza errori (verificata: 10.558 Form 4 in 30 giorni, 0 errori) |
| 2. Ricerca | **fatto, esito negativo** | Studio point-in-time del segnale insider ([conclusioni](research/fase2-conclusioni.md)) | **Non soddisfatto**: nessun extra-rendimento robusto fuori campione con la regola originale |
| 3. Paper trading + forward test | **pronta da avviare** | Sistema completo su IBKR paper (Docker, Telegram), ipotesi del 25/11/2026 misurata solo su dati nuovi | Forward test `passed` (media mensile > 0, t ≥ 2, almeno 6 mesi) **e** almeno 3 mesi di paper senza incidenti operativi |
| 4. Live ridotto | da fare | $1.000 reali, approvazione umana di ogni entrata | Slippage reale vicino alla stima; nessuna violazione di regole |
| 5. Automazione | da fare | `approval_mode=auto` con opt-in esplicito | Decisione presa per iscritto |

La fase 3 non mette a rischio denaro: serve a verificare il sistema end-to-end sul conto paper e a
raccogliere il campione del forward test. Se il forward test fallisce, il segnale si abbandona
anche se il sistema funziona.

## Fatto il 30/11/2026

- Filtro sulle note dei Form 4: esclusi acquisti tramite piani (ESPP, reinvestimento dividendi,
  10b5-1 dichiarato in nota), in IPO/collocamento e con prezzi convertiti da altre valute.
- Freschezza (al massimo una seduta chiusa dall'ultimo filing del cluster) e pausa di 30 giorni
  per titolo, come nello studio.
- Parametri del segnale in `config/signals.yaml` (ipotesi dichiarata), orizzonte in sedute.
- Tetto di capitale (`capital_cap`) per operare sul conto paper come sul conto reale.
- Quotazioni ritardate riconosciute: niente entrate su prezzi vecchi di 15 minuti.
- Recupero automatico dei 35 giorni di Form 4 dopo un'installazione nuova o un fermo.
- Docker (IB Gateway + sistema), configurazione guidata, `doctor` esteso, `research forward`.

## Prima del denaro reale (fase 4)

1. **Stop lato broker**: oggi stop e uscite a scadenza sono gestiti dal software durante la
   sessione. Aggiungere ordini stop GTC presso IBKR, così la protezione vale anche se il processo è
   fermo. Gli stop GTC richiedono di salvare il `tif` di ogni ordine ed escluderli dalla chiusura
   d'ufficio degli ordini sconosciuti al broker (revisione del `risk-guardian`).
2. **Verifica dell'adapter IBKR sul conto paper**: saldo regolato, frazionarie, commissioni
   effettive, mappatura degli stati d'ordine (si fa durante la fase 3, con gli estratti conto).
3. **Riporto delle minusvalenze** e dividendi nel registro fiscale.

## Limiti noti (dichiarati, non nascosti)

- Il backtester non modella il regolamento T+1; il calendario NYSE non conosce in anticipo le
  chiusure straordinarie (vanno aggiunte quando annunciate).
- La conviction del segnale insider è una funzione euristica e va calibrata nel backtest.
- Il costo commissionale è una stima della tariffa Tiered: va confrontato con gli estratti paper.
- Il feed intraday EDGAR restituisce gli ultimi 100 filing per tipo a ogni ciclo; i filing persi
  nei picchi arrivano dall'indice del giorno dopo, ancora in tempo per l'apertura.
- Con `capital_cap`, drawdown e perdita giornaliera sono misurati sull'equity del conto: sul conto
  paper da 1.000.000 USD non scattano. Sul conto reale da 1.000 USD coincidono.
- Il segnale LLM è valido in backtest solo su periodi successivi al cutoff del modello.
- La password del conto IBKR è passata al container di IB Gateway come variabile d'ambiente
  (dal file `.env` con permessi 600); il container del sistema non la riceve. Chi ha accesso a
  Docker su quella macchina può leggerla: usare una macchina dedicata.
- Lo studio di fase 2 resta riproducibile con i parametri originali; `trader research insider
  --filtered` ripete la stessa griglia con filtro sulle note e freschezza (solo verifica).
