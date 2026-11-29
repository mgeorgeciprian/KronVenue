#!/usr/bin/env bash
# Bring the server to the latest code on GitHub: backup first, then pull, reinstall the units, restart, check.
#
#   sudo bash /srv/kronvenue/deploy/update.sh
#
# The database schema upgrades itself when the app starts. The Caddyfile and /etc/kronvenue/env are not touched.
set -euo pipefail
APP=/srv/kronvenue
[ "$(id -u)" -eq 0 ] || { echo "run it with sudo" >&2; exit 2; }
cd "$APP"

echo "== Backup before the update"
if ! systemctl start kronvenue-backup.service; then
  journalctl -u kronvenue-backup.service -n 20 --no-pager -o cat || true
  echo "the backup failed, so the update stopped: fix the backup first (docs/DEPLOY.md, step 7)" >&2
  exit 1
fi
journalctl -u kronvenue-backup.service -n 3 --no-pager -o cat || true

echo "== Code"
BEFORE="$(git rev-parse HEAD)"
git pull --ff-only
AFTER="$(git rev-parse HEAD)"
if [ "$BEFORE" = "$AFTER" ]; then
  echo "already up to date ($AFTER)"
else
  git log --oneline "$BEFORE..$AFTER"
fi
chmod -R a+rX "$APP"

echo "== Service and timers"
install -m 0644 "$APP"/deploy/systemd/*.service "$APP"/deploy/systemd/*.timer /etc/systemd/system/
systemctl daemon-reload
systemctl restart kronvenue.service
systemctl enable kronvenue-mail.service >/dev/null
systemctl restart kronvenue-mail.service || echo "warning: the mail sender did not start: journalctl -u kronvenue-mail -n 20"
# The default timers (repeating this is harmless); the optional ones stay as you set them.
systemctl enable --now kronvenue-backup.timer kronvenue-webhooks.timer kronvenue-notify.timer kronvenue-retention.timer

for _ in $(seq 1 20); do
  if curl -fsS http://127.0.0.1:8000/healthz >/dev/null 2>&1; then echo "ok: the app answers"; exit 0; fi
  sleep 1
done
echo "the app does not answer: journalctl -u kronvenue -n 50" >&2
echo "to go back to the previous version: git -C $APP reset --hard $BEFORE && systemctl restart kronvenue" >&2
exit 1
