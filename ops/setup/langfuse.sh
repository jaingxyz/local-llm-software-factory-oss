#!/bin/bash
# setup-langfuse.sh - idempotent self-hosted Langfuse for the local software factory (macOS, colima).
# Reproduces: colima VM -> ~/langfuse (official docker-compose) -> random secrets in ~/langfuse/.env
# -> loopback-only port override -> headless init (org/project software-factory/user/API keys)
# -> health wait -> ~/.hermes/secrets/langfuse.env + langfuse-login.txt -> brew services autostart.
# Safe to re-run: never regenerates existing secrets, never prints secret values, never deletes anything.
set -euo pipefail
export PATH="/opt/homebrew/bin:$HOME/.local/bin:$PATH"
# Python/Git resolution: ops/lib/toolchain.sh (FACTORY_PYTHON, GARVIS_VENV_PYTHON, FACTORY_GIT).
_d="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for _c in "$_d/../lib/toolchain.sh" "$_d/lib/toolchain.sh" "$_d/../ops/lib/toolchain.sh" \
  "${HOME:-}/.hermes/lib/toolchain.sh" "${HOME:-}/code/local-llm-software-factory/ops/lib/toolchain.sh"; do
  [ -f "$_c" ] && . "$_c" && break
done
unset _d _c
if [ -z "${_FACTORY_TOOLCHAIN_LOADED:-}" ]; then
  echo "$0: toolchain.sh not found" >&2
  exit 1
fi
factory_install_git || true
umask 077

LF_DIR=${LF_DIR:-$HOME/langfuse}
SECRETS_DIR=${SECRETS_DIR:-$HOME/.hermes/secrets}
LF_EMAIL=${LF_EMAIL:-admin@local.factory}
LF_USER_NAME=${LF_USER_NAME:-Factory Admin}
LF_PROJECT=${LF_PROJECT:-software-factory}
COLIMA_ARGS=${COLIMA_ARGS:---cpu 4 --memory 8 --disk 40}
log(){ echo "[setup-langfuse] $*"; }
rnd_hex(){ openssl rand -hex "$1"; }

# 1. Container runtime (colima, headless), owned by launchd via brew services so it autostarts at login.
#    (If colima runs outside launchd, the KeepAlive agent respawns 'colima start -f' every 10s; so launchd must own it.)
if [ ! -f "$HOME/.colima/default/colima.yaml" ]; then
  log "first-time colima create ($COLIMA_ARGS)"
  # shellcheck disable=SC2086
  colima start $COLIMA_ARGS && colima stop
fi
if ! launchctl print "gui/$(id -u)/sh.brew.colima" >/dev/null 2>&1; then
  if colima status >/dev/null 2>&1; then log "handing running colima to launchd"; colima stop; fi
  log "brew services start colima"
  brew services start colima
fi
for i in $(seq 1 60); do docker --context colima info >/dev/null 2>&1 && break; [ "$i" = 60 ] && { log "docker daemon not reachable"; exit 1; }; sleep 5; done
docker context use colima >/dev/null 2>&1 || true

# 2. Official compose
if [ ! -d "$LF_DIR/.git" ]; then
  log "cloning langfuse (shallow) into $LF_DIR"
  git clone --depth 1 https://github.com/langfuse/langfuse "$LF_DIR"
fi
cd "$LF_DIR"

# Loopback-only binding for the two ports upstream exposes on all interfaces (web 3000, minio 9090).
if [ ! -f docker-compose.override.yml ]; then
  log "writing docker-compose.override.yml (127.0.0.1-only ports)"
  cat > docker-compose.override.yml <<'YML'
# Local override (setup-langfuse.sh): no LAN exposure.
services:
  langfuse-web:
    ports: !override
      - 127.0.0.1:3000:3000
  minio:
    ports: !override
      - 127.0.0.1:9090:9000
      - 127.0.0.1:9091:9001
YML
fi

# 3. Secrets (.env, chmod 600) - generated once, never printed.
if [ ! -f .env ]; then
  log "generating $LF_DIR/.env with random secrets"
  PG_PW=$(rnd_hex 24); MINIO_PW=$(rnd_hex 24)
  {
    echo "NEXTAUTH_URL=http://localhost:3000"
    echo "NEXTAUTH_SECRET=$(rnd_hex 32)"
    echo "SALT=$(rnd_hex 32)"
    echo "ENCRYPTION_KEY=$(rnd_hex 32)"
    echo "TELEMETRY_ENABLED=false"
    echo "POSTGRES_PASSWORD=$PG_PW"
    printf 'DATABASE_URL=postgresql://%s:%s@%s/%s\n' postgres "$PG_PW" postgres:5432 postgres
    echo "CLICKHOUSE_PASSWORD=$(rnd_hex 24)"
    echo "REDIS_AUTH=$(rnd_hex 24)"
    echo "MINIO_ROOT_PASSWORD=$MINIO_PW"
    echo "LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY=$MINIO_PW"
    echo "LANGFUSE_S3_MEDIA_UPLOAD_SECRET_ACCESS_KEY=$MINIO_PW"
    echo "LANGFUSE_S3_BATCH_EXPORT_SECRET_ACCESS_KEY=$MINIO_PW"
    echo "LANGFUSE_INIT_ORG_ID=local-org"
    echo "LANGFUSE_INIT_ORG_NAME=local"
    echo "LANGFUSE_INIT_PROJECT_ID=$LF_PROJECT"
    echo "LANGFUSE_INIT_PROJECT_NAME=$LF_PROJECT"
    echo "LANGFUSE_INIT_PROJECT_PUBLIC_KEY=pk-lf-$(rnd_hex 16)"
    echo "LANGFUSE_INIT_PROJECT_SECRET_KEY=sk-lf-$(rnd_hex 24)"
    echo "LANGFUSE_INIT_USER_EMAIL=$LF_EMAIL"
    echo "LANGFUSE_INIT_USER_NAME=\"$LF_USER_NAME\""
    echo "LANGFUSE_INIT_USER_PASSWORD=$(rnd_hex 16)"
  } > .env
fi
chmod 600 .env
getv(){ grep -E "^$1=" "$LF_DIR/.env" | head -1 | cut -d= -f2-; }

# 4. Start (compose skips containers already up-to-date)
log "docker compose up -d"
docker compose up -d

# 5. Health wait (up to ~10 min for first image pull/migrations)
log "waiting for http://localhost:3000/api/public/health"
for i in $(seq 1 120); do
  if curl -fsS -m 5 http://localhost:3000/api/public/health >/dev/null 2>&1; then log "healthy"; break; fi
  [ "$i" = 120 ] && { log "health check timed out"; exit 1; }
  sleep 5
done

# 6. Factory-side credentials (chmod 600), written only if missing.
mkdir -p "$SECRETS_DIR"; chmod 700 "$SECRETS_DIR"
if [ ! -f "$SECRETS_DIR/langfuse.env" ]; then
  log "writing $SECRETS_DIR/langfuse.env"
  { echo "LANGFUSE_HOST=http://localhost:3000"
    echo "LANGFUSE_PUBLIC_KEY=$(getv LANGFUSE_INIT_PROJECT_PUBLIC_KEY)"
    echo "LANGFUSE_SECRET_KEY=$(getv LANGFUSE_INIT_PROJECT_SECRET_KEY)"; } > "$SECRETS_DIR/langfuse.env"
fi
if [ ! -f "$SECRETS_DIR/langfuse-login.txt" ]; then
  log "writing $SECRETS_DIR/langfuse-login.txt"
  { echo "url=http://localhost:3000"
    echo "email=$(getv LANGFUSE_INIT_USER_EMAIL)"
    echo "password=$(getv LANGFUSE_INIT_USER_PASSWORD)"; } > "$SECRETS_DIR/langfuse-login.txt"
fi
chmod 600 "$SECRETS_DIR/langfuse.env" "$SECRETS_DIR/langfuse-login.txt"

# 7. Survive reboots: compose services use restart: always; colima LaunchAgent (step 1) has RunAtLoad.
log "done (secrets not printed). Login: $SECRETS_DIR/langfuse-login.txt"
