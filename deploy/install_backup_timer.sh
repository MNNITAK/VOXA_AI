#!/usr/bin/env bash
# Install the nightly backup (03:00 IST) as a systemd timer. Run it as the user
# that deploys; it asks for sudo. Safe to run again.
#
# Undo: sudo systemctl disable --now voxa-backup.timer
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

for unit in voxa-backup.service voxa-backup.timer; do
  sed -e "s|@ROOT@|$ROOT|" -e "s|@USER@|$(id -un)|" "deploy/systemd/$unit" |
    sudo tee "/etc/systemd/system/$unit" >/dev/null
done
sudo systemctl daemon-reload
sudo systemctl enable --now voxa-backup.timer
systemctl list-timers --no-pager voxa-backup.timer
echo "Try it now: sudo systemctl start voxa-backup && ls -l $BACKUP_DIR"
