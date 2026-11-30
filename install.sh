#!/usr/bin/env bash
# ──────────────────────────────────────────────────────────────────────────────
#  KlyroCloud VPS Bot - one-click installer
#
#  Put this file next to vps_bot_proot.py (and the assets/ folder) and run:
#      sudo bash install.sh
#
#  Skip the questions by passing the values up front:
#      sudo INSTALL_BOT=yes DISCORD_TOKEN=xxxx PREFIX=2 ADMIN_IDS=123,456 \
#           HOST_NAME=KlyroCloud SERVER_NAME=MyServer bash install.sh
#
#  Re-running is safe: it updates the bot and keeps your .env and database.
# ──────────────────────────────────────────────────────────────────────────────
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/klyrocloud-bot}"
DATA_DIR="${DISK_DIR:-/var/lib/vpsbot}"
SERVICE="klyrocloud-bot"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

c_g=$'\033[1;32m'; c_y=$'\033[1;33m'; c_r=$'\033[1;31m'; c_c=$'\033[1;36m'; c_0=$'\033[0m'
say()  { echo "${c_c}==>${c_0} $*"; }
ok()   { echo "${c_g} ✔${c_0} $*"; }
warn() { echo "${c_y} !${c_0} $*"; }
die()  { echo "${c_r} ✘ $*${c_0}" >&2; exit 1; }

ask() {  # ask "prompt" -> prints the answer (empty when there is no terminal)
  local a=""
  if [ -r /dev/tty ]; then read -r -p "$1" a </dev/tty 2>/dev/null || a=""; fi
  echo "$a"
}

[ "$(id -u)" -eq 0 ] || die "Run as root:  sudo bash install.sh"
[ -f "$SRC_DIR/vps_bot_proot.py" ] || die "vps_bot_proot.py not found next to install.sh ($SRC_DIR)"

echo
echo "${c_g}  KlyroCloud VPS Bot installer${c_0}"
echo

if [ "${INSTALL_BOT:-}" != "yes" ]; then
  ANS="$(ask "  Do you want to install the Shared VPS Bot? (yes/no): ")"
  case "${ANS,,}" in
    y|yes) ;;
    "")    [ -r /dev/tty ] && { echo "  No answer - cancelled."; exit 0; } ;;   # no terminal at all -> continue only if INSTALL_BOT=yes
    *)     echo "  Cancelled. Nothing was installed."; exit 0 ;;
  esac
fi

# ── 1. system packages ────────────────────────────────────────────────────────
say "Installing system packages"
if command -v apt-get >/dev/null 2>&1; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq
  apt-get install -y -qq python3 python3-pip python3-venv curl ca-certificates tar gzip procps \
      fonts-dejavu-core >/dev/null
  if ! apt-get install -y -qq proot >/dev/null 2>&1; then
    warn "proot is not in your apt repositories - downloading a static build"
    ARCH="$(uname -m)"
    case "$ARCH" in
      x86_64|amd64)  URL="https://proot.gitlab.io/proot/bin/proot" ;;
      *) die "No proot build for $ARCH - install proot manually and re-run" ;;
    esac
    curl -fsSL "$URL" -o /usr/local/bin/proot && chmod +x /usr/local/bin/proot \
      || die "Could not download proot"
  fi
elif command -v dnf >/dev/null 2>&1; then
  dnf install -y -q python3 python3-pip curl tar gzip procps-ng proot dejavu-sans-fonts
elif command -v apk >/dev/null 2>&1; then
  apk add --no-cache python3 py3-pip curl tar gzip procps proot ttf-dejavu
else
  die "Unsupported system (need apt, dnf or apk)"
fi
command -v proot >/dev/null 2>&1 || die "proot is still missing"
ok "system packages ready ($(proot --version 2>&1 | head -1))"

# ── 2. copy the bot ───────────────────────────────────────────────────────────
say "Installing the bot to $APP_DIR"
mkdir -p "$APP_DIR" "$DATA_DIR"
if [ "$SRC_DIR" != "$APP_DIR" ]; then
  cp -f "$SRC_DIR/vps_bot_proot.py" "$APP_DIR/vps_bot_proot.py"
  if [ -d "$SRC_DIR/assets" ]; then
    mkdir -p "$APP_DIR/assets"
    cp -rf "$SRC_DIR/assets/." "$APP_DIR/assets/"
  fi
fi
ok "files copied"

# ── 3. python environment ────────────────────────────────────────────────────
say "Setting up Python packages (this takes a minute)"
if [ ! -x "$APP_DIR/venv/bin/python" ]; then
  python3 -m venv "$APP_DIR/venv"
fi
"$APP_DIR/venv/bin/pip" install -q --upgrade pip
"$APP_DIR/venv/bin/pip" install -q "discord.py>=2.4" python-dotenv pillow
"$APP_DIR/venv/bin/python" -c "import discord, dotenv, PIL; print('discord.py', discord.__version__)" >/dev/null \
  || die "Python packages failed to install"
ok "python packages ready"

# ── 4. configuration (.env) ──────────────────────────────────────────────────
ENV_FILE="$APP_DIR/.env"
if [ -f "$ENV_FILE" ] && [ -z "${DISCORD_TOKEN:-}" ]; then
  ok "keeping your existing $ENV_FILE"
else
  say "Configuration"
  TOKEN="${DISCORD_TOKEN:-}"
  [ -n "$TOKEN" ] || TOKEN="$(ask "  Discord bot token: ")"
  [ -n "$TOKEN" ] || die "A Discord bot token is required"
  PFX="${PREFIX:-}"
  [ -n "$PFX" ] || PFX="$(ask "  Command prefix [2]: ")"
  ADMINS="${ADMIN_IDS:-}"
  [ -n "$ADMINS" ] || ADMINS="$(ask "  Admin Discord user ID(s), comma separated: ")"
  HOSTN="${HOST_NAME:-}"
  [ -n "$HOSTN" ] || HOSTN="$(ask "  Host name shown as 'Host:' inside every VPS [KlyroCloud]: ")"
  SRVN="${SERVER_NAME:-}"
  [ -n "$SRVN" ] || SRVN="$(ask "  Server name (replaces KlyroCloud in the bot and in every VPS) [KlyroCloud]: ")"
  cat > "$ENV_FILE" <<EOF
DISCORD_TOKEN=${TOKEN}
ADMIN_IDS=${ADMINS}
PREFIX=${PFX:-2}
SERVER_NAME=${SRVN:-KlyroCloud}
HOST_NAME=${HOSTN:-KlyroCloud}
EXPIRY_DAYS=${EXPIRY_DAYS:-30}
DEFAULT_VPS_LIMIT=${DEFAULT_VPS_LIMIT:-3}
LIVE_INTERVAL=1
DISK_DIR=${DATA_DIR}
DB_PATH=${APP_DIR}/vpsbot.db
EOF
  chmod 600 "$ENV_FILE"
  ok "wrote $ENV_FILE"
fi

# ── 5. helper scripts ────────────────────────────────────────────────────────
cat > "$APP_DIR/run.sh" <<EOF
#!/usr/bin/env bash
cd "$APP_DIR"
exec "$APP_DIR/venv/bin/python" vps_bot_proot.py
EOF
chmod +x "$APP_DIR/run.sh"

cat > /usr/local/bin/klyrobot <<EOF
#!/usr/bin/env bash
# klyrobot start|stop|restart|status|logs|edit
APP="$APP_DIR"
SVC="$SERVICE"
use_systemd() { command -v systemctl >/dev/null 2>&1 && systemctl list-unit-files 2>/dev/null | grep -q "^\$SVC.service"; }
pid() { pgrep -f "\$APP/venv/bin/python vps_bot_proot.py" | head -1; }
case "\${1:-status}" in
  start)   if use_systemd; then systemctl start "\$SVC"; else
             [ -n "\$(pid)" ] && { echo "already running (pid \$(pid))"; exit 0; }
             nohup "\$APP/run.sh" >>"\$APP/bot.log" 2>&1 & disown; sleep 1; echo "started (pid \$(pid))"; fi ;;
  stop)    if use_systemd; then systemctl stop "\$SVC"; else [ -n "\$(pid)" ] && kill "\$(pid)" && echo stopped || echo "not running"; fi ;;
  restart) "\$0" stop; sleep 1; "\$0" start ;;
  status)  if use_systemd; then systemctl status "\$SVC" --no-pager; else [ -n "\$(pid)" ] && echo "running (pid \$(pid))" || echo "stopped"; fi ;;
  logs)    if use_systemd; then journalctl -u "\$SVC" -f -n 100; else tail -n 100 -f "\$APP/bot.log"; fi ;;
  edit)    \${EDITOR:-nano} "\$APP/.env" && echo "now run: klyrobot restart" ;;
  *)       echo "usage: klyrobot start|stop|restart|status|logs|edit" ;;
esac
EOF
chmod +x /usr/local/bin/klyrobot

# ── 6. start it ───────────────────────────────────────────────────────────────
say "Starting the bot"
if [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
  cat > "/etc/systemd/system/${SERVICE}.service" <<EOF
[Unit]
Description=KlyroCloud VPS Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${APP_DIR}
ExecStart=${APP_DIR}/venv/bin/python vps_bot_proot.py
Restart=always
RestartSec=5
KillMode=process

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable "$SERVICE" >/dev/null 2>&1 || true
  systemctl restart "$SERVICE"
  MODE="systemd service (auto-starts on boot)"
else
  warn "systemd not available (container?) - running in the background instead"
  klyrobot restart || true
  MODE="background process (start it again after a reboot with: klyrobot start)"
fi

sleep 3
echo
echo "${c_g}  ✔ KlyroCloud VPS Bot is installed${c_0}"
echo "    Running as : $MODE"
echo "    Folder     : $APP_DIR"
echo "    Settings   : $ENV_FILE   (PREFIX, SERVER_NAME, HOST_NAME, ADMIN_IDS - then: klyrobot restart)"
echo
echo "    klyrobot status | logs | restart | stop | edit"
echo
echo "  In Discord, run  ${c_g}$(grep -E '^PREFIX=' "$ENV_FILE" | cut -d= -f2)help${c_0}  to see the commands."
echo
