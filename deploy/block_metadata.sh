#!/usr/bin/env bash
# Stop containers from reaching the cloud metadata server (169.254.169.254).
#
#   deploy/block_metadata.sh           install it, now and after every boot (asks for sudo)
#   deploy/block_metadata.sh apply     only add the firewall rules (as root)
#
# That server hands out the VM's Google credentials to anyone who asks over
# HTTP, so one request forged through a container would leak them. The host
# itself keeps access: the backup's upload needs it.
#
# Port 53 stays open on purpose. On GCP the same address is the DNS server, and
# without DNS no call, sign-in or certificate works.
#
# Check: deploy/smoke.sh
# Undo:  sudo systemctl disable --now voxa-block-metadata, then reboot
set -euo pipefail

if [ "${1:-}" = apply ]; then
  for protocol in tcp udp; do
    rule=(-d 169.254.169.254 -p "$protocol" ! --dport 53 -j REJECT)
    # First in the chain, ahead of anything that accepts; never twice.
    iptables -w -C DOCKER-USER "${rule[@]}" 2>/dev/null || iptables -w -I DOCKER-USER "${rule[@]}"
  done
  exit 0
fi

. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
sed "s|@ROOT@|$ROOT|" deploy/systemd/voxa-block-metadata.service |
  sudo tee /etc/systemd/system/voxa-block-metadata.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable voxa-block-metadata.service
sudo systemctl restart voxa-block-metadata.service
sudo iptables -w -S DOCKER-USER
