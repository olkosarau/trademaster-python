#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
cd -- "$(dirname -- "$0")"
if (( EUID != 0 )); then echo "Use sudo bash deploy.sh [your.domain]" >&2; exit 1; fi
. /etc/os-release
if [[ "$ID:$VERSION_ID" != ubuntu:24.04 ]]; then echo "Ubuntu 24.04 required" >&2; exit 1; fi
exec 9>/run/lock/trademaster-install.lock
flock -n 9 || { echo "Another install is running" >&2; exit 1; }
domain=${1:-}
if (( $# > 1 )) || [[ -n "$domain" && ! "$domain" =~ ^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$ ]]; then
    echo "Usage: sudo bash deploy.sh [your.domain]" >&2; exit 1
fi
if ! docker compose version >/dev/null 2>&1 || ! command -v curl >/dev/null; then
    apt-get update
    packages=(curl ca-certificates)
    if ! command -v docker >/dev/null; then packages+=(docker.io); fi
    if ! docker compose version >/dev/null 2>&1; then
        if dpkg-query -W -f='${Status}' docker-ce 2>/dev/null | grep -q 'install ok installed'; then
            packages+=(docker-compose-plugin)
        else
            packages+=(docker-compose-v2)
        fi
    fi
    DEBIAN_FRONTEND=noninteractive apt-get install -y "${packages[@]}"
fi
systemctl enable --now docker
# Bybit отклоняет подписанные запросы при расхождении часов больше 5 секунд.
timedatectl set-ntp true >/dev/null 2>&1 || true
for _ in $(seq 1 15); do
    [[ "$(timedatectl show -p NTPSynchronized --value 2>/dev/null)" == yes ]] && break
    sleep 2
done
if [[ "$(timedatectl show -p NTPSynchronized --value 2>/dev/null)" != yes ]]; then
    echo "WARNING: системные часы не синхронизированы по NTP; проверьте timedatectl до запуска Demo/Live." >&2
fi
if [[ ! -f .env ]]; then
    if docker volume inspect trademaster_pgdata >/dev/null 2>&1; then
        echo "Existing database volume. Restore its original .env before proceeding." >&2; exit 1
    fi
    tmp=$(mktemp .env.XXXXXX)
    trap 'rm -f -- "$tmp"' EXIT
    python3 - "$domain" >"$tmp" <<'PY'
from secrets import token_hex
import sys
for key in ("POSTGRES_PASSWORD",):
    print(f"{key}={token_hex(32)}")
print(f"DOMAIN={sys.argv[1]}")
PY
    mv -- "$tmp" .env
else
    chmod 600 .env
    saved=$(sed -n 's/^DOMAIN=//p' .env)
    if [[ -n "$domain" && "$domain" != "$saved" ]]; then
        echo "Edit DOMAIN in the existing .env, then rerun deploy.sh." >&2; exit 1
    fi
    domain=$saved
fi
if ! grep -q '^KEY_ENCRYPTION_SECRET=' .env; then
    python3 -c 'import secrets; print("KEY_ENCRYPTION_SECRET="+secrets.token_hex(32))' >> .env
fi
if ! grep -Eq '^TELEGRAM_BOT_TOKEN=.+$' .env && [[ -n "$domain" ]]; then
    read -rsp "Main TradeMaster bot token from BotFather: " bot_token
    echo
    [[ "$bot_token" =~ ^[0-9]+:[a-zA-Z0-9_-]{25,128}$ ]] || { echo "Invalid bot token"; exit 1; }
    printf 'TELEGRAM_BOT_TOKEN=%s\n' "$bot_token" >> .env
    unset bot_token
fi
compose=(docker compose)
if [[ -n "$domain" ]]; then compose+=(--profile https); fi
"${compose[@]}" config --quiet
"${compose[@]}" build api
"${compose[@]}" run --rm --no-deps api python -m unittest discover -s tests
"${compose[@]}" up -d --wait db
"${compose[@]}" up --no-deps --force-recreate --exit-code-from migrate migrate
services=(db api worker notifications)
if [[ -n "$domain" ]]; then services+=(proxy); else "${compose[@]}" --profile https rm -sf proxy; fi
"${compose[@]}" up -d --no-deps --remove-orphans --wait --wait-timeout 240 "${services[@]}"
"${compose[@]}" exec -T api python -m tests.db_smoke
"${compose[@]}" exec -T -e TM_TEST_POSTGRES=1 api python -m unittest tests.test_cabinets
curl -fsS --max-time 5 http://127.0.0.1:8000/health
if [[ -n "$domain" ]]; then
    curl -fsS --retry 15 --retry-all-errors --retry-delay 4 --max-time 8 "https://$domain/health"
    "${compose[@]}" exec -T api python -m app.providers
fi
chmod 700 backup.sh rotate-key.sh 2>/dev/null || true
printf '15 3 * * * root %q >>/var/log/trademaster-backup.log 2>&1\n' "$PWD/backup.sh" >/etc/cron.d/trademaster-backup
chmod 644 /etc/cron.d/trademaster-backup
echo " TradeMaster ready"
