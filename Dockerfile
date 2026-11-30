# Immagine del sistema trader (CLI `trader`). IB Gateway gira in un container separato
# (docker-compose.yml). Dati e configurazione restano sull'host: ./var e ./config.
FROM python:3.12-slim-bookworm

RUN pip install --no-cache-dir uv==0.11.32

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Dipendenze prima del codice, così la cache dei layer sopravvive alle modifiche al sorgente.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --extra ibkr --no-install-project

COPY src ./src
RUN uv sync --frozen --no-dev --extra ibkr \
    && mkdir -p /app/var /app/config \
    && chown 1000:1000 /app/var

ENV PATH="/app/.venv/bin:$PATH"

# Il processo gira con l'utente indicato da docker-compose (lo stesso dell'host, per i file in ./var).
USER 1000:1000
ENTRYPOINT ["trader"]
CMD ["run"]
