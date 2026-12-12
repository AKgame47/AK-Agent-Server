#!/usr/bin/env bash
# AK Agent Server - installer for Ubuntu / Debian.
#
#   curl -fsSL https://raw.githubusercontent.com/AKgame47/AK-Agent-Server/main/install.sh | sudo bash
#
#   sudo bash install.sh --rotate-token     make a new token, keep everything else
#   sudo bash install.sh --help
#
# Safe by default: the server listens on 127.0.0.1 only, so nothing on the
# internet can reach it until you put HTTPS in front (README step 2).
#
# Options (environment variables):
#   AK_UPSTREAM_BASE_URL, AK_UPSTREAM_API_KEY, AK_AGENT_MODEL, AK_AGENT_TOKEN
#       answer the questions up front, for an unattended install
#   AK_AGENT_PORT=8080          port to listen on
#   AK_AGENT_HOST=127.0.0.1     bind address. Changing this to 0.0.0.0 exposes
#                               the token over plain HTTP. See the README.
#   AK_APP_DIR=/opt/ak-agent    where the code and workspace live
#   AK_ENV_DIR=/etc/ak-agent    where agent.env (settings and token) lives
#   AK_DRY_RUN=1                print what would happen, change nothing
#   AK_SKIP_APT=1               do not touch apt (used by the test suite)
#   AK_NO_SYSTEMD=1             do not install or restart the systemd service
set -euo pipefail

REPO_RAW="${AK_REPO_RAW:-https://raw.githubusercontent.com/AKgame47/AK-Agent-Server/main}"
APP_DIR="${AK_APP_DIR:-/opt/ak-agent}"
ENV_DIR="${AK_ENV_DIR:-/etc/ak-agent}"
ENV_FILE="$ENV_DIR/agent.env"
SERVICE_NAME="${AK_SERVICE_NAME:-ak-agent}"
SERVICE_USER="${AK_SERVICE_USER:-akagent}"
PORT="${AK_AGENT_PORT:-8080}"
HOST="${AK_AGENT_HOST:-127.0.0.1}"
DRY_RUN="${AK_DRY_RUN:-0}"
SKIP_APT="${AK_SKIP_APT:-0}"
NO_SYSTEMD="${AK_NO_SYSTEMD:-0}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || echo .)"

say()  { printf '%s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die()  { printf 'error: %s\n' "$*" >&2; exit 1; }
run()  { if [ "$DRY_RUN" = "1" ]; then say "[dry-run] $*"; else "$@"; fi; }

usage() {
  cat <<'USAGE'
AK Agent Server installer

  sudo bash install.sh                 install or update (keeps your settings)
  sudo bash install.sh --rotate-token  replace the token and restart
  sudo bash install.sh --help          this text

Safe default: the server listens on 127.0.0.1 only. Put HTTPS in front before
you connect the app (README step 2).
USAGE
}

ask() { # ask VAR "prompt" "default"
  local var="$1" prompt="$2" default="${3:-}" answer=""
  if [ -n "${!var:-}" ]; then return 0; fi
  if [ -r /dev/tty ]; then
    if [ -n "$default" ]; then
      read -r -p "$prompt [$default]: " answer < /dev/tty || true
    else
      read -r -p "$prompt: " answer < /dev/tty || true
    fi
  fi
  [ -z "$answer" ] && answer="$default"
  printf -v "$var" '%s' "$answer"
}

PY=python3
new_token() { "$PY" -c 'import secrets;print(secrets.token_hex(24))'; }

MODE=install
for arg in "$@"; do
  case "$arg" in
    --rotate-token) MODE=rotate ;;
    --help|-h) usage; exit 0 ;;
    *) usage >&2; die "unknown option: $arg" ;;
  esac
done

# --- token rotation -------------------------------------------------------- #
if [ "$MODE" = "rotate" ]; then
  if [ "$DRY_RUN" != "1" ] && [ "$NO_SYSTEMD" != "1" ] && [ "$(id -u)" != "0" ]; then
    die "run this with sudo"
  fi
  [ -f "$ENV_FILE" ] || die "no settings file at $ENV_FILE; install first"
  command -v "$PY" >/dev/null 2>&1 || die "python3 is missing"
  NEW_TOKEN="$(new_token)"
  BACKUP="$ENV_FILE.bak.$(date +%Y%m%d%H%M%S)"
  say "backing up $ENV_FILE to $BACKUP"
  run cp -p "$ENV_FILE" "$BACKUP"
  if [ "$DRY_RUN" = "1" ]; then
    say "[dry-run] would replace AK_AGENT_TOKEN and restart $SERVICE_NAME"
    exit 0
  fi
  if grep -q '^AK_AGENT_TOKEN=' "$ENV_FILE"; then
    sed -i "s|^AK_AGENT_TOKEN=.*|AK_AGENT_TOKEN=$NEW_TOKEN|" "$ENV_FILE"
  else
    printf 'AK_AGENT_TOKEN=%s\n' "$NEW_TOKEN" >> "$ENV_FILE"
  fi
  chmod 600 "$ENV_FILE"
  if [ "$NO_SYSTEMD" = "1" ]; then
    say "settings file updated (no systemd here, so nothing was restarted)"
  else
    systemctl restart "$SERVICE_NAME" || warn "could not restart $SERVICE_NAME; run: systemctl status $SERVICE_NAME"
    ok=0
    for _ in $(seq 1 20); do
      if curl -fsS -m 2 "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1; then ok=1; break; fi
      sleep 1
    done
    [ "$ok" = "1" ] || warn "the service is not answering yet: journalctl -u $SERVICE_NAME -n 50 --no-pager"
  fi
  say ""
  say "New token (paste it into the app's Settings, the old one stops working now):"
  say "  $NEW_TOKEN"
  say ""
  say "Old token saved in $BACKUP if you need it back."
  exit 0
fi

# --- install --------------------------------------------------------------- #
say "AK Agent Server installer"
say "-------------------------"

if [ "$DRY_RUN" != "1" ] && [ "$NO_SYSTEMD" != "1" ] && [ "$(id -u)" != "0" ]; then
  die "run this with sudo: curl -fsSL $REPO_RAW/install.sh | sudo bash"
fi

if [ "$SKIP_APT" != "1" ]; then
  command -v apt-get >/dev/null 2>&1 || die "this installer needs apt (Ubuntu or Debian). For other systems use the Docker option in the README."
  say "installing system packages (python3, venv, curl)..."
  run apt-get update -y >/dev/null
  run env DEBIAN_FRONTEND=noninteractive apt-get install -y python3 python3-venv python3-pip curl ca-certificates >/dev/null
fi

command -v "$PY" >/dev/null 2>&1 || die "python3 is missing"
"$PY" - <<'PYCHECK' || die "python3 3.9 or newer is required"
import sys
sys.exit(0 if sys.version_info >= (3, 9) else 1)
PYCHECK

if [ "$NO_SYSTEMD" != "1" ]; then
  if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
    say "creating the $SERVICE_USER system user..."
    run useradd --system --home-dir "$APP_DIR" --shell /usr/sbin/nologin "$SERVICE_USER"
  fi
fi
run mkdir -p "$APP_DIR" "$APP_DIR/workspace" "$ENV_DIR"
if [ "$NO_SYSTEMD" != "1" ] && [ "$DRY_RUN" != "1" ]; then
  chown -R "$SERVICE_USER":"$SERVICE_USER" "$APP_DIR"
fi

say "installing the server into $APP_DIR..."
if [ -f "$HERE/ak_agent_server.py" ] && [ -f "$HERE/requirements.txt" ]; then
  run install -m 644 "$HERE/ak_agent_server.py" "$APP_DIR/ak_agent_server.py"
  run install -m 644 "$HERE/requirements.txt" "$APP_DIR/requirements.txt"
else
  run curl -fsSL "$REPO_RAW/ak_agent_server.py" -o "$APP_DIR/ak_agent_server.py"
  run curl -fsSL "$REPO_RAW/requirements.txt" -o "$APP_DIR/requirements.txt"
fi

say "creating the Python environment..."
run "$PY" -m venv "$APP_DIR/.venv"
run "$APP_DIR/.venv/bin/pip" install --quiet --upgrade pip
run "$APP_DIR/.venv/bin/pip" install --quiet -r "$APP_DIR/requirements.txt"
if [ "$NO_SYSTEMD" != "1" ] && [ "$DRY_RUN" != "1" ]; then
  chown -R "$SERVICE_USER":"$SERVICE_USER" "$APP_DIR"
fi

if [ -f "$ENV_FILE" ]; then
  say "keeping the existing $ENV_FILE (token and settings untouched)"
else
  say ""
  say "Two questions about the model (the brain). The server is only the hands."
  ask AK_UPSTREAM_BASE_URL "Model provider base URL, everything before /chat/completions (e.g. https://api.openai.com/v1)" ""
  [ -n "${AK_UPSTREAM_BASE_URL:-}" ] || die "a model provider base URL is required; rerun and paste it, or set AK_UPSTREAM_BASE_URL"
  ask AK_UPSTREAM_API_KEY "Model provider API key" ""
  [ -n "${AK_UPSTREAM_API_KEY:-}" ] || warn "no API key given: fine only for a provider that needs none"
  ask AK_AGENT_MODEL "Default model name (blank = pick it in the app)" ""
  TOKEN="${AK_AGENT_TOKEN:-$(new_token)}"
  if [ "$DRY_RUN" = "1" ]; then
    say "[dry-run] would write $ENV_FILE with the answers above, a generated token, and AK_AGENT_HOST=$HOST"
  else
    umask 077
    {
      printf 'AK_UPSTREAM_BASE_URL=%s\n' "$AK_UPSTREAM_BASE_URL"
      printf 'AK_UPSTREAM_API_KEY=%s\n' "${AK_UPSTREAM_API_KEY:-}"
      printf 'AK_AGENT_MODEL=%s\n' "${AK_AGENT_MODEL:-}"
      printf 'AK_AGENT_TOKEN=%s\n' "$TOKEN"
      printf 'AK_AGENT_HOST=%s\n' "$HOST"
      printf 'AK_AGENT_PORT=%s\n' "$PORT"
      printf 'AK_AGENT_WORKDIR=%s\n' "$APP_DIR/workspace"
      printf 'AK_AGENT_ALLOW_SHELL=true\n'
      printf 'AK_AGENT_MAX_STEPS=12\n'
    } > "$ENV_FILE"
    chmod 600 "$ENV_FILE"
    say "wrote $ENV_FILE (mode 600)"
  fi
fi

if [ "$NO_SYSTEMD" = "1" ]; then
  say "skipping the systemd service (AK_NO_SYSTEMD=1)"
else
  say "installing the systemd service..."
  UNIT="/etc/systemd/system/$SERVICE_NAME.service"
  if [ "$DRY_RUN" = "1" ]; then
    say "[dry-run] would write $UNIT and enable it"
  else
    cat > "$UNIT" <<UNITEOF
[Unit]
Description=AK Agent Server (OpenAI-compatible endpoint with server-side tools)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$SERVICE_USER
Group=$SERVICE_USER
WorkingDirectory=$APP_DIR
EnvironmentFile=$ENV_FILE
ExecStart=$APP_DIR/.venv/bin/python $APP_DIR/ak_agent_server.py
Restart=on-failure
RestartSec=3
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=full
ProtectHome=read-only
ReadWritePaths=$APP_DIR/workspace

[Install]
WantedBy=multi-user.target
UNITEOF
    chmod 644 "$UNIT"
    systemctl daemon-reload
    systemctl enable "$SERVICE_NAME" >/dev/null 2>&1 || true
    systemctl restart "$SERVICE_NAME"
  fi
fi

if [ "$DRY_RUN" != "1" ] && [ "$NO_SYSTEMD" != "1" ]; then
  ok=0
  for _ in $(seq 1 25); do
    if curl -fsS -m 2 "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1; then ok=1; break; fi
    sleep 1
  done
  if [ "$ok" != "1" ]; then
    warn "the service is not answering yet. Check it with: journalctl -u $SERVICE_NAME -n 50 --no-pager"
  fi
fi

if [ -f "$ENV_FILE" ]; then
  # shellcheck disable=SC1090
  . "$ENV_FILE"
fi

say ""
say "=========================================================="
say " AK Agent Server is installed"
say "=========================================================="
if [ "${AK_AGENT_HOST:-127.0.0.1}" = "127.0.0.1" ] || [ "${AK_AGENT_HOST:-}" = "localhost" ]; then
  say " Listening on 127.0.0.1:$PORT only. That is the safe default:"
  say " nothing on the internet can reach it yet."
  say ""
  say " NEXT, before you open the app: put HTTPS in front (README step 2)."
  say " Tailscale, no domain needed and free:"
  say "   curl -fsSL https://tailscale.com/install.sh | sh && sudo tailscale up"
  say "   sudo tailscale serve --bg $PORT"
  say " Caddy, if you have a domain:"
  say "   sudo apt install -y caddy"
  say "   sudo caddy reverse-proxy --from agent.example.com --to 127.0.0.1:$PORT"
  say ""
  say " Then set AK_AGENT_PUBLIC_URL in $ENV_FILE to that https"
  say " address and run: sudo systemctl restart $SERVICE_NAME"
  say ""
  say " In the AK Agent app, Settings:"
  say "   Base URL : https://YOUR_HTTPS_ADDRESS/v1"
else
  say " WARNING: bound to ${AK_AGENT_HOST}, so anything that can reach"
  say " port $PORT can try to use the token, over plain HTTP."
  say " The README calls this 'only if you accept the risk'."
  say ""
  say " In the AK Agent app, Settings:"
  say "   Base URL : http://YOUR_SERVER_IP:$PORT/v1"
fi
say "   API key  : ${AK_AGENT_TOKEN:-<the token in $ENV_FILE>}"
say "   Model    : ${AK_AGENT_MODEL:-press 'Fetch model list' and pick one}"
say ""
say " Settings file     : $ENV_FILE  (mode 600)"
say " New token         : sudo bash install.sh --rotate-token"
say " Local check       : curl http://127.0.0.1:$PORT/healthz"
say " Built files live  : $APP_DIR/workspace"
say " Logs              : journalctl -u $SERVICE_NAME -f"
say "=========================================================="
say "Anyone with the token can use your server and its shell."
