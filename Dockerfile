# Multi-stage Dockerfile (compatible with both Fly.io Sprites custom images & Fly Machines)
FROM node:22-alpine AS frontend-builder
WORKDIR /app/frontend
COPY frontend/package.json ./
RUN npm install --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim
WORKDIR /srv/agent-cfo
COPY backend/requirements.txt ./backend/requirements.txt
RUN pip install --no-cache-dir -r backend/requirements.txt
COPY backend/ ./backend/
COPY --from=frontend-builder /app/frontend/out ./frontend/out

ENV PORT=8080
ENV AGENT_CFO_DATA_DIR=/srv/agent-cfo/backend/data
ENV AGENT_CFO_BOX_VAULT=/srv/agent-cfo/backend/box_vault
EXPOSE 8080

CMD ["uvicorn", "app.main:app", "--app-dir", "/srv/agent-cfo/backend", "--host", "0.0.0.0", "--port", "8080"]
