FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    CONFIG_PATH=/config/config.yaml \
    STATE_PATH=/data/state.db \
    HOST=0.0.0.0 \
    PORT=8095 \
    LOG_LEVEL=INFO \
    TZ=UTC

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid 10001 --home-dir /app --shell /usr/sbin/nologin appuser \
    && mkdir -p /app /config /data \
    && chown -R 10001:10001 /app /config /data

WORKDIR /app

COPY pyproject.toml LICENSE README.md ./
COPY src ./src

RUN pip install --no-cache-dir .

USER 10001:10001

EXPOSE 8095

HEALTHCHECK --interval=60s --timeout=10s --start-period=15s --retries=3 \
    CMD ["immich-smart-albums", "--healthcheck", "--healthcheck-http"]

ENTRYPOINT ["immich-smart-albums"]
CMD ["--serve"]
