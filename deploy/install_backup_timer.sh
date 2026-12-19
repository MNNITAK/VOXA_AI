#!/usr/bin/env bash
# Install the nightly backup (03:00 IST) as a systemd timer. Run it as the user
# that deploys; it asks for sudo. Run it again after backup.sh or lib.sh changed.
#
# Undo: sudo systemctl disable --now voxa-backup.timer
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

sudo install -d -m 755 /usr/local/lib/voxa
sudo install -m 755 deploy/backup.sh deploy/lib.sh /usr/local/lib/voxa/
for unit in voxa-backup.service voxa-backup.timer; do
  sed -e "s|@ROOT@|$ROOT|" -e "s|@USER@|$(id -un)|" "deploy/systemd/$unit" |
    sudo tee "/etc/systemd/system/$unit" >/dev/null
done
sudo systemctl daemon-reload
sudo systemctl enable --now voxa-backup.timer
systemctl list-timers --no-pager voxa-backup.timer
echo "Try it now: sudo systemctl start voxa-backup && ls -l $BACKUP_DIR"
