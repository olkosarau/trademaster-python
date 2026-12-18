#!/usr/bin/env bash
# Замена KEY_ENCRYPTION_SECRET: sudo bash rotate-key.sh
# Останавливает api, worker, notifications; перешифровывает данные одной транзакцией; обновляет .env; запускает сервисы.
# Перед запуском сделайте копию БД (backup.sh). Копия старого .env остаётся рядом как .env.bak.<время>.
set -Eeuo pipefail
umask 077
cd -- "$(dirname -- "$0")"
if (( EUID != 0 )); then echo "Use sudo bash rotate-key.sh" >&2; exit 1; fi
[[ -f .env ]] || { echo ".env not found" >&2; exit 1; }
old=$(sed -n 's/^KEY_ENCRYPTION_SECRET=//p' .env)
[[ "$old" =~ ^[a-fA-F0-9]{64}$ ]] || { echo "KEY_ENCRYPTION_SECRET in .env is invalid" >&2; exit 1; }
new=$(python3 -c 'import secrets; print(secrets.token_hex(32))')
cp -- .env ".env.bak.$(date +%s)"
trap 'echo "Сбой. Сервисы могут быть остановлены. Прежний .env сохранён как .env.bak.*; проверьте состояние БД до запуска." >&2' ERR
profile=()
grep -Eq '^DOMAIN=.+$' .env && profile=(--profile https)
docker compose "${profile[@]}" stop api worker notifications
docker compose up -d --wait db
KEY_ENCRYPTION_SECRET="$old" NEW_KEY_ENCRYPTION_SECRET="$new" \
    docker compose run --rm --no-deps -e KEY_ENCRYPTION_SECRET -e NEW_KEY_ENCRYPTION_SECRET migrate python -m app.rotate_key
tmp=$(mktemp .env.XXXXXX)
grep -v '^KEY_ENCRYPTION_SECRET=' .env >"$tmp"
printf 'KEY_ENCRYPTION_SECRET=%s\n' "$new" >>"$tmp"
mv -- "$tmp" .env
docker compose "${profile[@]}" up -d --no-deps --wait --wait-timeout 240 api worker notifications
echo "Готово. Сохраните новый KEY_ENCRYPTION_SECRET из .env вне сервера; старые копии .env.bak.* удалите после проверки."
