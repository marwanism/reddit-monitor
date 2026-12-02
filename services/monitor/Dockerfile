# Monitor container: poller(s) for the sources declared by the
# implementation. No Discord client. Uses Postgres and per-source
# leases.
#
# Build context is the repository root.

FROM mcr.microsoft.com/playwright/python:v1.62.0-noble

USER root

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app

RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        xvfb \
        tini \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./requirements.txt
RUN python -m pip install --upgrade pip \
    && python -m pip install -r requirements.txt

COPY . .

RUN useradd --create-home --uid 10001 --shell /bin/bash app \
    && mkdir -p /app/logs /app/data \
    && chown -R app:app /app

USER app

ENV SERVICE_ROLE=monitor \
    HEALTH_PORT=8081 \
    HEALTH_HOST=0.0.0.0

EXPOSE 8081

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["xvfb-run", "--auto-servernum", "--server-args=-screen 0 1366x850x24", "python", "main.py"]