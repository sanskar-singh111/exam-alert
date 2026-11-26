#!/usr/bin/env bash
# Is exam-alert running on the Azure VM? Shows the service state and the latest log lines.
#
#   scripts/vm_status.sh        last 30 log lines
#   scripts/vm_status.sh 100    last 100 log lines
set -euo pipefail
cd "$(dirname "$0")/.."
source scripts/azure_env.sh

lines=${1:-30}
case "$lines" in
  '' | *[!0-9]*) echo "usage: $0 [number-of-log-lines]" >&2; exit 2 ;;
esac

vm_ssh "bash -s -- $lines" <<'REMOTE'
set -uo pipefail
n=$1
export TZ=Asia/Kolkata

echo "== Service"
systemctl status exam-alert --no-pager -n 0 | sed -n '1,5p'
echo "   restarts since boot: $(systemctl show exam-alert -p NRestarts --value)"

echo "== VM"
echo "   up $(uptime -p | sed 's/^up //'); disk used $(df -h / | awk 'NR==2 {print $5}');" \
     "memory available $(free -m | awk '/^Mem/ {print $7}') MB"
if [ -f /var/run/reboot-required ]; then
  echo "   an update needs a reboot; it happens automatically at 03:30 IST"
fi

echo "== Last backup"
sudo tail -n 1 /opt/exam-alert/logs/backup.log 2>/dev/null | sed 's/^/   /' || echo "   none yet"

echo "== Last $n log lines (times in IST)"
sudo env TZ=Asia/Kolkata journalctl -u exam-alert -n "$n" --no-pager -o short-iso
REMOTE
