#!/usr/bin/env bash
# Update the Azure VM to the latest code on GitHub: git pull, install requirements,
# refresh the systemd unit and cron file if they changed, restart the service.
#
# The VM pulls from GitHub, not from this computer, so push your commits first.
set -euo pipefail
cd "$(dirname "$0")/.."
source scripts/azure_env.sh

if git rev-parse --abbrev-ref '@{u}' >/dev/null 2>&1; then
  git fetch -q || true
  ahead=$(git rev-list --count '@{u}..HEAD')
  if [ "$ahead" -gt 0 ]; then
    echo "Warning: $ahead local commit(s) are not on GitHub yet, so the VM won't get them."
    echo "Run 'git push' first, then deploy again."
  fi
fi

vm_ssh 'bash -s' <<'REMOTE'
set -euo pipefail
APP=/opt/exam-alert
as_app() { sudo -u examalert -H "$@"; }

echo "== git pull"
before=$(as_app git -C "$APP" rev-parse --short HEAD)
as_app git -C "$APP" pull --ff-only -q
after=$(as_app git -C "$APP" rev-parse --short HEAD)
echo "$before -> $after  $(as_app git -C "$APP" log -1 --format=%s)"

echo "== pip install -r requirements.txt"
as_app "$APP/venv/bin/pip" install -q -r "$APP/requirements.txt"

echo "== systemd unit and cron file"
if ! sudo cmp -s "$APP/deploy/exam-alert.service" /etc/systemd/system/exam-alert.service; then
  sudo install -m 644 "$APP/deploy/exam-alert.service" /etc/systemd/system/exam-alert.service
  sudo systemctl daemon-reload
  echo "service unit updated"
fi
if ! sudo cmp -s "$APP/deploy/exam-alert.cron" /etc/cron.d/exam-alert; then
  sudo install -m 644 "$APP/deploy/exam-alert.cron" /etc/cron.d/exam-alert
  echo "cron file updated"
fi

echo "== restart"
sudo systemctl restart exam-alert
sleep 8
state=$(systemctl is-active exam-alert || true)
echo "service: $state"
sudo env TZ=Asia/Kolkata journalctl -u exam-alert -n 12 --no-pager -o short-iso
[ "$state" = active ]
REMOTE
