#!/usr/bin/env bash
# magical_org installer / manager
# One-line install (PostgreSQL is installed and configured automatically, no questions about it):
#   bash <(curl -fsSL https://raw.githubusercontent.com/Mahersaber2024/magical_org/main/magical_org.sh)
#
# Non-interactive install (everything optional is skipped):
#   BOT_TOKEN=123:abc ADMIN_IDS=12345 bash magical_org.sh install
# Use an existing / managed PostgreSQL instead of installing one:
#   DATABASE_URL=postgresql://user:pass@host:5432/db bash magical_org.sh install

set -uo pipefail

REPO="Mahersaber2024/magical_org"
BRANCH="main"
DIR="/opt/magical_org"
SERVICE="magical_org"
UNIT="/etc/systemd/system/${SERVICE}.service"
TARBALL="https://github.com/${REPO}/archive/refs/heads/${BRANCH}.tar.gz"
DB_NAME="magical_org"
DB_ROLE="magical"

G="\033[32m"; R="\033[31m"; Y="\033[33m"; C="\033[36m"; B="\033[1m"; N="\033[0m"
ok()   { echo -e "${G}✔${N} $*"; }
err()  { echo -e "${R}✘${N} $*" >&2; }
warn() { echo -e "${Y}!${N} $*"; }
info() { echo -e "${C}➜${N} $*"; }

have_tty() { (: </dev/tty) 2>/dev/null; }

ask() {
  local prompt="$1" var="$2" reply=""
  have_tty && { read -r -p "$prompt" reply </dev/tty || reply=""; }
  printf -v "$var" '%s' "$reply"
}

ask_secret() {
  local prompt="$1" var="$2" reply=""
  if have_tty; then
    read -r -s -p "$prompt" reply </dev/tty || reply=""
    echo
  fi
  printf -v "$var" '%s' "$reply"
}

need_root() {
  if [ "$(id -u)" -ne 0 ]; then
    err "Run as root:  sudo -i   then run the command again."
    exit 1
  fi
}

is_installed() { [ -f "$DIR/magical_org.py" ]; }
is_running() { systemctl is-active --quiet "$SERVICE" 2>/dev/null; }

# ---------------------------------------------------------------- .env helpers (other keys are never lost)
get_env() {
  local v
  v="$(grep -m1 "^$1=" "$DIR/.env" 2>/dev/null | cut -d= -f2-)"
  v="${v%\'}"; v="${v#\'}"; v="${v%\"}"; v="${v#\"}"
  printf '%s' "$v"
}

set_env() {
  local k="$1" v="$2" f="$DIR/.env" tmp
  touch "$f"; chmod 600 "$f"
  tmp="$(mktemp)"
  grep -v "^${k}=" "$f" > "$tmp" || true
  printf '%s=%s\n' "$k" "$v" >> "$tmp"
  cat "$tmp" > "$f"
  rm -f "$tmp"
}

# ---------------------------------------------------------------- system packages
install_deps() {
  info "Installing system packages"
  if command -v apt-get >/dev/null 2>&1; then
    apt-get update -y >/dev/null
    apt-get install -y python3 python3-venv python3-pip curl tar ca-certificates >/dev/null \
      || { err "apt-get could not install the base packages."; exit 1; }
  elif command -v dnf >/dev/null 2>&1; then
    dnf install -y python3 python3-pip curl tar >/dev/null || { err "dnf could not install the base packages."; exit 1; }
  else
    command -v python3 >/dev/null 2>&1 || { err "python3 not found. Install Python 3.10+ manually."; exit 1; }
    command -v curl >/dev/null 2>&1 || { err "curl not found."; exit 1; }
  fi
  python3 - <<'PY' || exit 1
import sys
if sys.version_info < (3, 10):
    sys.exit("Python 3.10+ is required, found %d.%d" % sys.version_info[:2])
PY
}

download_code() {
  info "Downloading ${REPO} (${BRANCH})"
  local tmp
  tmp="$(mktemp -d)"
  if ! curl -fsSL "$TARBALL" -o "$tmp/src.tar.gz"; then
    err "Download failed. Is the repository public and is the branch '${BRANCH}' correct?"
    rm -rf "$tmp"
    exit 1
  fi
  mkdir -p "$DIR"
  tar -xzf "$tmp/src.tar.gz" --strip-components=1 -C "$DIR" \
    --exclude='*/.env' --exclude='*/data.json' \
    --exclude='*/data.db' --exclude='*/data.db-wal' --exclude='*/data.db-shm'
  rm -rf "$tmp"
  ok "Code is in $DIR"
}

setup_venv() {
  info "Setting up Python environment"
  [ -d "$DIR/venv" ] || python3 -m venv "$DIR/venv" || { err "python3-venv is missing."; exit 1; }
  "$DIR/venv/bin/pip" install --upgrade pip >/dev/null
  "$DIR/venv/bin/pip" install -r "$DIR/requirements.txt" || { err "pip install failed."; exit 1; }
  info "Installing Chromium for the liquidation page (a few minutes the first time)"
  "$DIR/venv/bin/playwright" install --with-deps chromium >/dev/null 2>&1 \
    || warn "Chromium install failed; the liquidation button will not work. Run: $DIR/venv/bin/playwright install --with-deps chromium"
}

# ---------------------------------------------------------------- PostgreSQL (automatic)
as_pg() { (cd /tmp && runuser -u postgres -- "$@"); }

install_pg() {
  if command -v psql >/dev/null 2>&1 && { command -v pg_ctlcluster >/dev/null 2>&1 || [ -d /var/lib/pgsql ] || systemctl list-unit-files 2>/dev/null | grep -q '^postgresql'; }; then
    return 0
  fi
  info "Installing PostgreSQL"
  if command -v apt-get >/dev/null 2>&1; then
    apt-get install -y postgresql >/dev/null || { err "PostgreSQL install failed (apt-get)."; return 1; }
  elif command -v dnf >/dev/null 2>&1; then
    dnf install -y postgresql-server postgresql-contrib >/dev/null || { err "PostgreSQL install failed (dnf)."; return 1; }
    if [ ! -s /var/lib/pgsql/data/PG_VERSION ]; then
      postgresql-setup --initdb >/dev/null 2>&1 || { err "postgresql-setup --initdb failed."; return 1; }
    fi
    sed -i -E 's/^(host[[:space:]]+all[[:space:]]+all[[:space:]]+(127\.0\.0\.1\/32|::1\/128)[[:space:]]+)ident/\1scram-sha-256/' \
      /var/lib/pgsql/data/pg_hba.conf 2>/dev/null || true
  else
    err "Cannot install PostgreSQL automatically on this system. Install PostgreSQL 13+ and run:"
    err "  DATABASE_URL=postgresql://user:pass@host:5432/db bash $0 install"
    return 1
  fi
}

start_pg() {
  systemctl enable --now postgresql >/dev/null 2>&1
  local i
  for i in $(seq 1 30); do
    as_pg psql -tAc "SELECT 1" >/dev/null 2>&1 && return 0
    sleep 1
  done
  err "PostgreSQL did not start. See: systemctl status postgresql"
  return 1
}

# Sets DB_URL. The password is random and is only ever written to .env (mode 600).
setup_postgres() {
  DB_URL=""
  if [ -n "${DATABASE_URL:-}" ]; then
    DB_URL="$DATABASE_URL"
    ok "Using the DATABASE_URL you gave (no local PostgreSQL installed)"
    return 0
  fi
  info "Setting up PostgreSQL on this server (automatic)"
  install_pg || return 1
  start_pg || return 1
  local pass port
  port="$(as_pg psql -tAc 'SHOW port' 2>/dev/null | tr -d '[:space:]')"
  port="${port:-5432}"
  pass="$(head -c 48 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 28)"
  as_pg psql -v ON_ERROR_STOP=1 -v pw="$pass" -v role="$DB_ROLE" >/dev/null <<'SQL' || { err "Could not create the database role."; return 1; }
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', :'role', :'pw') WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = :'role') \gexec
SELECT format('ALTER ROLE %I PASSWORD %L', :'role', :'pw') \gexec
SQL
  if ! as_pg psql -tAc "SELECT 1 FROM pg_database WHERE datname='${DB_NAME}'" | grep -q 1; then
    as_pg createdb -O "$DB_ROLE" -E UTF8 -T template0 "$DB_NAME" || { err "Could not create the database."; return 1; }
  fi
  DB_URL="postgresql://${DB_ROLE}:${pass}@127.0.0.1:${port}/${DB_NAME}"
  ok "PostgreSQL ready (database ${DB_NAME}, role ${DB_ROLE}, port ${port})"
}

ensure_db_env() {
  [ -n "$(get_env DATABASE_URL)" ] && return 0
  warn "This version stores everything in PostgreSQL. The old data.db is NOT imported (kept on disk)."
  setup_postgres || return 1
  set_env DATABASE_URL "$DB_URL"
}

check_db() {
  info "Checking the database (connect + create / upgrade tables)"
  if (cd "$DIR" && "$DIR/venv/bin/python" store.py check); then
    ok "Database is ready"
    return 0
  fi
  err "The bot cannot use the database. Fix DATABASE_URL in $DIR/.env, or run:  bash $DIR/magical_org.sh dburl <postgresql://...>"
  return 1
}

# ---------------------------------------------------------------- .env (bot settings)
configure_env() {
  local token admins tz cur cg cgp
  token="${BOT_TOKEN:-}"; admins="${ADMIN_IDS:-}"; tz="${TIMEZONE:-}"
  cur="$(get_env BOT_TOKEN)"
  while :; do
    if [ -z "$token" ]; then
      ask "Bot token (from @BotFather)${cur:+ [Enter = keep current]}: " token
      [ -z "$token" ] && [ -n "$cur" ] && token="$cur"
    fi
    [[ "$token" =~ ^[0-9]+:[A-Za-z0-9_-]+$ ]] && break
    err "That does not look like a bot token."
    token=""
    have_tty || return 1
  done
  cur="$(get_env ADMIN_IDS)"
  while :; do
    if [ -z "$admins" ]; then
      ask "Admin Telegram user id(s), comma separated${cur:+ [Enter = keep ${cur}]}: " admins
      [ -z "$admins" ] && [ -n "$cur" ] && admins="$cur"
    fi
    admins="${admins// /}"
    [[ "$admins" =~ ^[0-9]+(,[0-9]+)*$ ]] && break
    err "Enter numeric ids like 12345 or 12345,67890."
    admins=""
    have_tty || return 1
  done
  if [ -z "$tz" ]; then
    cur="$(get_env TIMEZONE)"; cur="${cur:-Asia/Tehran}"
    ask "Timezone [${cur}]: " tz
    tz="${tz:-$cur}"
  fi
  set_env BOT_TOKEN "$token"
  set_env ADMIN_IDS "$admins"
  set_env TIMEZONE "$tz"

  cg="${COINGLASS_EMAIL:-}"; cgp="${COINGLASS_PASSWORD:-}"
  if [ -z "$cg" ] && [ -z "$(get_env COINGLASS_EMAIL)" ] && have_tty; then
    ask "CoinGlass e-mail for the liquidity heatmap (Enter = skip, can be added to .env later): " cg
    [ -n "$cg" ] && ask_secret "CoinGlass password: " cgp
  fi
  if [ -n "$cg" ] && [ -n "$cgp" ]; then
    if [[ "$cgp" == *"'"* ]]; then
      warn "A password containing ' cannot be saved by the installer. Add COINGLASS_PASSWORD to $DIR/.env by hand."
      set_env COINGLASS_EMAIL "$cg"
    else
      set_env COINGLASS_EMAIL "$cg"
      set_env COINGLASS_PASSWORD "'${cgp}'"
    fi
  fi
  ok ".env saved (other keys in it were kept)"
}

write_service() {
  cat > "$UNIT" <<UNITFILE
[Unit]
Description=magical_org Telegram signal bot
After=network-online.target postgresql.service
Wants=network-online.target postgresql.service

[Service]
Type=simple
WorkingDirectory=${DIR}
ExecStart=${DIR}/venv/bin/python ${DIR}/magical_org.py
Environment=PYTHONUNBUFFERED=1
Restart=always
RestartSec=5
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
UNITFILE
  systemctl daemon-reload
  systemctl enable "$SERVICE" >/dev/null 2>&1
  systemctl restart "$SERVICE"
  sleep 3
  if is_running; then
    ok "Service '${SERVICE}' enabled and running"
  else
    err "Service did not stay up. Last log lines:"
    journalctl -u "$SERVICE" -n 25 --no-pager
    return 1
  fi
}

do_install() {
  if is_installed; then
    err "Already installed. Use Update, or Uninstall first."
    return
  fi
  install_deps
  download_code
  setup_venv
  [ -n "$(get_env BOT_TOKEN)" ] || configure_env || exit 1
  ensure_db_env || exit 1
  check_db || exit 1
  write_service || exit 1
  echo
  ok "Installed. Open your bot in Telegram and send /start"
  echo "   Logs:  journalctl -u ${SERVICE} -f"
}

do_update() {
  is_installed || { err "Not installed yet."; return; }
  download_code
  setup_venv
  ensure_db_env || return
  check_db || return
  systemctl restart "$SERVICE"
  ok "Updated. Your .env and database were kept."
}

do_reconfigure() {
  is_installed || { err "Not installed yet."; return; }
  BOT_TOKEN=""; ADMIN_IDS=""; TIMEZONE=""
  configure_env || return
  systemctl restart "$SERVICE"
  ok "Restarted with the new settings"
}

do_dburl() {
  is_installed || { err "Not installed yet."; return; }
  local url="${1:-}"
  [ -n "$url" ] || ask "New PostgreSQL URL (postgresql://user:pass@host:5432/db), empty = local automatic: " url
  if [ -n "$url" ]; then
    DB_URL="$url"
  else
    DATABASE_URL=""
    setup_postgres || return
  fi
  set_env DATABASE_URL "$DB_URL"
  check_db || return
  systemctl restart "$SERVICE"
  ok "Database changed. The data of the previous database is not copied."
}

do_uninstall() {
  is_installed || [ -f "$UNIT" ] || { err "Nothing to uninstall."; return; }
  local yes wipe
  ask "Remove the magical_org service? [y/N]: " yes
  [[ "$yes" =~ ^[Yy]$ ]] || { info "Cancelled."; return; }
  systemctl disable --now "$SERVICE" >/dev/null 2>&1
  rm -f "$UNIT"
  systemctl daemon-reload
  ok "Service removed"
  ask "Also delete ALL files in $DIR (code, .env)? The PostgreSQL database is NOT dropped. [y/N]: " wipe
  if [[ "$wipe" =~ ^[Yy]$ ]]; then
    rm -rf "$DIR"
    ok "Everything deleted"
  else
    rm -rf "$DIR/venv"
    info "Kept $DIR (config and data). Delete it manually if you no longer need it."
  fi
}

show_status() {
  is_installed || { err "Not installed yet."; return; }
  systemctl status "$SERVICE" --no-pager -l | head -n 15
  echo
  (cd "$DIR" && "$DIR/venv/bin/python" store.py check) || true
}

show_logs() {
  is_installed || { err "Not installed yet."; return; }
  journalctl -u "$SERVICE" -n 60 --no-pager
}

menu() {
  while :; do
    local state="not installed"
    if is_installed; then
      is_running && state="${G}running${N}" || state="${Y}stopped${N}"
    fi
    echo
    echo -e "${B}========== magical_org ==========${N}"
    echo -e "Status: ${state}"
    echo "  1) Install"
    echo "  2) Update"
    echo "  3) Restart"
    echo "  4) Status (service + database)"
    echo "  5) Logs"
    echo "  6) Change token / admins / CoinGlass login"
    echo "  7) Uninstall"
    echo "  8) Change database"
    echo "  0) Exit"
    local c
    ask "Choose: " c
    case "$c" in
      1) do_install ;;
      2) do_update ;;
      3) is_installed && systemctl restart "$SERVICE" && ok "Restarted" || err "Not installed yet." ;;
      4) show_status ;;
      5) show_logs ;;
      6) do_reconfigure ;;
      7) do_uninstall ;;
      8) do_dburl ;;
      0) exit 0 ;;
      *) err "Invalid choice" ;;
    esac
  done
}

need_root
case "${1:-menu}" in
  install)   do_install ;;
  update)    do_update ;;
  uninstall) do_uninstall ;;
  dburl)     do_dburl "${2:-}" ;;
  start)     is_installed && systemctl start "$SERVICE" && ok "Started" || err "Not installed yet." ;;
  stop)      is_installed && systemctl stop "$SERVICE" && ok "Stopped" || err "Not installed yet." ;;
  restart)   is_installed && systemctl restart "$SERVICE" && ok "Restarted" || err "Not installed yet." ;;
  status)    show_status ;;
  logs)      show_logs ;;
  menu|*)    menu ;;
esac
