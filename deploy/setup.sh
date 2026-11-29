#!/usr/bin/env bash
# First-time setup of a KronVenue server (Ubuntu 24.04 on Hetzner Cloud). Safe to run again.
#
#   sudo bash /srv/kronvenue/deploy/setup.sh --domain kronvenue.ro [--mode pilot|production]
#
# pilot: test mode, fake payments, for demos and phone tests only. production: real mode (paid checkout answers 503
# until a payment provider is connected). The first run defaults to pilot; a later run keeps the current mode unless
# --mode is given. Full guide: docs/DEPLOY.md.
#
# What it does: system packages (python3, gunicorn, caddy, sqlite3, rsync, ufw, unattended-upgrades), time zone
# Europe/Bucharest, the kronvenue system user and its folders, /etc/kronvenue/env with a new random master secret (only
# the first time), the Caddy site with automatic HTTPS (an edited Caddyfile for the same domain is kept), the systemd
# service and timers, the firewall (22, 80, 443), and, when root already logs in with an SSH key, it turns SSH password
# logins off. It never prints the secret.
set -euo pipefail

APP=/srv/kronvenue
DOMAIN=""
MODE=""
while [ $# -gt 0 ]; do
  case "$1" in
    --domain) DOMAIN="${2:-}"; shift 2 ;;
    --mode)   MODE="${2:-}"; shift 2 ;;
    -h|--help) sed -n '2,15p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

say() { printf '\n== %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
health() { curl -fsS http://127.0.0.1:8000/healthz >/dev/null 2>&1; }

[ "$(id -u)" -eq 0 ] || die "run it with sudo"
[ -f "$APP/kronvenue/api.py" ] || die "clone the repository to $APP first (docs/DEPLOY.md, step 3)"
DOMAIN="$(printf '%s' "$DOMAIN" | tr 'A-Z' 'a-z')"
printf '%s' "$DOMAIN" | grep -Eq '^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}$' \
  || die "--domain needs a domain name such as kronvenue.ro (no https://, no slash)"
case "$MODE" in
  "") APP_ENV="" ;;
  pilot) APP_ENV=test ;;
  production) APP_ENV=production ;;
  *) die "--mode is pilot or production" ;;
esac
if [ -r /etc/os-release ]; then
  . /etc/os-release
  [ "${ID:-}" = "ubuntu" ] && [ "${VERSION_ID:-}" = "24.04" ] || echo "warning: tested on Ubuntu 24.04, this is ${PRETTY_NAME:-unknown}"
fi

say "System packages"
export DEBIAN_FRONTEND=noninteractive
APT="apt-get -o DPkg::Lock::Timeout=300"   # a new server may still be running its first updates
$APT update -q
$APT install -y -q python3 gunicorn caddy git sqlite3 rsync ufw unattended-upgrades openssl curl
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' || die "Python 3.12 or newer is needed"
cat > /etc/apt/apt.conf.d/20auto-upgrades <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
EOF
timedatectl set-timezone Europe/Bucharest || echo "warning: could not set the time zone"

say "User and folders"
if ! id kronvenue >/dev/null 2>&1; then
  useradd --system --home-dir /var/lib/kronvenue --shell /usr/sbin/nologin kronvenue
fi
install -d -o kronvenue -g kronvenue -m 0750 /var/lib/kronvenue /var/lib/kronvenue/media /var/lib/kronvenue/outbox
install -d -o root -g root -m 0700 /var/backups/kronvenue       # backups hold every buyer's data: root only
install -d -o root -g kronvenue -m 0750 /etc/kronvenue
chmod -R a+rX "$APP"

say "Settings (/etc/kronvenue/env)"
ENVF=/etc/kronvenue/env
if [ ! -f "$ENVF" ]; then
  [ -n "$APP_ENV" ] || APP_ENV=test
  SECRET="$(openssl rand -hex 32)"
  sed -e "s|__SECRET__|$SECRET|" -e "s|__ENV__|$APP_ENV|" -e "s|__DOMAIN__|$DOMAIN|g" "$APP/deploy/env.template" > "$ENVF"
  unset SECRET
  echo "created with a new random TICKET_MASTER_SECRET: copy it to your password manager (sudo cat $ENVF)"
else
  sed -i -e "s|^KRONVENUE_BASE_URL=.*|KRONVENUE_BASE_URL=https://$DOMAIN|" "$ENVF"
  if [ -n "$APP_ENV" ]; then
    sed -i -e "s|^KRONVENUE_ENV=.*|KRONVENUE_ENV=$APP_ENV|" "$ENVF"
  fi
  echo "kept the existing file and its secret; KRONVENUE_BASE_URL=https://$DOMAIN"
fi
chown root:kronvenue "$ENVF"
chmod 0640 "$ENVF"
CURRENT_ENV="$(sed -n 's/^KRONVENUE_ENV=//p' "$ENVF" | tail -n 1)"
echo "mode: KRONVENUE_ENV=$CURRENT_ENV ($([ "$CURRENT_ENV" = test ] && echo pilot || echo production))"

say "Caddy (HTTPS for $DOMAIN and www.$DOMAIN)"
CADDYF=/etc/caddy/Caddyfile
MARK="# managed by KronVenue deploy/setup.sh"
if [ -f "$CADDYF" ] && grep -qF "$MARK" "$CADDYF" && grep -q "^$DOMAIN {" "$CADDYF"; then
  echo "kept $CADDYF (already set up for $DOMAIN; your edits, such as a pilot password, stay)"
else
  if [ -f "$CADDYF" ]; then
    cp -p "$CADDYF" "$CADDYF.bak-$(date +%Y%m%d-%H%M%S)"
    grep -qF "$MARK" "$CADDYF" && echo "note: the domain changed; re-apply any edit of the old file (saved as $CADDYF.bak-*)"
  fi
  sed -e "s|__DOMAIN__|$DOMAIN|g" "$APP/deploy/Caddyfile.template" > "$CADDYF"
fi
caddy validate --config "$CADDYF" --adapter caddyfile
systemctl enable caddy >/dev/null
systemctl restart caddy

say "Service"
install -m 0644 "$APP"/deploy/systemd/*.service "$APP"/deploy/systemd/*.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable kronvenue.service >/dev/null
systemctl restart kronvenue.service
for _ in $(seq 1 20); do
  if health; then echo "the app answers on 127.0.0.1:8000"; break; fi
  sleep 1
done
health || die "the app does not answer: journalctl -u kronvenue -n 50"
# The mail sender: it stops at once by itself while SMTP is not set (docs/DEPLOY.md, step 8).
systemctl enable kronvenue-mail.service >/dev/null
systemctl restart kronvenue-mail.service || echo "warning: the mail sender did not start: journalctl -u kronvenue-mail -n 20"

say "Timers (backup, CRM webhooks, daily notices, data retention report; the optional ones stay off, docs/DEPLOY.md step 12)"
systemctl enable --now kronvenue-backup.timer kronvenue-webhooks.timer kronvenue-notify.timer kronvenue-retention.timer

say "Firewall"
ufw allow OpenSSH >/dev/null
ufw allow 80/tcp >/dev/null
ufw allow 443/tcp >/dev/null
ufw --force enable >/dev/null
ufw status | sed -n '1,12p'

say "SSH"
if [ -s /root/.ssh/authorized_keys ]; then
  cat > /etc/ssh/sshd_config.d/10-kronvenue.conf <<'EOF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin prohibit-password
EOF
  if sshd -t; then
    systemctl reload ssh || systemctl reload sshd || true
    echo "password logins are off (SSH keys only)"
  else
    rm -f /etc/ssh/sshd_config.d/10-kronvenue.conf
    echo "warning: sshd rejected the change, nothing was changed"
  fi
else
  echo "warning: root has no SSH key, password logins stay on (add a key in the Hetzner console, then run this again)"
fi

cat <<EOF

Done. KRONVENUE_ENV=$CURRENT_ENV.
Next (docs/DEPLOY.md):
  - open https://$DOMAIN (the certificate comes in a minute once DNS points here)
  - copy TICKET_MASTER_SECRET to your password manager:  sudo cat $ENVF
  - create your superuser:  sudo bash $APP/deploy/kv scripts/admin.py create-superuser --email YOU --yes
  - off-site backups to a Storage Box: step 7 of the guide
  - e-mail over SMTP (tickets, confirmations): step 8 of the guide
EOF
