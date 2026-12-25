FROM python:3.12-slim

LABEL org.opencontainers.image.title="Telegram Channel Mirror" \
      org.opencontainers.image.description="Self-hosted Telegram channel mirror & 24/7 live tracker with zero-.env RTL web dashboard, in-browser OTP/2FA login, channel creator, and native ZIP media extraction." \
      org.opencontainers.image.source="https://github.com/Amirwopi/telegram-channel-mirror" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    WEB_HOST=0.0.0.0 \
    WEB_PORT=8080

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 appgroup \
    && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin appuser

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY main.py .

RUN mkdir -p /app/data && chown -R appuser:appgroup /app

USER appuser

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.getenv(\"WEB_PORT\", \"8080\")}/health', timeout=3)" || exit 1

CMD ["python", "main.py"]
