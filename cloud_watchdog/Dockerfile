FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    WATCHDOG_STATE_PATH=/var/lib/cloud-watchdog/state.json

WORKDIR /app
COPY cloud_watchdog/requirements.txt /app/cloud_watchdog/requirements.txt
RUN pip install --no-cache-dir -r /app/cloud_watchdog/requirements.txt
COPY cloud_watchdog /app/cloud_watchdog
COPY telegram_bridge /app/telegram_bridge
RUN addgroup --system watchdog \
    && adduser --system --ingroup watchdog watchdog \
    && mkdir -p /var/lib/cloud-watchdog \
    && chown -R watchdog:watchdog /var/lib/cloud-watchdog
USER watchdog

VOLUME ["/var/lib/cloud-watchdog"]
ENTRYPOINT ["python", "-m", "cloud_watchdog.worker"]
