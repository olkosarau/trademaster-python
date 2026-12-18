#!/usr/bin/env bash
# Ежедневная копия PostgreSQL (запускается из cron, настроенного deploy.sh). Хранит 14 последних копий.
# Копия содержит ключи Bybit только в зашифрованном виде. KEY_ENCRYPTION_SECRET из .env храните отдельно и вне сервера.
set -Eeuo pipefail
umask 077
cd -- "$(dirname -- "$0")"
mkdir -p backups
out="backups/trademaster-$(date -u +%Y%m%dT%H%M%SZ).dump"
trap 'rm -f -- "$out.part"' EXIT
docker compose exec -T db pg_dump -U trademaster -Fc trademaster >"$out.part"
[[ -s "$out.part" ]]
docker compose exec -T db pg_restore -l <"$out.part" >/dev/null
mv -- "$out.part" "$out"
ls -1t backups/trademaster-*.dump | tail -n +15 | xargs -r rm --
echo "$(date -u +%FT%TZ) backup ok: $out"
