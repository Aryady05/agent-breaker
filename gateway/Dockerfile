FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN pip install --no-cache-dir fastapi uvicorn httpx pydantic pyyaml pytest

COPY gateway/ ./gateway/
COPY simulator/ ./simulator/
COPY .env.example ./.env.example

RUN mkdir -p /app/data /app/traces

EXPOSE 8000

CMD ["uvicorn", "gateway.main:app", "--host", "0.0.0.0", "--port", "8000"]
