import hashlib
import hmac
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from fastapi import HTTPException


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def query(request):
    try:
        with build_opener(NoRedirect).open(request, timeout=7) as response:
            result = json.loads(response.read(131073))
            if isinstance(result, dict):
                return result
    except (HTTPError, URLError, TimeoutError, OSError, ValueError):
        pass
    raise HTTPException(502, "Сервис недоступен или отказал в доступе. Проверьте реквизиты и повторите.")


class Rejected(HTTPException):
    def __init__(self, message):
        super().__init__(422, message)


def policy(info):
    perms = info.get("permissions")
    if not isinstance(perms, dict) or not isinstance(perms.get("Wallet"), list):
        raise Rejected("Биржа не подтвердила права ключа.")
    if any(not isinstance(v, list) or any(not isinstance(p, str) for p in v) for v in perms.values()):
        raise Rejected("Не удалось проверить разрешения ключа.")
    if perms["Wallet"] or any(re.search("withdraw|transfer", p, re.I) for v in perms.values() for p in v):
        raise Rejected("Отключите разрешения на вывод и переводы.")
    if info.get("readOnly") != 0 or not ("Order" in perms.get("ContractTrade", [])
                                          or "DerivativesTrade" in perms.get("Derivatives", [])):
        raise Rejected("Требуется ключ с правом торговли деривативами.")
    ips = info.get("ips") or []
    restricted = bool(ips) and all(ip not in ("*", "0.0.0.0/0", "::/0", "") for ip in ips)
    expires = info.get("expiredAt")
    days = info.get("deadlineDay")
    if expires and not str(expires).startswith("1970-01-01"):
        try:
            expires = datetime.fromisoformat(expires.replace("Z", "+00:00"))
            if expires.tzinfo is None or expires < datetime.now(timezone.utc) + timedelta(days=7):
                raise Rejected("Срок действия ключа меньше семи дней.")
        except (ValueError, TypeError, AttributeError):
            raise Rejected("Неизвестный формат срока действия.") from None
    else:
        expires = None
        if not ((type(days) is int and days >= 7) or (restricted and days in (-2, None))):
            raise Rejected("Не подтверждён достаточный срок действия ключа.")
    return perms, restricted, expires


def bybit(env, key, secret):
    host = {"live": "api.bybit.com", "bybit_demo": "api-demo.bybit.com"}[env]
    stamp = str(int(time.time() * 1000))
    signature = hmac.new(secret.encode(), (stamp+key+"5000").encode(), hashlib.sha256).hexdigest()
    req = Request(f"https://{host}/v5/user/query-api", headers={
        "X-BAPI-API-KEY": key, "X-BAPI-TIMESTAMP": stamp, "X-BAPI-RECV-WINDOW": "5000",
        "X-BAPI-SIGN": signature})
    result = query(req)
    if result.get("retCode") in (10003, 10004, 10005, 33004):
        raise Rejected("Bybit отклонил ключ. Проверьте тип счёта, ключ, секрет и разрешения.")
    if result.get("retCode") != 0 or not isinstance(result.get("result"), dict):
        raise HTTPException(502, "Bybit не подтвердил ключ. Проверьте IP, время VPS и доступность биржи.")
    return policy(result["result"])


def telegram(token, method, payload):
    result = query(Request(f"https://api.telegram.org/bot{token}/{method}",
                           data=json.dumps(payload).encode(), headers={"Content-Type":"application/json"}))
    if result.get("ok") is not True:
        raise HTTPException(422, "Telegram отклонил запрос. Проверьте токен и откройте чат с ботом.")
    return result["result"]


def telegram_raw(token, method, payload):
    """Как telegram(), но возвращает ответ Telegram целиком (в том числе с ошибкой) или None при сбое сети."""
    request = Request(f"https://api.telegram.org/bot{token}/{method}", data=json.dumps(payload).encode(),
                      headers={"Content-Type": "application/json"})
    try:
        with build_opener(NoRedirect).open(request, timeout=7) as response:
            result = json.loads(response.read(131073))
    except HTTPError as exc:
        try:
            result = json.loads(exc.read(65536))
        except (ValueError, OSError):
            return {"ok": False, "error_code": exc.code}
    except (URLError, TimeoutError, OSError, ValueError):
        return None
    return result if isinstance(result, dict) else None


def bot_identity(token):
    if not re.fullmatch(r"[1-9][0-9]{4,18}:[A-Za-z0-9_-]{25,128}", token):
        raise Rejected("Неверный формат токена BotFather.")
    info = telegram(token, "getMe", {})
    if info.get("is_bot") is not True or info.get("id") != int(token.split(":")[0]) or not re.fullmatch(
            "[A-Za-z0-9_]{4,32}", info.get("username", "")):
        raise Rejected("Telegram не подтвердил бота.")
    if str(info["id"]) == os.getenv("TELEGRAM_BOT_TOKEN", "").partition(":")[0]:
        raise Rejected("Выберите личного бота. Этот бот используется для входа в TradeMaster.")
    return info["id"], info["username"]


def set_menu(token, chat_id=None, bot_id=None):
    domain = os.getenv("DOMAIN", "")
    if not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,63}", domain):
        raise HTTPException(503, "Задайте HTTPS-домен кабинета на VPS.")
    url = f"https://{domain}/" + (f"?bot={bot_id}" if bot_id else "")
    payload = {"menu_button":{"type":"web_app","text":"Кабинет","web_app":{"url":url}}}
    if chat_id is not None:
        payload["chat_id"] = chat_id
    telegram(token,"setChatMenuButton",payload)


if __name__ == "__main__":
    from .telegram_ops import secret
    token=os.environ["TELEGRAM_BOT_TOKEN"]
    set_menu(token)
    telegram(token,"setWebhook",{"url":f"https://{os.environ['DOMAIN']}/telegram/updates",
             "secret_token":secret(token),"allowed_updates":["message","callback_query"],"drop_pending_updates":False})
    from .assistant import COMMANDS
    telegram(token,"setMyCommands",{"commands":[{"command":c,"description":d} for c,d in COMMANDS]})
