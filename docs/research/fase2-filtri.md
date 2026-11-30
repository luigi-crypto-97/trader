# Fase 2: riproducibilità e verifica con il filtro sulle note (30/11/2026)

Report automatico della verifica: [fase2-insider-filtri.md](fase2-insider-filtri.md).

## 1. Lo studio originale si riproduce

Con i parametri fissati nel codice (`default_variants`, `phase2_limits`) lo studio del 25/11
ridà **identiche** tutte le statistiche per evento (4 varianti, in-sample e fuori campione, 5/20/60
sedute). Il portafoglio simulato differisce di poco: in-sample −16,02% invece di −15,97%, fuori
campione 121 operazioni invece di 120 (−11,24% invece di −11,15%). Il codice del portafoglio non è
cambiato nei punti che contano; nel frattempo è stato riscaricato l'elenco degli split di Massive
(da 3.349 a 3.377 voci), causa più probabile della differenza. Le conclusioni non cambiano.

## 2. Con il filtro sulle note la conclusione non cambia

Stesse varianti e stesso periodo, escludendo gli acquisti che le note descrivono come piani,
offerte o prezzi in altra valuta, e proponendo solo cluster freschi. Gli acquisti marcati nel
database di ricerca sono 4.430 su 44.183 (10%). È una verifica a posteriori: non sceglie nulla.

| Variante C contro SPY | Originale | Con filtro |
|---|---|---|
| Fuori campione, 20 sedute (media, t mensile) | +0,67%, 0,34 | +0,22%, −0,17 |
| Fuori campione, 60 sedute (media, t mensile) | −2,81%, −0,86 | −3,17%, −1,06 |
| Portafoglio 1.000 USD fuori campione | −11,15% (SPY +19,55%) | −12,46% (SPY +19,55%) |

## Cosa significa per il forward test

L'ipotesi in forward test (variante C, 60 sedute, stop al 25%, contro IWM) parte da un'evidenza
storica **sfavorevole** a 60 sedute contro SPY. Il confronto con IWM, che nel periodo ha reso meno
di SPY, è più equo per titoli piccoli, ma non c'è motivo di aspettarsi un esito positivo. Il forward
test serve a deciderlo con dati nuovi; se fallisce, il segnale si abbandona.
