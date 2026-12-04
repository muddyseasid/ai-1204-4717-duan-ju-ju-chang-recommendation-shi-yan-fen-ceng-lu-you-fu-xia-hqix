FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    GATE_DB_PATH=/app/data/shortplay_gate.sqlite3 \
    GATE_PORT=8000

WORKDIR /app

COPY src ./src
COPY tests ./tests
COPY configs ./configs
COPY sample_data ./sample_data

RUN mkdir -p /app/data

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=3s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)"

CMD ["python3", "-m", "shortplay_ab_gate.server", "--host", "0.0.0.0", "--port", "8000"]
