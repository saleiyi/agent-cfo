#!/usr/bin/env bash
set -euo pipefail

# Deploy & Register Agent CFO inside a Fly.io Sprites 2 Hardware-Isolated MicroVM
ORG="${FLY_ORG:-personal}"
SPRITE="${SPRITE_NAME:-agent-cfo}"

echo "[1/4] Building Next.js static dashboard..."
(cd frontend && npm run build)

echo "[2/4] Packaging application bundle..."
tar -czf /tmp/agent-cfo-bundle.tar.gz backend/app backend/box_vault backend/requirements.txt frontend/out

echo "[3/4] Uploading & installing inside Sprite '${SPRITE}'..."
fly sprites file push -o "${ORG}" -s "${SPRITE}" /tmp/agent-cfo-bundle.tar.gz /tmp/agent-cfo-bundle.tar.gz
fly sprites exec -o "${ORG}" -s "${SPRITE}" --timeout 5m -- sh -lc '
  mkdir -p /home/sprite/agent-cfo
  tar -xzf /tmp/agent-cfo-bundle.tar.gz -C /home/sprite/agent-cfo
  cd /home/sprite/agent-cfo/backend
  uv venv .venv --allow-existing || python3 -m venv .venv
  .venv/bin/pip install -q -r requirements.txt
  sprite-env services delete http >/dev/null 2>&1 || true
  sprite-env services create http \
    --cmd /home/sprite/agent-cfo/backend/.venv/bin/uvicorn \
    --args app.main:app,--app-dir,/home/sprite/agent-cfo/backend,--host,0.0.0.0,--port,8080 \
    --http-port 8080
'

echo "[4/4] Exposing public Sprite URL..."
fly sprites config update -o "${ORG}" "${SPRITE}" --url-auth public
fly sprites info -o "${ORG}" "${SPRITE}"
