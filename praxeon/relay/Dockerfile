# Imagen standalone endurecida del relay ciego autoalojado de PRAXEON (D8 · AR-08 · RM-003).
# Sin estado en disco, usuario sin privilegios y sin dependencias del runtime ni del LLM.
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PRAXEON_RELAY_HOST=0.0.0.0 \
    PRAXEON_RELAY_PORT=8765

RUN addgroup --system --gid 10001 relay \
    && adduser --system --uid 10001 --ingroup relay --no-create-home relay \
    && pip install --no-cache-dir "fastapi>=0.115.0" "uvicorn[standard]>=0.30.0" "websockets>=12.0"

WORKDIR /app
COPY praxeon/relay /app/praxeon/relay
RUN touch /app/praxeon/__init__.py && chown -R relay:relay /app

USER relay
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=3)" || exit 1

ENTRYPOINT ["python", "-m", "praxeon.relay"]
