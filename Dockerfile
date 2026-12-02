# Two targets from one base (docs/mlops.md):
#   server (default, the last stage): docker build .                 -> the AI server, unchanged
#   batch:                            docker build --target batch .   -> retrain / eval_gate / drift_report jobs
FROM python:3.12-slim AS base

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
ARG GIT_SHA=""
ENV GIT_SHA=${GIT_SHA}


# ---------- batch jobs: training dependencies + scripts and evaluation sets. Outputs go to --out-dir (mount a volume)
FROM base AS batch
COPY requirements-batch.txt .
RUN pip install -r requirements-batch.txt
COPY scripts scripts
COPY eval eval
USER 10001
CMD ["python", "scripts/eval_gate.py", "--help"]


# ---------- AI server (default target)
FROM base AS server
USER 10001
EXPOSE 8080
CMD ["uvicorn", "server.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8080"]
