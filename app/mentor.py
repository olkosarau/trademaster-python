"""ИИ-ментор: вопросы по обучению и трейдингу. Пользователь подключает собственный ключ провайдера
(Anthropic или OpenAI); ключ хранится в зашифрованном виде и используется только для его запросов."""
import os
import re
import time
from typing import Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import SecretStr, Field

from . import identity, storage
from .cabinet import principal
from .models import Input

router = APIRouter(prefix="/api/v1/mentor")

KEY_FORMAT = {"anthropic": r"sk-ant-[A-Za-z0-9_-]{20,300}", "openai": r"sk-[A-Za-z0-9_-]{20,300}"}
SECRET_LIKE = re.compile(
    r"sk-(?:ant-)?[A-Za-z0-9_-]{20,}|\b[a-fA-F0-9]{64}\b"
    r"|\b(?=[A-Za-z0-9]*\d)(?=[A-Za-z0-9]*[A-Za-z])[A-Za-z0-9]{18,64}\b")
DAILY_LIMIT = int(os.getenv("MENTOR_DAILY_LIMIT", "40"))
MODELS = {"anthropic": os.getenv("MENTOR_ANTHROPIC_MODEL", "claude-haiku-5-5"),
          "openai": os.getenv("MENTOR_OPENAI_MODEL", "gpt-4o-mini")}
SYSTEM = """Ты — ИИ-ментор в образовательном приложении TradeMaster по трейдингу криптовалютами на бирже Bybit.
Отвечай по-русски, простым языком, коротко и по шагам; объясняй термины так, чтобы понял человек без опыта.
Правила:
- Это обучение, а не инвестиционная рекомендация. Не давай персональных советов «купи/продай», не предсказывай цены, не обещай прибыль.
- Всегда напоминай про риск, стоп-лосс и учебные среды (Paper → Demo → Live), когда это уместно.
- Никогда не проси и не принимай пароли, коды 2FA, seed-фразы, API-секреты. Если пользователь прислал секрет, посоветуй сразу удалить ключ и создать новый.
- Если вопрос не про трейдинг, криптовалюты, безопасность или работу с приложением, вежливо верни разговор к теме.
- Если не уверен, так и скажи и предложи свериться со справкой биржи."""


class LlmError(Exception):
    pass


def redact(text):
    """Скрывает похожие на ключи строки до отправки провайдеру и сохранения."""
    return SECRET_LIKE.sub("[скрыто]", text)


def request_for(provider, key, system, messages, model):
    """Возвращает (url, headers, json) для провайдера. Хосты зафиксированы в коде."""
    if provider == "anthropic":
        return ("https://api.anthropic.com/v1/messages",
                {"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                {"model": model, "max_tokens": 700, "system": system, "messages": messages})
    return ("https://api.openai.com/v1/chat/completions",
            {"Authorization": "Bearer " + key, "content-type": "application/json"},
            {"model": model, "max_tokens": 700, "messages": [{"role": "system", "content": system}] + messages})


def parse_reply(provider, data):
    if provider == "anthropic":
        text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        usage = data.get("usage", {})
        return text.strip(), usage.get("input_tokens"), usage.get("output_tokens")
    text = data["choices"][0]["message"]["content"] or ""
    usage = data.get("usage", {})
    return text.strip(), usage.get("prompt_tokens"), usage.get("completion_tokens")


def complete(provider, key, messages, system=SYSTEM):
    url, headers, body = request_for(provider, key, system, messages, MODELS[provider])
    try:
        reply = httpx.post(url, headers=headers, json=body, timeout=30, follow_redirects=False)
    except httpx.HTTPError:
        raise LlmError("Провайдер ИИ не отвечает. Попробуйте позже.") from None
    if reply.status_code in (401, 403):
        raise LlmError("Провайдер отклонил ключ. Проверьте токен и права доступа.")
    if reply.status_code == 429:
        raise LlmError("Провайдер ограничил запросы или на вашем аккаунте закончились средства.")
    if reply.status_code >= 400:
        raise LlmError("Провайдер вернул ошибку. Проверьте название модели и баланс аккаунта.")
    try:
        text, tin, tout = parse_reply(provider, reply.json())
    except (ValueError, KeyError, IndexError, TypeError):
        raise LlmError("Провайдер вернул непонятный ответ.") from None
    if not text:
        raise LlmError("Провайдер вернул пустой ответ.")
    return text, tin, tout


def check_key(provider, key):
    """Бесплатная проверка: запрос списка моделей."""
    url = {"anthropic": "https://api.anthropic.com/v1/models", "openai": "https://api.openai.com/v1/models"}[provider]
    headers = ({"x-api-key": key, "anthropic-version": "2023-06-01"} if provider == "anthropic"
               else {"Authorization": "Bearer " + key})
    try:
        reply = httpx.get(url, headers=headers, timeout=10, follow_redirects=False)
    except httpx.HTTPError:
        raise HTTPException(502, "Не удалось связаться с провайдером ИИ. Повторите позже.") from None
    if reply.status_code in (401, 403):
        raise HTTPException(422, "Провайдер отклонил этот токен.")
    if reply.status_code >= 400:
        raise HTTPException(502, "Провайдер не подтвердил токен. Повторите позже.")


def stored_key(conn, uid):
    row = conn.execute("SELECT provider,key_hint,nonce,key_enc FROM llm_keys WHERE user_id=%s", (uid,)).fetchone()
    return row


def used_today(conn, uid):
    return conn.execute("""SELECT count(*) FROM mentor_messages WHERE user_id=%s AND role='user'
        AND created_at>now()-interval '24 hours'""", (uid,)).fetchone()[0]


def ask(uid, text, lesson_id=None):
    """Единая точка для кабинета и Telegram. Возвращает текст ответа или бросает HTTPException с понятным текстом."""
    text = redact(text.strip())
    if not text or len(text) > 2000:
        raise HTTPException(422, "Вопрос должен быть от 1 до 2000 символов.")
    with storage.connect() as conn:
        row = stored_key(conn, uid)
        if not row:
            raise HTTPException(409, "Сначала добавьте токен ИИ-провайдера в разделе «Ментор».")
        if used_today(conn, uid) >= DAILY_LIMIT:
            raise HTTPException(429, f"Лимит {DAILY_LIMIT} вопросов в сутки исчерпан. Продолжите завтра.")
        provider, _, nonce, cipher = row
        key = identity.unseal(nonce, cipher, f"{uid}:llm:{provider}")
        history = conn.execute("""SELECT role,content FROM (SELECT id,role,content FROM mentor_messages WHERE user_id=%s
            ORDER BY id DESC LIMIT 8) t ORDER BY id""", (uid,)).fetchall()
        system = SYSTEM
        if lesson_id:
            lesson = conn.execute("SELECT title,content_md FROM lessons WHERE id=%s AND is_published", (lesson_id,)).fetchone()
            if lesson:
                system += f"\n\nПользователь читает урок «{lesson[0]}». Текст урока:\n{lesson[1][:2500]}"
    messages = [{"role": r, "content": c} for r, c in history] + [{"role": "user", "content": text}]
    # Провайдеры требуют чередования ролей, начиная с пользователя.
    while messages and messages[0]["role"] != "user":
        messages.pop(0)
    started = time.monotonic()
    try:
        answer, tin, tout = complete(provider, key, messages, system)
        status = "ok"
    except LlmError as exc:
        answer, tin, tout, status, error = None, None, None, "error", str(exc)
    latency = int((time.monotonic() - started) * 1000)
    with storage.connect() as conn:
        conn.execute("""INSERT INTO llm_usage(purpose,provider,model,tokens_in,tokens_out,latency_ms,status)
            VALUES('mentor',%s,%s,%s,%s,%s,%s)""", (provider, MODELS[provider], tin, tout, latency, status))
        if answer is not None:
            conn.execute("INSERT INTO mentor_messages(user_id,role,content) VALUES(%s,'user',%s),(%s,'assistant',%s)",
                         (uid, text, uid, answer))
            conn.execute("""DELETE FROM mentor_messages WHERE user_id=%s AND id NOT IN
                (SELECT id FROM mentor_messages WHERE user_id=%s ORDER BY id DESC LIMIT 40)""", (uid, uid))
    if answer is None:
        raise HTTPException(502, error)
    return answer


class KeyBody(Input):
    provider: Literal["anthropic", "openai"]
    token: SecretStr


class Question(Input):
    message: str = Field(min_length=1, max_length=2000)
    lesson_id: int | None = None


@router.get("")
def state(user=Depends(principal)):
    with storage.connect() as conn:
        row = stored_key(conn, user[0])
        used = used_today(conn, user[0])
    return {"connected": bool(row), "provider": row[0] if row else None, "hint": row[1] if row else None,
            "left": max(0, DAILY_LIMIT - used), "limit": DAILY_LIMIT}


@router.put("/key")
def save_key(body: KeyBody, user=Depends(principal)):
    token = body.token.get_secret_value().strip()
    if not re.fullmatch(KEY_FORMAT[body.provider], token):
        raise HTTPException(422, "Токен выглядит неправильно. Для Anthropic он начинается с sk-ant-, для OpenAI с sk-.")
    check_key(body.provider, token)
    nonce, cipher = identity.seal(token, f"{user[0]}:llm:{body.provider}")
    with storage.connect() as conn:
        conn.execute("""INSERT INTO llm_keys(user_id,provider,key_hint,nonce,key_enc) VALUES(%s,%s,%s,%s,%s)
            ON CONFLICT (user_id) DO UPDATE SET provider=EXCLUDED.provider,key_hint=EXCLUDED.key_hint,
            nonce=EXCLUDED.nonce,key_enc=EXCLUDED.key_enc,created_at=now()""",
                     (user[0], body.provider, token[-4:], nonce, cipher))
    return {"ok": True}


@router.delete("/key")
def remove_key(user=Depends(principal)):
    with storage.connect() as conn:
        conn.execute("DELETE FROM llm_keys WHERE user_id=%s", (user[0],))
    return {"ok": True}


@router.post("/chat")
def chat(body: Question, user=Depends(principal)):
    return {"answer": ask(user[0], body.message, body.lesson_id)}


@router.get("/history")
def history(user=Depends(principal)):
    with storage.connect() as conn:
        rows = conn.execute("""SELECT role,content FROM (SELECT id,role,content FROM mentor_messages WHERE user_id=%s
            ORDER BY id DESC LIMIT 20) t ORDER BY id""", (user[0],)).fetchall()
    return [{"role": r, "content": c} for r, c in rows]


@router.delete("/history")
def clear(user=Depends(principal)):
    with storage.connect() as conn:
        conn.execute("DELETE FROM mentor_messages WHERE user_id=%s", (user[0],))
    return {"ok": True}
