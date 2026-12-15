# One image for every service; SERVICE_ROLE (set per Cloud Run service) picks
# orchestrator / data-steward / forecaster / stock-planner / cost / mcp.
# Build context = repo root:   docker build -f deploy/Dockerfile .
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8080 \
    GOOGLE_GENAI_USE_VERTEXAI=TRUE \
    GOOGLE_CLOUD_PROJECT=qi-ai-sbx \
    GOOGLE_CLOUD_LOCATION=us-central1 \
    GEMINI_PROJECT=qi-ai-sbx \
    GEMINI_LOCATION=us-central1 \
    ADK_MODEL=gemini-2.5-flash \
    A2A_HOST=127.0.0.1 \
    RUN_STORE=/tmp/sop_runs

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY agents /app/agents
COPY engine /app/engine
COPY mcp_server /app/mcp_server
COPY shared /app/shared
COPY ui /app/ui
COPY serve.py /app/serve.py
COPY data/input /app/data/input
COPY data/reference /app/data/reference

EXPOSE 8080
CMD ["python", "serve.py"]
