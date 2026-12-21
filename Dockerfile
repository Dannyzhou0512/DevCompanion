FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN addgroup --system devcompanion \
    && adduser --system --ingroup devcompanion --home /app devcompanion

COPY requirements.txt /app/requirements.txt
COPY server/requirements.txt /app/server/requirements.txt

RUN python -m pip install --no-cache-dir --upgrade pip \
    && python -m pip install --no-cache-dir -r /app/requirements.txt -r /app/server/requirements.txt

COPY --chown=devcompanion:devcompanion server /app/server

USER devcompanion

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=5 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=5)"]

CMD ["sh", "-c", "python -m server.init_db && exec uvicorn server.main:app --host 0.0.0.0 --port 8000"]
