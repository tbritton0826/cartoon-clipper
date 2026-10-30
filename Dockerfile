FROM python:3.12-slim-bookworm

ARG APP_VERSION=dev

LABEL org.opencontainers.image.title="Cartoon Clipper" \
      org.opencontainers.image.description="Validated vertical cartoon clipping with optional Facebook Reels publishing" \
      org.opencontainers.image.version="$APP_VERSION" \
      org.opencontainers.image.source="https://github.com/tbritton0826/cartoon-clipper" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CARTOON_CLIPPER_BASE=/data \
    CARTOON_CLIPPER_SCRIPTS=/app/Scripts \
    PORT=1124

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg tini \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY UI /app/UI
COPY Scripts /app/Scripts
COPY VERSION /app/VERSION

RUN chmod +x /app/Scripts/*.sh

VOLUME ["/data"]
EXPOSE 1124

HEALTHCHECK --interval=30s --timeout=5s --start-period=45s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:1124/api/health', timeout=3)" || exit 1

ENTRYPOINT ["/usr/bin/tini", "--", "/app/Scripts/docker-entrypoint.sh"]
