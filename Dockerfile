FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Keep dependency installation cached when application code changes.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN mkdir -p /app/data

RUN adduser --disabled-password --gecos "" botuser \
    && chown -R botuser:botuser /app/data
USER botuser

HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD python -c "import os, time; d = '/app/data'; p = os.path.join(d, '.heartbeat'); assert os.path.isdir(d) and os.access(d, os.R_OK | os.W_OK) and os.path.isfile(p) and (time.time() - os.path.getmtime(p)) < 60, 'unhealthy'"

CMD ["python", "main.py"]
