# Shared settings for the Azure helper scripts. Sourced by them, not run directly.

RG=rg-exam-alert
VM_NAME=vm-exam-alert
NSG=nsg-exam-alert
SSH_RULE=allow-ssh-my-ip
PUBLIC_IP_NAME=pip-exam-alert
VM_USER=azureuser
SSH_KEY=${EXAM_ALERT_SSH_KEY:-$HOME/.ssh/exam_alert_azure}

# Hide Python warnings printed by some az versions.
export PYTHONWARNINGS=ignore

# The VM's public IP (static). Set EXAM_ALERT_HOST to skip the az lookup.
vm_host() {
  if [ -n "${EXAM_ALERT_HOST:-}" ]; then
    echo "$EXAM_ALERT_HOST"
    return 0
  fi
  local ip
  ip=$(az network public-ip show -g "$RG" -n "$PUBLIC_IP_NAME" --query ipAddress -o tsv 2>/dev/null) || ip=""
  if [ -z "$ip" ]; then
    echo "Could not look up the VM's IP with az. Run 'az login', or set EXAM_ALERT_HOST=<ip>." >&2
    return 1
  fi
  echo "$ip"
}

# ssh to the VM as the admin user, e.g. vm_ssh 'uptime'.
vm_ssh() {
  local host rc
  host=$(vm_host) || return 1
  ssh -i "$SSH_KEY" -o IdentitiesOnly=yes -o ConnectTimeout=15 "$VM_USER@$host" "$@" && return 0
  rc=$?
  if [ "$rc" -eq 255 ]; then
    echo "SSH to $host failed. If your home IP changed, run scripts/azure_allow_my_ip.sh first." >&2
  fi
  return "$rc"
}
