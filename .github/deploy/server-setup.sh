#!/usr/bin/env bash
# Idempotent bootstrap for the Ranamatch application server.
#
# Order: 2 GB swap (when the server has none) -> system packages and MySQL ->
# MySQL listening on 0.0.0.0 -> Node.js, PM2 and Nginx. The databases, users,
# grants and seed imports are created afterwards by remote-deploy.sh, from the
# values in each API's .env.
set -euo pipefail

APP_DIR="${APP_DIR:-/var/www/ranamatch}"
DEPLOY_USER="${DEPLOY_USER:-${SUDO_USER:-ubuntu}}"
NODE_MAJOR="${NODE_MAJOR:-20}"
ENABLE_TLS="${ENABLE_TLS:-1}"
case "${MYSQL_REMOTE_ACCESS:-1}" in
  1|true|TRUE|yes|on) MYSQL_REMOTE_ACCESS=1 ;;
  *) MYSQL_REMOTE_ACCESS=0 ;;
esac

log() { printf '\n==> %s\n' "$*"; }

if [[ "$(id -u)" -ne 0 ]]; then
  echo "server-setup.sh must run as root" >&2
  exit 1
fi
if ! id "$DEPLOY_USER" >/dev/null 2>&1; then
  echo "Deploy user '$DEPLOY_USER' does not exist" >&2
  exit 1
fi

if command -v cloud-init >/dev/null 2>&1; then
  cloud-init status --wait >/dev/null 2>&1 || true
fi

# ------------------------------------------------------------------------ swap
# Add a 2 GB swap file when the instance has no swap at all. It is created
# before the package installs so MySQL and native wheel builds have headroom.
if ! awk 'NR > 1 { found = 1 } END { exit !found }' /proc/swaps; then
  log "No swap found; adding 2 GB swap at /swapfile"
  if ! swapon /swapfile 2>/dev/null; then
    rm -f /swapfile
    fallocate -l 2G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=2048
    chmod 600 /swapfile
    mkswap /swapfile
    swapon /swapfile
  fi
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
else
  log "Swap already present: $(awk 'NR > 1 { kb += $3 } END { printf "%d MB", kb / 1024 }' /proc/swaps)"
fi

# ------------------------------------------------------- packages and MySQL
if command -v apt-get >/dev/null 2>&1; then
  PKG=apt
  export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a
  APT=(apt-get -y -o DPkg::Lock::Timeout=600)
  "${APT[@]}" update
  "${APT[@]}" install --no-install-recommends \
    ca-certificates curl gnupg rsync openssl tar git \
    build-essential pkg-config python3 python3-dev python3-pip python3-venv \
    default-libmysqlclient-dev nginx mysql-server mysql-client
  if [[ "$ENABLE_TLS" == 1 ]]; then
    "${APT[@]}" install --no-install-recommends certbot
  fi
elif command -v dnf >/dev/null 2>&1; then
  PKG=dnf
  dnf install -y \
    ca-certificates curl-minimal rsync openssl tar git gcc gcc-c++ make pkgconf-pkg-config \
    python3 python3-devel python3-pip nginx mariadb105-devel
  dnf install -y mariadb105-server || dnf install -y mariadb-server
  if [[ "$ENABLE_TLS" == 1 ]]; then
    dnf install -y certbot || true
  fi
else
  echo "Unsupported OS: apt-get or dnf is required" >&2
  exit 1
fi

db_service=""
for service in mysql mysqld mariadb; do
  if systemctl list-unit-files "${service}.service" 2>/dev/null | grep -q "^${service}.service"; then
    # Resolve aliases (mysqld -> mariadb) because systemctl refuses to enable them.
    db_service="$(systemctl show -p Id --value "${service}.service")"
    break
  fi
done
if [[ -z "$db_service" ]]; then
  echo "MySQL was installed but no mysql, mysqld or mariadb service exists" >&2
  exit 1
fi
systemctl enable --now "$db_service"

# Remote access: listen on every interface (0.0.0.0) instead of 127.0.0.1. The
# file sorts after the distribution's server config, so its bind-address wins.
# The application accounts for remote hosts are created by remote-deploy.sh.
db_conf_dir=""
for dir in /etc/mysql/mysql.conf.d /etc/mysql/mariadb.conf.d /etc/my.cnf.d; do
  if [[ -d "$dir" ]]; then
    db_conf_dir="$dir"
    break
  fi
done
if [[ -z "$db_conf_dir" ]]; then
  echo "Cannot find the MySQL server configuration directory" >&2
  exit 1
fi
remote_conf="$db_conf_dir/zz-ranamatch-remote.cnf"
remote_conf_body=$'# Managed by .github/deploy/server-setup.sh (MYSQL_REMOTE_ACCESS).\n[mysqld]\nbind-address = 0.0.0.0'
restart_db=0
if [[ "$MYSQL_REMOTE_ACCESS" == 1 ]]; then
  if [[ "$(cat "$remote_conf" 2>/dev/null)" != "$remote_conf_body" ]]; then
    log "Making MySQL listen on 0.0.0.0:3306"
    printf '%s\n' "$remote_conf_body" > "$remote_conf"
    chmod 644 "$remote_conf"
    restart_db=1
  fi
  if command -v ufw >/dev/null 2>&1 && [[ "$(ufw status 2>/dev/null)" == *"Status: active"* ]]; then
    ufw allow 3306/tcp
  fi
  if command -v firewall-cmd >/dev/null 2>&1 && firewall-cmd --state >/dev/null 2>&1; then
    firewall-cmd --permanent --add-port=3306/tcp
    firewall-cmd --reload
  fi
elif [[ -f "$remote_conf" ]]; then
  log "Returning MySQL to localhost only"
  rm -f "$remote_conf"
  restart_db=1
fi
if [[ "$restart_db" == 1 ]]; then
  systemctl restart "$db_service"
fi

# --------------------------------------------------- Node.js, PM2 and Nginx
current_node_major=""
if command -v node >/dev/null 2>&1; then
  current_node_major="$(node -p 'process.versions.node.split(".")[0]')"
fi
if [[ "$current_node_major" != "$NODE_MAJOR" ]]; then
  log "Installing Node.js ${NODE_MAJOR}.x"
  if [[ "$PKG" == apt ]]; then
    curl -fsSL "https://deb.nodesource.com/setup_${NODE_MAJOR}.x" | bash -
    "${APT[@]}" install nodejs
  else
    curl -fsSL "https://rpm.nodesource.com/setup_${NODE_MAJOR}.x" | bash -
    dnf install -y nodejs
  fi
fi

if ! command -v pm2 >/dev/null 2>&1; then
  log "Installing PM2"
  npm install -g pm2@latest
fi

rm -f /etc/nginx/sites-enabled/default
systemctl enable --now nginx

if command -v certbot >/dev/null 2>&1; then
  install -d -m 755 /etc/letsencrypt/renewal-hooks/deploy
  cat > /etc/letsencrypt/renewal-hooks/deploy/reload-nginx <<'EOF'
#!/usr/bin/env sh
systemctl reload nginx
EOF
  chmod 755 /etc/letsencrypt/renewal-hooks/deploy/reload-nginx
  for timer in certbot.timer certbot-renew.timer; do
    if systemctl list-unit-files "$timer" 2>/dev/null | grep -q "^${timer}"; then
      systemctl enable --now "$timer"
      break
    fi
  done
fi

install -d -m 755 /var/www
install -d -m 755 -o "$DEPLOY_USER" -g "$DEPLOY_USER" "$APP_DIR"
chown -R "$DEPLOY_USER:$DEPLOY_USER" "$APP_DIR"

log "Server setup complete (node $(node -v), python $(python3 --version 2>&1), pm2 $(pm2 -v | tail -n1), $(mysql --version))"
