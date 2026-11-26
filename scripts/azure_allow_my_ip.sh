#!/usr/bin/env bash
# Allow SSH to the Azure VM from this computer's current public IP, and only from it.
# Run it when your home IP changes (SSH then times out). Needs 'az login'.
set -euo pipefail
source "$(dirname "$0")/azure_env.sh"

ip=""
for url in https://api.ipify.org https://ifconfig.me/ip https://icanhazip.com; do
  ip=$(curl -fsS --max-time 10 "$url" 2>/dev/null | tr -d '[:space:]') && [ -n "$ip" ] && break
done
if ! [[ "$ip" =~ ^[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}$ ]]; then
  echo "Could not find this computer's public IPv4 address." >&2
  exit 1
fi

current=$(az network nsg rule show -g "$RG" --nsg-name "$NSG" -n "$SSH_RULE" \
  --query sourceAddressPrefix -o tsv 2>/dev/null) || {
  echo "Could not read the SSH rule $SSH_RULE in $NSG. Are you logged in? Run 'az login'." >&2
  exit 1
}

if [ "$current" = "$ip/32" ]; then
  echo "SSH is already allowed from $ip. Nothing to change."
  exit 0
fi

echo "Updating the SSH rule: $current -> $ip/32"
az network nsg rule update -g "$RG" --nsg-name "$NSG" -n "$SSH_RULE" \
  --source-address-prefixes "$ip/32" --query provisioningState -o tsv
echo "Done. SSH (port 22) is now allowed only from $ip."
