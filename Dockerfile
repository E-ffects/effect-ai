FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Seoul

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY rma_agent rma_agent
COPY server server
COPY models models
# Customer text masking model (pinned revision, SHA-256 checked); the server never downloads at run time
RUN python -m rma_agent.privacy fetch

RUN useradd --system --uid 10001 --no-create-home app
USER 10001

EXPOSE 8080
CMD ["uvicorn", "server.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8080"]
