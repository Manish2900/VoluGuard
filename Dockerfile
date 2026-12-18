FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src/ ./src/
COPY rules.json disk_usage.csv ./

RUN pip install --no-cache-dir -e ".[api]"

EXPOSE 8000

CMD ["voluguard", "serve", "--db", "/data/voluguard.db", "--rules", "/app/rules.json", "--host", "0.0.0.0", "--port", "8000", "--collect-interval", "3600", "--collect-path", "/"]
