#!/usr/bin/env bash
# ──────────────────────────────────────────────────────────────────────────────
#  JAZZ BOT - shared VPS bot installer (V1-JAZZ)
#
#  Put this file next to vps_bot_proot.py (plus icon_art.py and the assets/ folder) and run:
#      sudo bash install.sh
#
#  Skip the questions by passing the values up front:
#      sudo INSTALL_BOT=yes DISCORD_TOKEN=xxxx PREFIX=2 ADMIN_IDS=123,456 \
#           HOST_NAME=KlyroCloud SERVER_NAME=MyServer PM2_NAME=jazzsharebot \
#           APP_DIR=/opt/jazzsharebot bash install.sh
#
#  Re-running is safe: it updates the bot and keeps your .env and database.
# ──────────────────────────────────────────────────────────────────────────────
set -uo pipefail

APP_DIR="${APP_DIR:-}"            # chosen below (1 = /opt/jazzsharebot, 2 = /root/jazzsharebot)
DATA_DIR="${DISK_DIR:-/var/lib/vpsbot}"
SERVICE="klyrocloud-bot"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOG="$(mktemp /tmp/jazzbot-install.XXXXXX.log)"

# ── look & feel ───────────────────────────────────────────────────────────────
if [ -t 1 ]; then
  TTY=1
  BOLD=$'\033[1m'; DIM=$'\033[38;5;243m'; RST=$'\033[0m'
  LIME=$'\033[38;2;198;255;59m'; TEAL=$'\033[38;2;29;224;160m'; RED=$'\033[38;5;203m'; PINK=$'\033[38;5;204m'
else
  TTY=0; BOLD=""; DIM=""; RST=""; LIME=""; TEAL=""; RED=""; PINK=""
fi
cleanup() { [ "$TTY" = 1 ] && printf '\033[?25h'; }      # always give the cursor back
trap cleanup EXIT
trap 'echo; echo "  ${RED}cancelled${RST}"; exit 130' INT

die() { echo; echo "  ${RED}✘ $*${RST}"; echo "  ${DIM}details: $LOG${RST}"; echo; exit 1; }

# colour at position $1 of $2 on the lime -> teal gradient
grad() { local i=$1 n=$2; (( n < 2 )) && n=2
  printf '%d;%d;%d' $((198 + (29 - 198) * i / (n - 1))) $((255 + (224 - 255) * i / (n - 1))) $((59 + (160 - 59) * i / (n - 1))); }

banner() {
  declare -A G=(
    [J]="..####|..####|....##|....##|....##|##..##|##..##|.####."
    [A]=".####.|##..##|##..##|######|######|##..##|##..##|##..##"
    [Z]="######|######|....##|..###.|.###..|##....|######|######"
    [B]="#####.|##..##|##..##|#####.|#####.|##..##|##..##|#####."
    [O]=".####.|##..##|##..##|##..##|##..##|##..##|##..##|.####."
    [T]="######|######|..##..|..##..|..##..|..##..|..##..|..##.."
    [" "]="....|....|....|....|....|....|....|....")
  local word="JAZZ BOT" r c ch row i W line cell px
  local -a bm
  for r in 0 1 2 3 4 5 6 7; do
    row=""
    for ((i = 0; i < ${#word}; i++)); do
      ch="${word:$i:1}"; IFS='|' read -ra part <<<"${G[$ch]}"
      row+="${part[$r]}."
    done
    bm[$r]="$row"
  done
  bm[8]="$(printf '%*s' "${#row}" '' | tr ' ' '.')"
  W=${#row}
  echo
  for r in 0 1 2 3 4 5 6 7 8; do
    line="  "
    for ((c = 0; c < W; c++)); do
      cell="${bm[$r]:$c:1}"; px="$(grad "$c" "$W")"
      if [ "$cell" = "#" ]; then
        line+=$'\033[38;2;'"${px}m█"
      elif (( r > 0 && c > 0 )) && [ "${bm[$((r - 1))]:$((c - 1)):1}" = "#" ]; then
        line+=$'\033[38;2;'"$(grad "$c" "$W" | awk -F';' '{printf "%d;%d;%d",$1*0.38,$2*0.38,$3*0.38}')m▒"
      else
        line+=" "
      fi
    done
    if [ "$TTY" = 1 ]; then echo "$line$RST"; sleep 0.045; else echo "${line//$'\033'\[[0-9;]*m/}"; fi
  done
  # gradient rule under the logo
  line="  "
  for ((c = 0; c < W; c++)); do line+=$'\033[38;2;'"$(grad "$c" "$W")m━"; done
  [ "$TTY" = 1 ] && echo "$line$RST" || echo "  $(printf '%*s' "$W" '' | tr ' ' '-')"
  echo "  ${LIME}BOT INSTALLER${RST}  ${DIM}•${RST}  ${TEAL}Shared VPS Hosting Bot${RST}  ${DIM}•${RST}  ${LIME}V1-JAZZ${RST}"
  echo
}

ask() {   # ask "question" [default] -> answer on stdout. The prompt is drawn on the terminal itself.
  local a="" d="${2:-}"
  if [ -r /dev/tty ] && : 2>/dev/null </dev/tty; then
    printf '  %s%s%s' "$BOLD" "$1" "$RST" >/dev/tty
    [ -n "$d" ] && printf ' %s[%s]%s' "$DIM" "$d" "$RST" >/dev/tty
    printf ': ' >/dev/tty
    IFS= read -r a </dev/tty || a=""
  fi
  echo "${a:-$d}"
}
yn() {    # yn "question" -> 0 for yes
  local a; a="$(ask "$1 (y/n)")"
  case "$(echo "$a" | tr '[:upper:]' '[:lower:]')" in y|yes) return 0 ;; *) return 1 ;; esac
}

# step N TOTAL "label" command args...   - runs the command quietly, with a live timer
step() {
  local n="$1" total="$2" label="$3"; shift 3
  local t0=$SECONDS pid rc i=0
  local -a F=(⠋ ⠙ ⠹ ⠸ ⠼ ⠴ ⠦ ⠧ ⠇ ⠏)
  echo "── $label" >>"$LOG"
  if [ "$TTY" = 1 ]; then
    printf '\033[?25l'
    ( "$@" ) >>"$LOG" 2>&1 &
    pid=$!
    while kill -0 "$pid" 2>/dev/null; do
      printf '\r  %s▶ %s/%s%s  %s  %s%s %ss%s\033[K' "$LIME$BOLD" "$n" "$total" "$RST" "$label" "$TEAL" "${F[i % 10]}" "$((SECONDS - t0))" "$RST"
      i=$((i + 1)); sleep 0.08
    done
    wait "$pid"; rc=$?
    printf '\033[?25h'
  else
    ( "$@" ) >>"$LOG" 2>&1; rc=$?
  fi
  if [ "$rc" -eq 0 ]; then
    printf '\r  %s✔ %s/%s%s  %s  %s%ss%s\033[K\n' "$LIME$BOLD" "$n" "$total" "$RST" "$label" "$DIM" "$((SECONDS - t0))" "$RST"
  else
    printf '\r  %s✘ %s/%s%s  %s\033[K\n' "$RED$BOLD" "$n" "$total" "$RST" "$label"
    echo; tail -n 12 "$LOG" | sed "s/^/    ${DIM}/; s/\$/${RST}/"
    die "this step failed"
  fi
}

# ── checks ────────────────────────────────────────────────────────────────────
[ "$(id -u)" -eq 0 ] || { echo "Run as root:  sudo bash install.sh"; exit 1; }
[ -f "$SRC_DIR/vps_bot_proot.py" ] || { echo "vps_bot_proot.py not found next to install.sh ($SRC_DIR)"; exit 1; }

[ "$TTY" = 1 ] && clear
banner

# ── 0. do you want it? ────────────────────────────────────────────────────────
if [ "${INSTALL_BOT:-}" != "yes" ]; then
  yn "Do you want to install the Jazz Bot on this VPS?" || { echo; echo "  ${DIM}Nothing was installed.${RST}"; echo; exit 0; }
  echo
fi

# ── 0b. where should the bot live? ───────────────────────────────────────────
if [ -z "$APP_DIR" ]; then
  echo "  ${BOLD}Where should the bot be installed?${RST}"
  echo "    ${LIME}1${RST}  /opt/jazzsharebot"
  echo "    ${LIME}2${RST}  /root/jazzsharebot"
  while :; do
    PICK="$(ask "Choose 1 or 2" "1")"
    case "$PICK" in
      1) APP_DIR=/opt/jazzsharebot; break ;;
      2) APP_DIR=/root/jazzsharebot; break ;;
      *) echo "  ${RED}Please type 1 or 2.${RST}"; [ -r /dev/tty ] || { APP_DIR=/opt/jazzsharebot; break; } ;;
    esac
  done
  echo
fi

# ── 1. configuration (asked up front, so the long part runs unattended) ──────
ENV_FILE="$APP_DIR/.env"
KEEP_ENV=0
if [ -f "$ENV_FILE" ] && [ -z "${DISCORD_TOKEN:-}" ]; then
  KEEP_ENV=1
  PM2N="${PM2_NAME:-$(cat "$APP_DIR/pm2.name" 2>/dev/null || true)}"; PM2N="${PM2N:-jazzsharebot}"
  echo "  ${DIM}Found an existing config at $ENV_FILE - keeping it.${RST}"
  echo
else
  TOKEN="${DISCORD_TOKEN:-}"
  [ -n "$TOKEN" ] || TOKEN="$(ask "Discord bot token ${DIM}(from the developer portal)${RST}")"
  [ -n "$TOKEN" ] || die "A Discord bot token is required"
  PFX="${PREFIX:-}";        [ -n "$PFX" ]    || PFX="$(ask "Command prefix" "2")"
  ADMINS="${ADMIN_IDS:-}";  [ -n "$ADMINS" ] || ADMINS="$(ask "Admin user ID(s) ${DIM}(comma separated)${RST}")"
  echo "  ${DIM}Host name = the 'Host:' line neofetch shows inside every VPS${RST}"
  HOSTN="${HOST_NAME:-}";   [ -n "$HOSTN" ]  || HOSTN="$(ask "Host name" "KlyroCloud")"
  echo "  ${DIM}Server name = replaces KlyroCloud in the bot and in every VPS hostname${RST}"
  SRVN="${SERVER_NAME:-}";  [ -n "$SRVN" ]   || SRVN="$(ask "Server name" "KlyroCloud")"
  PM2N="${PM2_NAME:-}";     [ -n "$PM2N" ]   || PM2N="$(ask "pm2 process name" "jazzsharebot")"
  echo
  TLEN=${#TOKEN}
  echo "  ${LIME}${BOLD}Summary${RST}"
  printf '    %s%-12s%s %s••••••••%s  %s(%s characters)%s\n' "$DIM" "Bot token" "$RST" "${TOKEN:0:6}" "$RST" "$DIM" "$TLEN" "$RST"
  printf '    %s%-12s%s %s\n' "$DIM" "Prefix" "$RST" "$PFX"
  printf '    %s%-12s%s %s\n' "$DIM" "Admins" "$RST" "${ADMINS:-none}"
  printf '    %s%-12s%s %s\n' "$DIM" "Host name" "$RST" "$HOSTN"
  printf '    %s%-12s%s %s\n' "$DIM" "Server name" "$RST" "$SRVN"
  printf '    %s%-12s%s %s\n' "$DIM" "pm2 name" "$RST" "$PM2N"
  printf '    %s%-12s%s %s\n' "$DIM" "Install dir" "$RST" "$APP_DIR"
  echo
  if [ "${INSTALL_BOT:-}" != "yes" ]; then
    yn "Install with these settings?" || { echo; echo "  ${DIM}Nothing was installed.${RST}"; echo; exit 0; }
    echo
  fi
fi

# ── 2. install ────────────────────────────────────────────────────────────────
install_packages() {
  set -e
  if command -v apt-get >/dev/null 2>&1; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    apt-get install -y -qq python3 python3-pip python3-venv curl ca-certificates tar gzip procps fonts-dejavu-core
    command -v npm >/dev/null 2>&1 || apt-get install -y -qq nodejs npm
    if ! command -v proot >/dev/null 2>&1; then
      if ! apt-get install -y -qq proot; then
        case "$(uname -m)" in
          x86_64|amd64) curl -fsSL "https://proot.gitlab.io/proot/bin/proot" -o /usr/local/bin/proot && chmod +x /usr/local/bin/proot ;;
          *) echo "no proot build for $(uname -m): install proot manually"; exit 1 ;;
        esac
      fi
    fi
  elif command -v dnf >/dev/null 2>&1; then
    dnf install -y -q python3 python3-pip curl tar gzip procps-ng proot dejavu-sans-fonts nodejs npm
  elif command -v apk >/dev/null 2>&1; then
    apk add --no-cache python3 py3-pip curl tar gzip procps proot ttf-dejavu nodejs npm
  else
    echo "unsupported system (need apt, dnf or apk)"; exit 1
  fi
  command -v proot >/dev/null 2>&1
  command -v pm2 >/dev/null 2>&1 || npm install -g pm2
  command -v pm2 >/dev/null 2>&1
}

copy_bot() {
  set -e
  mkdir -p "$APP_DIR" "$DATA_DIR"
  if [ "$SRC_DIR" != "$APP_DIR" ]; then
    cp -f "$SRC_DIR/vps_bot_proot.py" "$APP_DIR/vps_bot_proot.py"
    cp -f "$SRC_DIR/icon_art.py" "$APP_DIR/icon_art.py"
    if [ -d "$SRC_DIR/assets" ]; then
      mkdir -p "$APP_DIR/assets"
      cp -rf "$SRC_DIR/assets/." "$APP_DIR/assets/"
    fi
  fi
}

python_env() {
  set -e
  [ -x "$APP_DIR/venv/bin/python" ] || python3 -m venv "$APP_DIR/venv"
  "$APP_DIR/venv/bin/pip" install -q --upgrade pip
  "$APP_DIR/venv/bin/pip" install -q "discord.py>=2.5" python-dotenv pillow
  "$APP_DIR/venv/bin/python" -c "import discord, dotenv, PIL"
}

write_config() {
  set -e
  if [ "$KEEP_ENV" = 1 ]; then return 0; fi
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
}

write_helpers() {
  set -e
  echo "$PM2N" > "$APP_DIR/pm2.name"
  cat > /usr/local/bin/klyrobot <<EOF
#!/usr/bin/env bash
# klyrobot start|stop|restart|status|logs|edit   (the bot runs under pm2 as "$PM2N")
APP="$APP_DIR"
NAME="$PM2N"
case "\${1:-status}" in
  start)   pm2 describe "\$NAME" >/dev/null 2>&1 && pm2 start "\$NAME" || pm2 start "\$APP/venv/bin/python" --name "\$NAME" --cwd "\$APP" --interpreter none -- vps_bot_proot.py; pm2 save >/dev/null ;;
  stop)    pm2 stop "\$NAME"; pm2 save >/dev/null ;;
  restart) pm2 restart "\$NAME" --update-env 2>/dev/null || pm2 start "\$APP/venv/bin/python" --name "\$NAME" --cwd "\$APP" --interpreter none -- vps_bot_proot.py; pm2 save >/dev/null ;;
  status)  pm2 describe "\$NAME" ;;
  logs)    pm2 logs "\$NAME" ;;
  edit)    \${EDITOR:-nano} "\$APP/.env" && echo "now run: klyrobot restart" ;;
  *)       echo "usage: klyrobot start|stop|restart|status|logs|edit" ;;
esac
EOF
  chmod +x /usr/local/bin/klyrobot
}

start_bot() {
  set -e
  # an older systemd install of this bot would fight pm2 for the same token
  if command -v systemctl >/dev/null 2>&1 && [ -f "/etc/systemd/system/${SERVICE}.service" ]; then
    systemctl disable --now "$SERVICE" >/dev/null 2>&1 || true
  fi
  pm2 delete "$PM2N" >/dev/null 2>&1 || true
  pm2 start "$APP_DIR/venv/bin/python" --name "$PM2N" --cwd "$APP_DIR" --interpreter none -- vps_bot_proot.py
  pm2 startup systemd -u root --hp /root >/dev/null 2>&1 || true      # come back after a reboot (best effort)
  pm2 save
  sleep 3
  pm2 describe "$PM2N" | grep -q online
}

step 1 6 "System packages"        install_packages
step 2 6 "Bot files"              copy_bot
step 3 6 "Python packages"        python_env
step 4 6 "Settings"               write_config
step 5 6 "klyrobot command"       write_helpers
step 6 6 "Starting the bot"       start_bot

PFX_SHOWN="$(grep -E '^PREFIX=' "$ENV_FILE" | cut -d= -f2)"

# ── 3. done ───────────────────────────────────────────────────────────────────
echo
echo "  ${LIME}${BOLD}JAZZ BOT is online.${RST}"
echo
printf '    %s%-10s%s %s\n' "$DIM" "pm2" "$RST" "$PM2N  (saved with pm2 save)"
printf '    %s%-10s%s %s\n' "$DIM" "folder" "$RST" "$APP_DIR"
printf '    %s%-10s%s %s\n' "$DIM" "settings" "$RST" "$ENV_FILE"
printf '    %s%-10s%s %s\n' "$DIM" "manage" "$RST" "klyrobot status | logs | restart | stop | edit"
echo
echo "  In Discord, type ${LIME}${PFX_SHOWN}help${RST} to get started."
echo
