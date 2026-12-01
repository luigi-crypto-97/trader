#!/usr/bin/env bash
# Configurazione guidata: chiede credenziali e chiavi, scrive .env (permessi 600) e avvia il sistema
# con Docker (IB Gateway paper + trader). Si può rilanciare: i valori già presenti vengono proposti.
# Requisiti: Docker con il plugin compose, curl. Su Windows usare WSL2.
set -euo pipefail

cd "$(dirname "$0")/.."
ENV_FILE=".env"

say() { printf '\n%s\n' "$*"; }
die() { printf '\nERRORE: %s\n' "$*" >&2; exit 1; }

command -v docker >/dev/null || die "Docker non trovato: installa Docker Desktop (Mac/Windows) o Docker Engine (Linux)."
docker compose version >/dev/null 2>&1 || die "Manca il plugin 'docker compose'."
docker info >/dev/null 2>&1 || die "Docker non è avviato: apri Docker Desktop (Mac: open -a Docker), aspetta che sia pronto e rilancia."
command -v curl >/dev/null || die "curl non trovato."

tg() {  # tg METHOD: risposta JSON di Telegram. Il token passa a curl da stdin (-K -), mai negli argomenti.
    printf 'url = "https://api.telegram.org/bot%s/%s"\n' "$TRADER_TELEGRAM_BOT_TOKEN" "$1" \
        | curl -sS --max-time 15 -K - 2>/dev/null || true
}

current() {  # valore già presente in .env (senza apici)
    [ -f "$ENV_FILE" ] || return 0
    { grep -E "^$1=" "$ENV_FILE" || true; } | tail -1 | cut -d= -f2- | sed -e "s/^'//" -e "s/'$//"
}

ask() {  # ask VAR "domanda" [secret] [optional]
    local var="$1" question="$2" secret="${3:-}" optional="${4:-}" old value question_shown
    old="$(current "$var")"
    while true; do
        if [ -n "$old" ]; then
            if [ "$secret" = "secret" ]; then question_shown="$question [invio = mantieni quello attuale]"; else question_shown="$question [$old]"; fi
        else
            question_shown="$question"
        fi
        if [ "$secret" = "secret" ]; then
            read -r -s -p "$question_shown: " value; echo
        else
            read -r -p "$question_shown: " value
        fi
        value="${value:-$old}"
        if [ -z "$value" ] && [ "$optional" != "optional" ]; then echo "  Valore obbligatorio."; continue; fi
        case "$value" in *"'"*) echo "  Il valore non può contenere apici singoli ('): inseriscilo a mano in .env."; continue;; esac
        printf -v "$var" '%s' "$value"
        return 0
    done
}

say "== Interactive Brokers (conto PAPER) =="
echo "Username e password del conto paper: Client Portal > Settings > Paper Trading Account."
ask TWS_USERID "Username paper IBKR"
ask TWS_PASSWORD "Password paper IBKR" secret

say "== SEC EDGAR =="
echo "La SEC chiede di identificarsi con nome e un indirizzo email (es. 'Mario Rossi mario@esempio.it')."
ask TRADER_SEC_USER_AGENT "Nome ed email per la SEC"

say "== Telegram (approvazione degli ordini dal telefono) =="
echo "Su Telegram apri @BotFather, invia /newbot, scegli un nome: ti risponde con un token del tipo"
echo "123456789:AAHxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx. Se l'hai perso: @BotFather > /mybots > il tuo bot > API Token."
old_token="$(current TRADER_TELEGRAM_BOT_TOKEN)"
bot=""
for attempt in 1 2 3; do
    if [ -n "$old_token" ] && [ "$attempt" = 1 ]; then
        read -r -s -p "Token del bot (non viene mostrato) [invio = mantieni quello attuale]: " value; echo
        value="${value:-$old_token}"
    else
        read -r -s -p "Token del bot (incollalo e premi invio; non viene mostrato): " value; echo
    fi
    TRADER_TELEGRAM_BOT_TOKEN="$(printf '%s' "$value" | tr -d '[:space:]')"
    if ! printf '%s' "$TRADER_TELEGRAM_BOT_TOKEN" | grep -Eq '^[0-9]{5,}:[A-Za-z0-9_-]{30,}$'; then
        echo "  Non è un token valido (${#TRADER_TELEGRAM_BOT_TOKEN} caratteri letti): deve essere numeri, due punti e"
        echo "  circa 35 caratteri. Copia solo il token dal messaggio di BotFather, senza altro testo."
        continue
    fi
    me="$(tg getMe)"
    if printf '%s' "$me" | grep -q '"ok":true'; then
        bot="$(printf '%s' "$me" | grep -o '"username":"[^"]*"' | head -1 | cut -d'"' -f4)"
        echo "  Token valido: bot @${bot}"
        break
    fi
    why="$(printf '%s' "$me" | grep -o '"description":"[^"]*"' | cut -d'"' -f4)"
    echo "  Telegram rifiuta il token (${why:-nessuna risposta}). Se l'hai rigenerato, vale solo l'ultimo:"
    echo "  @BotFather > /mybots > il tuo bot > API Token."
done
[ -n "$bot" ] || die "Token Telegram non valido dopo 3 tentativi: ricopialo da @BotFather e rilancia lo script."

if [ "$TRADER_TELEGRAM_BOT_TOKEN" != "$old_token" ]; then
    TRADER_TELEGRAM_CHAT_ID=""  # new bot: find the chat again
else
    TRADER_TELEGRAM_CHAT_ID="$(current TRADER_TELEGRAM_CHAT_ID)"
fi
if [ -z "$TRADER_TELEGRAM_CHAT_ID" ]; then
    echo "Ora apri https://t.me/${bot} su Telegram, premi Avvia (o invia /start). Hai 2 minuti."
    for _ in $(seq 1 40); do
        resp="$(tg getUpdates)"
        if ! printf '%s' "$resp" | grep -q '"ok":true'; then
            why="$(printf '%s' "$resp" | grep -o '"description":"[^"]*"' | cut -d'"' -f4)"
            die "Telegram non risponde come previsto (${why:-nessuna risposta}). Rilancia lo script."
        fi
        id="$(printf '%s' "$resp" | grep -o '"chat":{"id":[0-9]*' | head -1 | grep -o '[0-9]*$' || true)"
        name="$(printf '%s' "$resp" | grep -o '"first_name":"[^"]*"' | head -1 | cut -d'"' -f4 || true)"
        if [ -n "$id" ]; then
            read -r -p "Messaggio ricevuto da '${name:-?}' (chat $id). È la tua chat? [s/N] " ok
            case "${ok:-N}" in
                [sSyY]*) ;;
                *) die "Chat non confermata: nessun altro deve scrivere al bot. Rilancia lo script.";;
            esac
            TRADER_TELEGRAM_CHAT_ID="$id"
            break
        fi
        sleep 3
    done
    [ -n "$TRADER_TELEGRAM_CHAT_ID" ] || die "Nessun messaggio ricevuto da @${bot}: invia /start al bot e rilancia lo script."
    echo "Chat privata confermata: $TRADER_TELEGRAM_CHAT_ID"
fi

say "== Prezzi storici (Massive, per il forward test) =="
echo "Chiave gratuita su massive.com (Dashboard > API Keys). Invio per saltare."
ask TRADER_MASSIVE_API_KEY "Chiave API Massive" secret optional

say "== Analisi degli 8-K con Claude (facoltativa) =="
echo "Chiave API Anthropic (console.anthropic.com). Invio per lasciarla disattivata."
ask ANTHROPIC_API_KEY "Chiave API Anthropic" secret optional
TRADER_LLM_ENABLED=false
[ -n "$ANTHROPIC_API_KEY" ] && TRADER_LLM_ENABLED=true

say "== Accesso remoto alla schermata di IB Gateway (facoltativo) =="
ask VNC_SERVER_PASSWORD "Password VNC (invio per non attivarlo)" secret optional

umask 077
cat > "$ENV_FILE" <<EOF
# Creato da scripts/setup.sh il $(date '+%Y-%m-%d %H:%M'). Contiene segreti: non condividerlo.
TWS_USERID='${TWS_USERID}'
TWS_PASSWORD='${TWS_PASSWORD}'
TRADING_MODE=paper
TRADER_IBKR_PORT=4004
TRADER_IBKR_MARKET_DATA_TYPE=1
TRADER_SEC_USER_AGENT='${TRADER_SEC_USER_AGENT}'
TRADER_TELEGRAM_BOT_TOKEN='${TRADER_TELEGRAM_BOT_TOKEN}'
TRADER_TELEGRAM_CHAT_ID=${TRADER_TELEGRAM_CHAT_ID}
TRADER_MASSIVE_API_KEY='${TRADER_MASSIVE_API_KEY}'
ANTHROPIC_API_KEY='${ANTHROPIC_API_KEY}'
TRADER_LLM_ENABLED=${TRADER_LLM_ENABLED}
VNC_SERVER_PASSWORD='${VNC_SERVER_PASSWORD}'
TRADER_UID=$(id -u)
TRADER_GID=$(id -g)
EOF
chmod 600 "$ENV_FILE"
mkdir -p var
[ -f config/restricted_list.txt ] || : > config/restricted_list.txt
echo "Configurazione salvata in $ENV_FILE (leggibile solo da te)."

say "== Avvio =="
read -r -p "Avvio ora IB Gateway e il sistema? [S/n] " go
case "${go:-S}" in
    [nN]*) echo "Quando vuoi: docker compose up -d --build"; exit 0;;
esac
docker compose up -d --build
echo "Attendo il login di IB Gateway (fino a 2 minuti)..."
for _ in $(seq 1 24); do
    if docker compose run --rm --no-deps trader doctor 2>/dev/null | grep -q '"ibkr_connection": "ok'; then break; fi
    sleep 5
done
docker compose run --rm --no-deps trader doctor || true
say "Fatto. Log in tempo reale: docker compose logs -f trader"
