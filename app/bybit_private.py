"""Authenticated V5 transport. Serialized bytes are exactly the bytes signed."""

import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

import httpx
from cryptography.exceptions import InvalidTag
from fastapi import HTTPException

from . import identity

HOST = {"bybit_demo": "https://api-demo.bybit.com", "live": "https://api.bybit.com"}


class ExchangeError(Exception):
    pass


class Transient(ExchangeError):
    """Временный сбой (сеть, лимит запросов, дрейф времени): повтор безопасен, останавливать робота не нужно."""


# retCode Bybit, после которых повтор имеет смысл: время, лимиты, внутренняя ошибка сервера.
TRANSIENT_CODES = {10002, 10006, 10016, 10018, 10019, 170007}
RETRIES = 2  # повторы только для чтения; создание ордеров не повторяется
_clock_offset_ms = 0


def sync_clock():
    """Сверяет часы сервера с биржей и запоминает поправку для подписи запросов."""
    global _clock_offset_ms
    try:
        reply = httpx.get("https://api.bybit.com/v5/market/time", timeout=5, follow_redirects=False)
        reply.raise_for_status()
        _clock_offset_ms = int(reply.json()["time"]) - int(time.time() * 1000)
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        pass


class Refused(ExchangeError):
    def __init__(self, code):
        self.code = code
        super().__init__(f"Bybit отклонил запрос (код {code})")


class Client:
    def __init__(self, mode, key, secret):
        self.host = HOST[mode]
        self.key = key
        self.secret = secret

    def request(self, path, params=None, *, post=False):
        attempts = 1 if post else RETRIES + 1
        for attempt in range(attempts):
            try:
                return self._once(path, params, post)
            except Transient:
                if attempt == attempts - 1:
                    raise
                time.sleep(0.5 * 2**attempt)

    def _once(self, path, params, post):
        params = params or {}
        body = json.dumps(params, separators=(",", ":")) if post else urlencode(params)
        stamp = str(int(time.time() * 1000) + _clock_offset_ms)
        signature = hmac.new(
            self.secret.encode(),
            (stamp + self.key + "5000" + body).encode(),
            hashlib.sha256,
        ).hexdigest()
        headers = {
            "X-BAPI-API-KEY": self.key,
            "X-BAPI-TIMESTAMP": stamp,
            "X-BAPI-RECV-WINDOW": "5000",
            "X-BAPI-SIGN": signature,
            "Content-Type": "application/json",
        }
        url = self.host + path
        if not post and body:
            url += "?" + body
        try:
            response = httpx.request(
                "POST" if post else "GET",
                url,
                headers=headers,
                content=body.encode() if post else None,
                timeout=5,
                follow_redirects=False,
            )
            if response.status_code == 429 or response.status_code >= 500:
                raise Transient("Bybit временно недоступен или ограничил частоту запросов")
            response.raise_for_status()
            message = response.json()
            code = message["retCode"]
            if code in TRANSIENT_CODES:
                if code == 10002:
                    sync_clock()
                raise Transient(f"Bybit временно отклонил запрос (код {code})")
            if code != 0:
                raise Refused(code)
            return message["result"]
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise Transient("Bybit не ответил вовремя") from exc
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            raise ExchangeError("Bybit недоступен или вернул неполный ответ") from exc

    def pages(self, path, **params):
        rows = []
        seen = set()
        while True:
            result = self.request(path, params)
            rows.extend(result["list"])
            cursor = result.get("nextPageCursor")
            if not cursor:
                return rows
            if cursor in seen or len(seen) >= 30:
                raise ExchangeError("Не удалось полностью сверить данные Bybit")
            seen.add(cursor)
            params["cursor"] = cursor


def credentials(conn, uid, mode, pinned=None):
    row = conn.execute(
        """SELECT id,key_nonce,key_enc,secret_nonce,secret_enc FROM api_keys
        WHERE user_id=%s AND env=%s AND status='active' AND (expires_at IS NULL OR expires_at>now())
        FOR SHARE""",
        (uid, mode),
    ).fetchone()
    if not row or (pinned and str(pinned) != str(row[0])):
        raise ExchangeError(
            "Проверьте ключ выбранной среды: он отключён, заменён или истёк"
        )
    kid, kn, ke, sn, se = row
    prefix = f"{uid}:{mode}:{kid}:"
    try:
        return kid, Client(
            mode,
            identity.unseal(kn, ke, prefix + "key"),
            identity.unseal(sn, se, prefix + "secret"),
        )
    except (InvalidTag, HTTPException) as exc:
        raise ExchangeError(
            "Не удалось открыть ключ. Проверьте KEY_ENCRYPTION_SECRET на VPS"
        ) from exc
