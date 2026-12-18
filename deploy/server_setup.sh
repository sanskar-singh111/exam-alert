#!/usr/bin/env bash
# Sets up an Ubuntu 24.04 LTS server to run exam-alert. Safe to run again.
#
#   sudo bash deploy/server_setup.sh
#
# The first run creates a deploy key for the app user and stops if GitHub does
# not accept it yet: add the printed key to the repository as a read-only deploy
# key, then run the script again. It clones the code, creates the venv, and
# installs the systemd service (enabled for boot, NOT started) and the daily
# database backup. It never touches .env or the database.
set -euo pipefail

APP_USER=examalert
APP_HOME=/home/$APP_USER
APP_DIR=/opt/exam-alert
REPO=${REPO:-git@github.com:sanskar-singh111/exam-alert.git}
# The service unit, cron file and backup script are installed from the folder
# this script is in (deploy/ in the repository).
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

[ "$(id -u)" -eq 0 ] || { echo "Run this as root: sudo bash $0"; exit 1; }
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a
as_app() { sudo -u "$APP_USER" -H "$@"; }

echo "== Packages"
apt-get update -q
apt-get -y -q -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold upgrade
apt-get install -y -q python3-venv git sqlite3 unattended-upgrades cron curl

echo "== Automatic security updates"
cat > /etc/apt/apt.conf.d/20auto-upgrades <<'CONF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
APT::Periodic::AutocleanInterval "7";
CONF
cat > /etc/apt/apt.conf.d/52exam-alert-reboot <<'CONF'
// Reboot only when an update needs it (e.g. a new kernel), at 22:00 UTC = 03:30 IST.
// exam-alert starts again on boot.
Unattended-Upgrade::Automatic-Reboot "true";
Unattended-Upgrade::Automatic-Reboot-Time "22:00";
CONF
systemctl enable --now unattended-upgrades >/dev/null

echo "== Swap (1 GiB; the VM has only 1 GiB of RAM)"
if ! swapon --show=NAME --noheadings | grep -qx /swapfile; then
  if [ ! -f /swapfile ]; then
    fallocate -l 1G /swapfile
    chmod 600 /swapfile
    mkswap /swapfile >/dev/null
  fi
  swapon /swapfile
fi
grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab

echo "== Journal size limit"
mkdir -p /etc/systemd/journald.conf.d
printf '[Journal]\nSystemMaxUse=200M\nMaxRetentionSec=1month\n' > /etc/systemd/journald.conf.d/exam-alert.conf
systemctl restart systemd-journald

echo "== App user ($APP_USER, no login shell)"
id "$APP_USER" >/dev/null 2>&1 ||
  useradd --system --create-home --home-dir "$APP_HOME" --shell /usr/sbin/nologin "$APP_USER"
install -d -m 700 -o "$APP_USER" -g "$APP_USER" "$APP_HOME/.ssh"

echo "== GitHub host keys and deploy key"
# Host keys come from GitHub's API over HTTPS, so the first SSH connection is verified.
curl -fsSL https://api.github.com/meta |
  python3 -c 'import json, sys; [print("github.com", k) for k in json.load(sys.stdin)["ssh_keys"]]' \
  > "$APP_HOME/.ssh/known_hosts"
chown "$APP_USER:$APP_USER" "$APP_HOME/.ssh/known_hosts"
chmod 644 "$APP_HOME/.ssh/known_hosts"
[ -f "$APP_HOME/.ssh/id_ed25519" ] ||
  as_app ssh-keygen -q -t ed25519 -N '' -C "exam-alert-vm-deploy" -f "$APP_HOME/.ssh/id_ed25519"

echo "== Code in $APP_DIR"
install -d -m 750 -o "$APP_USER" -g "$APP_USER" "$APP_DIR"
if [ ! -d "$APP_DIR/.git" ]; then
  if ! as_app git ls-remote "$REPO" >/dev/null 2>&1; then
    echo
    echo "GitHub does not accept the deploy key yet. Add this public key to the repository"
    echo "as a deploy key WITHOUT write access, then run this script again:"
    echo
    cat "$APP_HOME/.ssh/id_ed25519.pub"
    exit 2
  fi
  as_app git clone -q "$REPO" "$APP_DIR"
fi
install -d -m 750 -o "$APP_USER" -g "$APP_USER" "$APP_DIR/data" "$APP_DIR/logs"

echo "== Python venv"
[ -x "$APP_DIR/venv/bin/python" ] || as_app python3 -m venv "$APP_DIR/venv"
as_app "$APP_DIR/venv/bin/pip" install -q --upgrade pip
as_app "$APP_DIR/venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"

echo "== systemd service and daily backup"
install -m 644 "$HERE/exam-alert.service" /etc/systemd/system/exam-alert.service
install -m 644 "$HERE/exam-alert.cron" /etc/cron.d/exam-alert
systemctl daemon-reload
systemctl enable exam-alert >/dev/null

echo
[ -f "$APP_DIR/.env" ] || echo "Missing: $APP_DIR/.env (copy it here, owner $APP_USER, mode 600)."
echo "Done. The service starts at boot. Start it now with: sudo systemctl start exam-alert"
