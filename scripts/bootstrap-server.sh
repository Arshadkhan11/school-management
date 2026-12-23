#!/usr/bin/env bash
# Idempotent bootstrap for a fresh Ubuntu DigitalOcean droplet (2 GB).
# Run as root once. Does not create cloud resources or touch DNS/certs.
set -euo pipefail

DEPLOY_USER="${DEPLOY_USER:-deploy}"
SSH_PUBKEY="${SSH_PUBKEY:?Set SSH_PUBKEY to the full public key line}"
SSH_ALLOW_IP="${SSH_ALLOW_IP:?Set SSH_ALLOW_IP to your public IP (CIDR ok, e.g. 1.2.3.4/32)}"
# 1 = let GitHub Actions deploy over SSH (keys only). 0 = SSH from your address only.
ALLOW_GITHUB_DEPLOY="${ALLOW_GITHUB_DEPLOY:-0}"
APP_DIR="${APP_DIR:-/opt/karobapaar}"
ENV_DIR="${ENV_DIR:-/etc/karobapaar}"

log() { printf '==> %s\n' "$*"; }

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Run as root." >&2
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive

log "Unattended upgrades and base packages"
apt-get update -y
apt-get install -y --no-install-recommends \
  ca-certificates curl gnupg ufw fail2ban unattended-upgrades \
  apt-transport-https software-properties-common jq openssl

dpkg-reconfigure -f noninteractive unattended-upgrades || true
cat >/etc/apt/apt.conf.d/20auto-upgrades <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
EOF

log "Swap (2 GB) if missing"
if ! swapon --show | grep -q .; then
  fallocate -l 2G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=2048
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  grep -q '/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >>/etc/fstab
  log "Created and enabled /swapfile"
else
  log "Swap already present"
fi

log "Deploy user ${DEPLOY_USER}"
if ! id "$DEPLOY_USER" >/dev/null 2>&1; then
  adduser --disabled-password --gecos "" "$DEPLOY_USER"
  log "Created user ${DEPLOY_USER}"
fi
install -d -m 700 -o "$DEPLOY_USER" -g "$DEPLOY_USER" "/home/${DEPLOY_USER}/.ssh"
AUTH_KEYS="/home/${DEPLOY_USER}/.ssh/authorized_keys"
touch "$AUTH_KEYS"
chmod 600 "$AUTH_KEYS"
chown "$DEPLOY_USER:$DEPLOY_USER" "$AUTH_KEYS"
if ! grep -qxF "$SSH_PUBKEY" "$AUTH_KEYS"; then
  echo "$SSH_PUBKEY" >>"$AUTH_KEYS"
  log "Installed SSH public key for ${DEPLOY_USER}"
else
  log "SSH public key already present"
fi

log "SSH: keys only, no password login"
SSHD="/etc/ssh/sshd_config"
sed -i 's/^#\?PasswordAuthentication.*/PasswordAuthentication no/' "$SSHD"
sed -i 's/^#\?PermitRootLogin.*/PermitRootLogin no/' "$SSHD"
sed -i 's/^#\?PubkeyAuthentication.*/PubkeyAuthentication yes/' "$SSHD"
sed -i 's/^#\?ChallengeResponseAuthentication.*/ChallengeResponseAuthentication no/' "$SSHD"
# Cloud images can add their own file that turns password login back on. The first file wins.
install -d -m 755 /etc/ssh/sshd_config.d
cat >/etc/ssh/sshd_config.d/00-karobapaar.conf <<'CONF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
PubkeyAuthentication yes
CONF
systemctl reload ssh || systemctl reload sshd || true
install -d -m 755 /run/sshd
if ! sshd -T | grep -qx 'passwordauthentication no'; then
  echo "SSH still accepts passwords. Stopping before the firewall is opened." >&2
  exit 1
fi

log "Firewall: 80/443 open; SSH from ${SSH_ALLOW_IP} (GitHub deploy: ${ALLOW_GITHUB_DEPLOY})"
ufw --force reset
ufw default deny incoming
ufw default allow outgoing
if [[ "$ALLOW_GITHUB_DEPLOY" == "1" ]]; then
  # GitHub deploys from changing addresses. Keys only, no root, and repeated tries are slowed.
  ufw limit 22/tcp
else
  ufw allow from "$SSH_ALLOW_IP" to any port 22 proto tcp
fi
ufw allow 80/tcp
ufw allow 443/tcp
ufw --force enable
ufw status verbose

log "Docker Engine + Compose plugin"
if ! command -v docker >/dev/null 2>&1; then
  curl -fsSL https://get.docker.com | sh
  log "Installed Docker"
else
  log "Docker already installed"
fi
usermod -aG docker "$DEPLOY_USER"
systemctl enable --now docker

log "App directories"
install -d -m 755 -o "$DEPLOY_USER" -g "$DEPLOY_USER" "$APP_DIR"
# The deploy user edits these files and updates APP_IMAGE on every deploy.
install -d -m 700 -o "$DEPLOY_USER" -g "$DEPLOY_USER" "$ENV_DIR"
install -d -m 700 -o "$DEPLOY_USER" -g "$DEPLOY_USER" "${ENV_DIR}/certs"
# Placeholder env if missing (operator fills secrets).
if [[ ! -f "${ENV_DIR}/staging.env" ]]; then
  install -m 600 -o "$DEPLOY_USER" -g "$DEPLOY_USER" /dev/null "${ENV_DIR}/staging.env"
  log "Created empty ${ENV_DIR}/staging.env — copy values from .env.staging.example"
fi

log "Log rotation for Docker json-file is set in docker-compose.yml"
log "Bootstrap complete."
cat <<EOF

Next on this host:
  1. Place Cloudflare origin cert/key in ${ENV_DIR}/certs/origin.pem and origin.key
  2. Fill ${ENV_DIR}/staging.env from the repo's .env.staging.example
  3. Clone or copy the compose project into ${APP_DIR}
  4. First deploy via GitHub Actions (or docker compose pull && up -d)

Printed actions: packages, swap, user+SSH key, sshd hardening, ufw, docker, dirs.
EOF
