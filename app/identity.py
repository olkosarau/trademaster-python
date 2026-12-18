import hashlib
import hmac
import json
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import HTTPException
from . import storage


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def verify_launch(raw, token, now=None):
    invalid = HTTPException(401, "Закройте кабинет и откройте его заново из меню бота.")
    if not token:
        raise HTTPException(503, "Вход через Telegram ещё не настроен.")
    try:
        pairs = parse_qsl(raw, strict_parsing=True, keep_blank_values=True, max_num_fields=32)
        fields = dict(pairs)
        if len(fields) != len(pairs) or any("\n" in v or "\n" in k for k,v in pairs):
            raise invalid
        supplied = fields.pop("hash")
        data = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
        secret = hmac.digest(b"WebAppData", token.encode(), "sha256")
        expected = hmac.new(secret, data.encode(), hashlib.sha256).hexdigest()
        if not re.fullmatch("[a-f0-9]{64}", supplied) or not hmac.compare_digest(expected, supplied):
            raise invalid
        age = (time.time() if now is None else now) - int(fields["auth_date"])
        user = json.loads(fields["user"])
        if not -15 <= age <= 300 or type(user["id"]) is not int or not 0 < user["id"] < 2**63:
            raise invalid
        return user["id"], supplied
    except (ValueError, TypeError, KeyError, UnicodeError):
        raise invalid from None


def login(raw, bot_id=None):
    if bot_id is None:
        tg_id, launch = verify_launch(raw, os.getenv("TELEGRAM_BOT_TOKEN", ""))
    token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    with storage.connect() as conn:
        if bot_id is not None:
            row = conn.execute("""SELECT b.user_id,u.telegram_id,b.nonce,b.token_enc FROM personal_bots b
                JOIN users u ON u.id=b.user_id WHERE b.bot_id=%s """,(bot_id,)).fetchone()
            if not row:
                raise HTTPException(401, "Личный бот отключён.")
            owner, owner_tg, nonce, cipher = row
            conn.execute("SELECT id FROM users WHERE id=%s FOR UPDATE",(owner,))
            current = conn.execute("SELECT token_enc FROM personal_bots WHERE bot_id=%s AND user_id=%s",
                                   (bot_id,owner)).fetchone()
            if not current or current[0] != cipher:
                raise HTTPException(401, "Подключение бота изменилось.")
            tg_id, launch = verify_launch(raw, unseal(nonce,cipher,f"{owner}:bot:{bot_id}"))
            if tg_id != owner_tg:
                raise HTTPException(403, "Этот бот открывает только кабинет владельца.")
        conn.execute("DELETE FROM used_launches WHERE expires_at < now()")
        conn.execute("DELETE FROM user_sessions WHERE expires_at < now()")
        if not conn.execute("""INSERT INTO used_launches VALUES (%s,%s)
            ON CONFLICT DO NOTHING RETURNING digest""", (launch, now+timedelta(minutes=6))).fetchone():
            raise HTTPException(401, "Этот вход уже использован. Переоткройте кабинет из Telegram.")
        uid, blocked = conn.execute("""INSERT INTO users(telegram_id,last_active_at) VALUES (%s,now())
            ON CONFLICT(telegram_id) DO UPDATE SET last_active_at=now()
            RETURNING id,is_blocked""", (tg_id,)).fetchone()
        if blocked:
            raise HTTPException(403, "Доступ приостановлен.")
        storage.ensure_paper(conn, uid)
        conn.execute("INSERT INTO user_sessions(digest,user_id,expires_at,source_bot) VALUES (%s,%s,%s,%s)",
                     (digest(token), uid, now+timedelta(hours=8),bot_id))
    return {"access_token": token}


def session(token):
    if not re.fullmatch("[A-Za-z0-9_-]{43}", token):
        raise HTTPException(401, "Требуется вход через Telegram.")
    with storage.connect() as conn:
        row = conn.execute("""SELECT u.id,u.telegram_id FROM user_sessions s JOIN users u ON u.id=s.user_id
            WHERE s.digest=%s AND s.expires_at>now() AND NOT u.is_blocked""", (digest(token),)).fetchone()
    if not row:
        raise HTTPException(401, "Сессия истекла. Переоткройте кабинет.")
    return row


def vault():
    key = os.environ.get("KEY_ENCRYPTION_SECRET", "")
    if not re.fullmatch("[a-fA-F0-9]{64}", key):
        raise HTTPException(503, "Хранилище ключей не настроено.")
    return AESGCM(bytes.fromhex(key))


def seal(value, context):
    nonce = os.urandom(12)
    return nonce, vault().encrypt(nonce, value.encode(), context.encode())


def unseal(nonce, cipher, context):
    return vault().decrypt(bytes(nonce), bytes(cipher), context.encode()).decode()


def admin_telegram_ids():
    """Администраторы: ADMIN_TELEGRAM_IDS и владелец системы (LIVE_OWNER_TELEGRAM_ID)."""
    raw = ",".join((os.getenv("ADMIN_TELEGRAM_IDS", ""), os.getenv("LIVE_OWNER_TELEGRAM_ID", "")))
    return {int(x) for x in re.findall(r"\d{1,19}", raw)}


def is_admin(conn, uid, telegram_id):
    if telegram_id in admin_telegram_ids():
        return True
    row = conn.execute("SELECT is_admin FROM users WHERE id=%s", (uid,)).fetchone()
    return bool(row and row[0])
