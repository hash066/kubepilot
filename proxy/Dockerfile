# KubePilot keyless log-RCA proxy. Stateless — the same image runs on Nebius, AWS
# App Runner / ECS / Lambda (via an adapter), or any container host.
FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .

# 12-factor: everything is configured by env at runtime (see proxy/README.md).
#   LLM_API_KEY (required), LLM_BASE_URL, LLM_MODEL, RATE_PER_MIN, DAILY_CAP
ENV PORT=8080
EXPOSE 8080
CMD ["sh", "-c", "uvicorn app:app --host 0.0.0.0 --port ${PORT} --workers ${WORKERS:-2}"]
