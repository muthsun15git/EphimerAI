#!/usr/bin/env bash
# Multimodal Claw Assistant - setup & launch wizard (macOS / Linux / WSL / Git Bash)
#
#   ./setup.sh              interactive setup, then start
#   ./setup.sh start        start again with the saved choices
#   ./setup.sh stop         stop Docker services / tunnels
#
# Options: --mode docker|native   --https local|lan|tailscale|cloudflare   --yes (accept defaults)
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"
ENV_FILE="$ROOT/.env"
NATIVE_PORT=8000
DOCKER_TUNNEL_PORT=8080

c_cyan=$'\033[36m'; c_amber=$'\033[33m'; c_red=$'\033[31m'; c_dim=$'\033[2m'; c_off=$'\033[0m'
info() { printf '%s==>%s %s\n' "$c_cyan" "$c_off" "$*"; }
warn() { printf '%s!!%s  %s\n' "$c_amber" "$c_off" "$*"; }
die()  { printf '%sxx%s  %s\n' "$c_red" "$c_off" "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

COMMAND=setup MODE="" HTTPS="" ASSUME_YES=0
while [ $# -gt 0 ]; do
  case "$1" in
    setup|start|stop) COMMAND=$1 ;;
    --mode) MODE=${2:-}; shift ;;
    --https) HTTPS=${2:-}; shift ;;
    --yes|-y) ASSUME_YES=1 ;;
    -h|--help) sed -n '2,9p' "$0"; exit 0 ;;
    *) die "Unknown argument: $1" ;;
  esac
  shift
done

# ------------------------------------------------------------------ .env helpers
env_get() { [ -f "$ENV_FILE" ] && grep -E "^$1=" "$ENV_FILE" | tail -1 | cut -d= -f2- || true; }

env_set() { # env_set KEY VALUE  (replace or append, value written verbatim)
  local key=$1 value=$2 tmp
  tmp="$(mktemp)"
  if grep -qE "^$key=" "$ENV_FILE"; then
    awk -v k="$key" -v v="$value" 'BEGIN{FS=OFS="="} $1==k {print k "=" v; next} {print}' "$ENV_FILE" >"$tmp"
  else
    cat "$ENV_FILE" >"$tmp"; printf '%s=%s\n' "$key" "$value" >>"$tmp"
  fi
  mv "$tmp" "$ENV_FILE"
}

env_default() { [ -n "$(env_get "$1")" ] || env_set "$1" "$2"; }

rand_bytes_b64url() { # 32 random bytes, url-safe base64 (a Fernet key)
  if have openssl; then openssl rand -base64 32 | tr '+/' '-_'
  else head -c 32 /dev/urandom | base64 | tr '+/' '-_'; fi
}
rand_hex()  { head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n'; }
rand_code() { LC_ALL=C tr -dc 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789' </dev/urandom | head -c 10; }

ask() { # ask "Prompt" default -> echoes answer
  local prompt=$1 default=${2:-} answer
  if [ "$ASSUME_YES" = 1 ]; then echo "$default"; return; fi
  read -r -p "$prompt ${c_dim}[$default]${c_off} " answer </dev/tty || true
  echo "${answer:-$default}"
}

# ------------------------------------------------------------------ prerequisites
docker_ok() { have docker && docker compose version >/dev/null 2>&1 && docker info >/dev/null 2>&1; }

PYTHON=""
find_python() {
  local c
  for c in python3.13 python3.12 python3 python; do
    if have "$c" && "$c" -c 'import sys; sys.exit(sys.version_info < (3, 12))' 2>/dev/null; then
      PYTHON=$c; return 0
    fi
  done
  return 1
}

node_ok() { have node && [ "$(node -p 'process.versions.node.split(".")[0]')" -ge 20 ]; }

choose_mode() {
  [ -n "$MODE" ] && return
  MODE=$(env_get SETUP_MODE)
  [ -n "$MODE" ] && [ "$COMMAND" = start ] && return
  local default=""
  if docker_ok; then default=docker
  elif find_python && node_ok; then default=native
  else
    die "Need either Docker (with Compose) running, or Python 3.12+ and Node.js 20+.
     Docker:  https://docs.docker.com/get-docker/
     Python:  https://www.python.org/downloads/   Node: https://nodejs.org/"
  fi
  info "Docker: $(docker_ok && echo yes || echo no)   Python 3.12+: $(find_python && echo "$PYTHON" || echo no)   Node 20+: $(node_ok && node -v || echo no)"
  MODE=$(ask "Run mode (docker/native)?" "$default")
}

# ------------------------------------------------------------------ configuration
init_env() {
  if [ ! -f "$ENV_FILE" ]; then
    cp "$ROOT/.env.example" "$ENV_FILE"
    info "Created .env from .env.example"
  fi
  chmod 600 "$ENV_FILE" 2>/dev/null || true
  env_default APP_SECRET "$(rand_hex)"
  env_default VAULT_KEY "$(rand_bytes_b64url)"
  env_default ACCESS_CODE "$(rand_code)"

  if [ "$ASSUME_YES" != 1 ]; then
    local k v
    for k in OPENAI_API_KEY ANTHROPIC_API_KEY; do
      if [ -z "$(env_get $k)" ]; then
        read -r -s -p "Paste $k (optional, Enter to skip - you can add it later at /settings): " v </dev/tty || true
        echo
        [ -n "$v" ] && env_set "$k" "$v"
      fi
    done
  fi
}

lan_ip() {
  local ip=""
  if have ip; then ip=$(ip route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src"){print $(i+1); exit}}'); fi
  if [ -z "$ip" ] && have ipconfig; then ip=$(ipconfig getifaddr en0 2>/dev/null || true); fi
  if [ -z "$ip" ] && have hostname; then ip=$(hostname -I 2>/dev/null | awk '{print $1}' || true); fi
  echo "$ip"
}

tailscale_host() {
  have tailscale || return 1
  tailscale status --json 2>/dev/null | grep -m1 '"DNSName"' | sed -E 's/.*"DNSName": *"([^"]+)\.?".*/\1/' | sed 's/\.$//'
}

choose_https() {
  [ -n "$HTTPS" ] && return
  HTTPS=$(env_get SETUP_HTTPS)
  [ -n "$HTTPS" ] && [ "$COMMAND" = start ] && return
  cat <<EOF

Phones only allow camera/microphone on HTTPS. How should the app be reachable?
  local       this computer only (http://localhost)
  lan         other devices on your Wi-Fi via Caddy local TLS (Docker mode; install the root cert on the phone)
  tailscale   any device on your tailnet with a real certificate (recommended for phones)
  cloudflare  a temporary public https://*.trycloudflare.com URL (needs cloudflared)
EOF
  local default=local
  tailscale_host >/dev/null 2>&1 && default=tailscale
  HTTPS=$(ask "HTTPS option?" "$default")
  if [ "$HTTPS" = lan ] && [ "$MODE" != docker ]; then
    warn "LAN TLS needs Docker mode (Caddy). Falling back to 'tailscale' or 'cloudflare' is recommended."
    HTTPS=$(ask "HTTPS option (local/tailscale/cloudflare)?" local)
  fi
}

configure_networking() {
  local port=$NATIVE_PORT
  [ "$MODE" = docker ] && port=$DOCKER_TUNNEL_PORT
  case "$HTTPS" in
    local)
      if [ "$MODE" = docker ]; then env_set PUBLIC_URL "https://localhost"; env_set SITE_ADDRESS localhost
      else env_set PUBLIC_URL "http://localhost:$NATIVE_PORT"; fi ;;
    lan)
      local ip; ip=$(lan_ip); [ -n "$ip" ] || ip=$(ask "Could not detect your LAN IP. Enter it:" "")
      env_set SITE_ADDRESS "localhost, $ip"
      env_set PUBLIC_URL "https://$ip" ;;
    tailscale)
      local host; host=$(tailscale_host) || true
      [ -n "$host" ] || die "Tailscale is not installed or not logged in. Run 'tailscale up' first."
      env_set PUBLIC_URL "https://$host"
      TUNNEL_PORT=$port ;;
    cloudflare)
      have cloudflared || die "cloudflared not found. Install: https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/"
      TUNNEL_PORT=$port ;;
    *) die "Unknown HTTPS option: $HTTPS" ;;
  esac
  env_set SETUP_MODE "$MODE"
  env_set SETUP_HTTPS "$HTTPS"
}

start_tunnel() {
  case "$HTTPS" in
    tailscale)
      info "Exposing port $TUNNEL_PORT through Tailscale Serve (HTTPS)"
      tailscale serve --bg "$TUNNEL_PORT" >/dev/null || die "tailscale serve failed. Enable HTTPS certificates in the Tailscale admin console (DNS > HTTPS Certificates)." ;;
    cloudflare)
      info "Starting Cloudflare quick tunnel"
      pkill -f "cloudflared tunnel --url" 2>/dev/null || true
      nohup cloudflared tunnel --url "http://localhost:$TUNNEL_PORT" >"$ROOT/.cloudflared.log" 2>&1 &
      local url="" i
      for i in $(seq 1 30); do
        url=$(grep -Eo 'https://[a-z0-9-]+\.trycloudflare\.com' "$ROOT/.cloudflared.log" | head -1 || true)
        [ -n "$url" ] && break; sleep 1
      done
      [ -n "$url" ] || die "Cloudflare tunnel did not report a URL (see .cloudflared.log)."
      env_set PUBLIC_URL "$url" ;;
  esac
}

# ------------------------------------------------------------------ run
summary() {
  local url; url=$(env_get PUBLIC_URL)
  cat <<EOF

${c_cyan}Claw Assistant is starting.${c_off}
  Open:         $url
  Access code:  $(env_get ACCESS_CODE)
EOF
  [ "$HTTPS" = lan ] && cat <<EOF
  Phone setup:  install Caddy's root certificate on your phone (README > Mobile):
                docker compose cp frontend:/data/caddy/pki/authorities/local/root.crt ./caddy-root.crt
EOF
  echo "  On your phone: open the URL, then Share > Add to Home Screen (iOS) or Install app (Android)."
  echo
}

wait_healthy() {
  local url=$1 i
  for i in $(seq 1 60); do
    if have curl && curl -fsS "$url" >/dev/null 2>&1; then return 0; fi
    sleep 2
  done
  warn "Backend did not report healthy at $url yet - check 'docker compose logs backend'."
}

start_docker() {
  info "Building and starting containers"
  docker compose up -d --build
  wait_healthy "http://localhost:$DOCKER_TUNNEL_PORT/health"
  summary
}

start_native() {
  find_python || die "Python 3.12+ not found."
  node_ok || die "Node.js 20+ not found."
  local venv="$ROOT/backend/.venv" py
  if [ -n "${CONDA_PREFIX:-}" ] && [ "${CONDA_DEFAULT_ENV:-base}" != base ]; then
    # Inside an activated conda env: install into it instead of a venv.
    venv="$CONDA_PREFIX"; info "Using conda env '$CONDA_DEFAULT_ENV'"
  else
    [ -d "$venv" ] || { info "Creating Python virtualenv"; "$PYTHON" -m venv "$venv"; }
  fi
  py="$venv/bin/python"; [ -x "$py" ] || py="$venv/Scripts/python.exe"; [ -x "$py" ] || py="$venv/python.exe"
  info "Installing backend dependencies"
  "$py" -m pip install -q --upgrade pip
  "$py" -m pip install -q -r "$ROOT/backend/requirements.txt"
  info "Building frontend"
  (cd "$ROOT/frontend" && { [ -f package-lock.json ] && npm ci --no-audit --no-fund || npm install --no-audit --no-fund; } && npm run build)
  summary
  info "Backend on http://localhost:$NATIVE_PORT  (Ctrl+C to stop)"
  cd "$ROOT/backend"
  # Bound to localhost; tunnels connect from 127.0.0.1, which uvicorn trusts for X-Forwarded-* by default.
  exec "$py" -m uvicorn app.main:app --host 127.0.0.1 --port "$NATIVE_PORT" --proxy-headers
}

stop_all() {
  if [ "$(env_get SETUP_MODE)" = docker ] && have docker; then docker compose down; fi
  if [ "$(env_get SETUP_HTTPS)" = tailscale ] && have tailscale; then tailscale serve reset >/dev/null 2>&1 || true; fi
  pkill -f "cloudflared tunnel --url" 2>/dev/null || true
  info "Stopped."
}

case "$COMMAND" in
  stop) stop_all; exit 0 ;;
  start) [ -f "$ENV_FILE" ] || die "No .env yet - run ./setup.sh first." ;;
  setup) printf '%sMultimodal Claw Assistant setup%s\n\n' "$c_cyan" "$c_off" ;;
esac

[ -f "$ENV_FILE" ] || cp "$ROOT/.env.example" "$ENV_FILE"
choose_mode
[ "$MODE" = docker ] || [ "$MODE" = native ] || die "Mode must be 'docker' or 'native'."
[ "$COMMAND" = setup ] && init_env
choose_https
TUNNEL_PORT=""
configure_networking
[ -n "$TUNNEL_PORT" ] && start_tunnel

if [ "$MODE" = docker ]; then start_docker; else start_native; fi
