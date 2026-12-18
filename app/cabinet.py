import json
import re
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import Field, SecretStr
from . import identity, providers, storage
from .models import Input

router = APIRouter(prefix="/api/v1")
auth = HTTPBearer(auto_error=False)
Env = Literal["bybit_demo", "live"]


class Launch(Input):
    init_data: str = Field(min_length=1, max_length=8192)
    bot_id: int | None = Field(default=None, gt=0, lt=2**63)


class Key(Input):
    api_key: SecretStr
    api_secret: SecretStr


class Bot(Input):
    token: SecretStr


def principal(credentials: HTTPAuthorizationCredentials | None = Depends(auth)):
    if not credentials:
        raise HTTPException(401, "Откройте кабинет из Telegram.")
    return identity.session(credentials.credentials)


def missing():
    return HTTPException(404, "Запись не найдена.")


@router.post("/auth/telegram")
def login(body: Launch):
    return identity.login(body.init_data, body.bot_id)


@router.post("/auth/logout")
def logout(user=Depends(principal), credentials=Depends(auth)):
    with storage.connect() as conn:
        conn.execute("DELETE FROM user_sessions WHERE digest=%s AND user_id=%s",
                     (identity.digest(credentials.credentials), user[0]))
    return {"ok": True}


@router.get("/me")
def cabinet(user=Depends(principal)):
    with storage.connect() as conn:
        account = conn.execute("SELECT id,balance,currency FROM accounts WHERE user_id=%s AND mode='paper'",
                               (user[0],)).fetchone()
        keys = conn.execute("""SELECT env,key_hint,status,ip_restricted,expires_at,last_verified_at
            FROM api_keys WHERE user_id=%s AND status IN ('active','invalid') ORDER BY env""", (user[0],))
        items = [dict(zip(("env","hint","status","ip_restricted","expires_at","verified_at"), r)) for r in keys]
        bot = conn.execute("SELECT bot_id,username FROM personal_bots WHERE user_id=%s", (user[0],)).fetchone()
        admin = identity.is_admin(conn, user[0], user[1])
    return {"telegram_id":user[1], "is_admin":admin, "account":{"id":account[0],"balance":str(account[1]),"currency":account[2]},
            "keys":items, "bot":{"id":bot[0],"username":bot[1]} if bot else None}


@router.get("/me/accounts/{account_id}")
def own_account(account_id: int, user=Depends(principal)):
    with storage.connect() as conn:
        row = conn.execute("""SELECT id,balance,currency,mode FROM accounts
            WHERE user_id=%s AND id=%s""", (user[0],account_id)).fetchone()
    if not row:
        raise missing()
    return {"id":row[0], "balance":str(row[1]), "currency":row[2], "mode":row[3]}


@router.get("/me/trades")
def trades(user=Depends(principal), limit: int = 50, offset: int = 0):
    if not 1 <= limit <= 100 or offset < 0:
        raise HTTPException(422, "Недопустимая страница.")
    with storage.connect() as conn:
        rows = conn.execute("""SELECT id,symbol,side,mode,status FROM trades WHERE user_id=%s
            ORDER BY id DESC LIMIT %s OFFSET %s""", (user[0], limit, offset))
        return [dict(zip(("id","symbol","side","mode","status"), row)) for row in rows]


@router.get("/me/trades/{trade_id}")
def trade(trade_id: int, user=Depends(principal)):
    with storage.connect() as conn:
        row = conn.execute("""SELECT id,symbol,side,mode,status FROM trades WHERE user_id=%s AND id=%s""",
                           (user[0],trade_id)).fetchone()
    if not row:
        raise missing()
    return dict(zip(("id","symbol","side","mode","status"),row))


def ensure_key_idle(conn, uid, env):
    """Ключ среды нельзя менять, пока робот работает или есть открытые и неподтверждённые биржевые записи."""
    busy = conn.execute("""SELECT 1 FROM bot_instances b WHERE b.user_id=%s AND b.mode=%s
        AND (b.status IN ('running','paused') OR EXISTS (SELECT 1 FROM exchange_entries e
        WHERE e.bot_id=b.id AND e.state IN ('sending','accepted','open'))) LIMIT 1""", (uid, env)).fetchone()
    if busy:
        raise HTTPException(409, "Сначала остановите робота и закройте или сверьте позиции этой среды.")


def checked(secret):
    value = secret.get_secret_value()
    if not re.fullmatch(r"[!-~]{8,256}", value):
        raise HTTPException(422, "Проверьте формат реквизитов.")
    return value


@router.put("/me/bybit/{env}")
def save_key(env: Env, body: Key, user=Depends(principal)):
    key, secret = checked(body.api_key), checked(body.api_secret)
    perms, ip, expires = providers.bybit(env, key, secret)
    uid, kid = user[0], str(uuid4())
    prefix = f"{uid}:{env}:{kid}:"
    kn, ke = identity.seal(key, prefix+"key")
    sn, se = identity.seal(secret, prefix+"secret")
    with storage.connect() as conn:
        conn.execute("SELECT id FROM users WHERE id=%s FOR UPDATE", (uid,))
        ensure_key_idle(conn, uid, env)
        conn.execute("DELETE FROM api_keys WHERE user_id=%s AND env=%s", (uid,env))
        conn.execute("""INSERT INTO api_keys(id,user_id,env,key_hint,key_nonce,key_enc,secret_nonce,secret_enc,
            enc_key_version, permissions,ip_restricted,expires_at,last_verified_at)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,1,%s,%s,%s,now())""",
                     (kid,uid,env,key[-4:],kn,ke,sn,se,json.dumps(perms),ip,expires))
    return {"ok":True}


@router.post("/me/bybit/{env}/verify")
def verify_key(env: Env, user=Depends(principal)):
    uid = user[0]
    with storage.connect() as conn:
        row = conn.execute("""SELECT id,key_nonce,key_enc,secret_nonce,secret_enc FROM api_keys
            WHERE user_id=%s AND env=%s AND status IN ('active','invalid')""",(uid,env)).fetchone()
    if not row:
        raise missing()
    kid, kn, ke, sn, se = row
    prefix = f"{uid}:{env}:{kid}:"
    try:
        perms, ip, expires = providers.bybit(env, identity.unseal(kn,ke,prefix+"key"),
                                            identity.unseal(sn,se,prefix+"secret"))
    except providers.Rejected:
        with storage.connect() as conn:
            conn.execute("""UPDATE api_keys SET status='invalid',last_verified_at=now()
                WHERE user_id=%s AND id=%s""", (uid,kid))
        raise
    with storage.connect() as conn:
        updated = conn.execute("""UPDATE api_keys SET status='active',permissions=%s,ip_restricted=%s,
            expires_at=%s,last_verified_at=now() WHERE user_id=%s AND id=%s""",
                               (json.dumps(perms),ip,expires,uid,kid))
        if not updated.rowcount:
            raise HTTPException(409, "Подключение изменилось. Обновите кабинет.")
    return {"ok":True}


@router.delete("/me/bybit/{env}")
def remove_key(env: Env, user=Depends(principal)):
    with storage.connect() as conn:
        conn.execute("SELECT id FROM users WHERE id=%s FOR UPDATE", (user[0],))
        ensure_key_idle(conn, user[0], env)
        conn.execute("DELETE FROM api_keys WHERE user_id=%s AND env=%s", (user[0],env))
    return {"ok":True}


@router.put("/me/bot")
def save_bot(body: Bot, user=Depends(principal)):
    uid = user[0]
    token = body.token.get_secret_value()
    bid, username = providers.bot_identity(token)
    nonce, cipher = identity.seal(token,f"{uid}:bot:{bid}")
    try:
        with storage.connect() as conn:
            conn.execute("SELECT id FROM users WHERE id=%s FOR UPDATE", (uid,))
            conn.execute("""INSERT INTO personal_bots(user_id,bot_id,username,nonce,token_enc)
                VALUES(%s,%s,%s,%s,%s) ON CONFLICT(user_id) DO UPDATE SET bot_id=excluded.bot_id,
                username=excluded.username,nonce=excluded.nonce,token_enc=excluded.token_enc,verified_at=now()""",
                         (uid,bid,username,nonce,cipher))
            conn.execute("DELETE FROM user_sessions WHERE user_id=%s AND source_bot IS NOT NULL",(uid,))
    except Exception as exc:
        if getattr(exc, "sqlstate", None) != "23505":
            raise
        raise HTTPException(409, "Этот бот уже подключён к другому кабинету.") from None
    return {"username":username}


def personal_bot(uid):
    with storage.connect() as conn:
        row = conn.execute("SELECT bot_id,nonce,token_enc FROM personal_bots WHERE user_id=%s", (uid,)).fetchone()
    if not row:
        raise missing()
    bid,n,c = row
    return bid,identity.unseal(n,c,f"{uid}:bot:{bid}")


@router.post("/me/bot/test")
def test_message(user=Depends(principal)):
    _, token = personal_bot(user[0])
    providers.telegram(token,"sendMessage",{"chat_id":user[1],"text":"Ваш личный бот подключён к TradeMaster."})
    return {"ok":True}


@router.post("/me/bot/menu")
def personal_menu(user=Depends(principal)):
    bid, token = personal_bot(user[0])
    providers.set_menu(token, user[1], bid)
    return {"ok":True}


@router.delete("/me/bot")
def remove_bot(user=Depends(principal)):
    with storage.connect() as conn:
        conn.execute("SELECT id FROM users WHERE id=%s FOR UPDATE", (user[0],))
        conn.execute("DELETE FROM personal_bots WHERE user_id=%s", (user[0],))
        conn.execute("DELETE FROM user_sessions WHERE user_id=%s AND source_bot IS NOT NULL", (user[0],))
    return {"ok":True}
