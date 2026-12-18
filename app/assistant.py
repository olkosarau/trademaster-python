"""Диалог с основным Telegram-ботом: команды и вопросы к ИИ-ментору. Работает только в личном чате
с зарегистрированным (вошедшим через кабинет) и не заблокированным пользователем."""
import os
import re

from fastapi import HTTPException

from . import mentor, providers, storage

COMMANDS = [
    ("start", "Начать и открыть кабинет"),
    ("help", "Список команд"),
    ("status", "Состояние торгового робота"),
    ("balance", "Баланс по средам"),
    ("positions", "Открытые позиции"),
    ("kill", "Аварийная остановка робота"),
    ("lesson", "Следующий урок Академии"),
    ("progress", "Мой прогресс в обучении"),
    ("ask", "Вопрос ИИ-ментору"),
    ("clear", "Очистить историю с ментором"),
]
NAMES = {"paper": "Paper", "bybit_demo": "Demo", "live": "LIVE"}
STATES = {"running": "работает", "paused": "на паузе", "stopped": "остановлен", "halted": "заблокирован"}
HELP = "Команды:\n" + "\n".join(f"/{c} — {d}" for c, d in COMMANDS) + (
    "\n\nМожно просто написать вопрос обычным сообщением: его получит ИИ-ментор (нужен ваш токен в разделе «Ментор»). "
    "Это обучение, а не инвестиционные советы.")
UNKNOWN_USER = "Сначала откройте кабинет: нажмите кнопку «Кабинет» рядом с полем ввода. После первого входа команды заработают."


def parse(text):
    """'/ask@bot вопрос' → ('ask','вопрос'); обычный текст → ('ask', текст); неизвестная команда → ('help','')."""
    text = text.strip()
    if not text.startswith("/"):
        return "ask", text
    head, _, rest = text.partition(" ")
    name = head[1:].split("@")[0].lower()
    if name not in {c for c, _ in COMMANDS}:
        return "help", ""
    return name, rest.strip()


def clip(text):
    return text if len(text) <= 3900 else text[:3880] + "\n…"


def fmt_status(rows):
    if not rows:
        return "Робот ещё не создан. Откройте кабинет и задайте настройки в разделе «Торговый робот»."
    lines = []
    for mode, status, reason in rows:
        line = f"{NAMES[mode]}: {STATES.get(status, status)}"
        if status == "halted" and reason:
            line += f" ({reason})"
        lines.append(line)
    return "Торговый робот\n" + "\n".join(lines)


def fmt_balance(rows):
    if not rows:
        return "Счетов пока нет."
    out = []
    for mode, balance, equity, currency in rows:
        shown = equity if equity is not None else balance
        out.append(f"{NAMES[mode]}: {round(shown, 2)} {currency}")
    return "Баланс\n" + "\n".join(out)


def fmt_positions(trades, entries):
    lines = [f"Paper · {s} {'Buy' if side == 'Buy' else 'Sell'} {q} по {p}" for s, side, q, p in trades]
    lines += [f"{NAMES[m]} · {s} · объём {q}" for m, s, q in entries]
    return "Открытые позиции\n" + "\n".join(lines) if lines else "Открытых позиций нет."


def web_button(path="/"):
    domain = os.getenv("DOMAIN", "")
    if re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,63}", domain):
        return {"inline_keyboard": [[{"text": "Открыть кабинет", "web_app": {"url": f"https://{domain}{path}"}}]]}
    return None


def answer(conn, uid, command, args):
    """Возвращает (текст, reply_markup | None)."""
    if command == "start":
        return "Добро пожаловать в TradeMaster!\n\n" + HELP, web_button()
    if command == "help":
        return HELP, None
    if command in ("status",):
        rows = conn.execute("SELECT mode,status,halt_reason FROM bot_instances WHERE user_id=%s ORDER BY mode", (uid,)).fetchall()
        return fmt_status(rows), None
    if command == "balance":
        rows = conn.execute("SELECT mode,balance,equity,currency FROM accounts WHERE user_id=%s ORDER BY mode", (uid,)).fetchall()
        return fmt_balance(rows), None
    if command == "positions":
        trades = conn.execute("SELECT symbol,side,qty,avg_entry FROM trades WHERE user_id=%s AND status='open' ORDER BY id",
                              (uid,)).fetchall()
        entries = conn.execute("""SELECT b.mode,e.symbol,COALESCE(e.remaining,e.filled) FROM exchange_entries e
            JOIN bot_instances b ON b.id=e.bot_id WHERE b.user_id=%s AND e.state='open' ORDER BY e.decision_id""", (uid,)).fetchall()
        return fmt_positions(trades, entries), None
    if command == "kill":
        modes = [r[0] for r in conn.execute("""SELECT mode FROM bot_instances WHERE user_id=%s AND status IN ('running','paused')
            ORDER BY mode""", (uid,)).fetchall()]
        if not modes:
            return "Нет работающих роботов.", None
        return ("Остановить робота? Новые входы будут заблокированы; открытые позиции останутся под своими стопами. "
                "Для закрытия позиций используйте кнопку в кабинете."), {"inline_keyboard": [[
                    {"text": f"Остановить {NAMES[m]}", "callback_data": f"tm:kill:{m}:yes"}] for m in modes] + [
                    [{"text": "Отмена", "callback_data": "tm:kill:paper:no"}]]}
    if command == "lesson":
        row = conn.execute("""SELECT l.id,l.title,l.content_md FROM lessons l LEFT JOIN user_progress p
            ON p.lesson_id=l.id AND p.user_id=%s WHERE l.is_published AND p.completed_at IS NULL
            ORDER BY l.module_order,l.module_code,l.order_index LIMIT 1""", (uid,)).fetchone()
        if not row:
            return "Вы прошли все уроки. Отличная работа!", web_button("/academy.html")
        body = re.sub(r"[#>*]", "", row[2]).strip()
        return f"Следующий урок: {row[1]}\n\n{body[:700]}…\n\nПродолжите в Академии: уроки, вопросы и симулятор.", web_button("/academy.html")
    if command == "progress":
        me = conn.execute("SELECT xp_total,level FROM users WHERE id=%s", (uid,)).fetchone()
        done = conn.execute("SELECT count(*) FROM user_progress WHERE user_id=%s AND completed_at IS NOT NULL", (uid,)).fetchone()[0]
        total = conn.execute("SELECT count(*) FROM lessons WHERE is_published").fetchone()[0]
        return f"Пройдено уроков: {done} из {total}\nУровень {me[1]} · {me[0]} XP", web_button("/academy.html")
    if command == "clear":
        conn.execute("DELETE FROM mentor_messages WHERE user_id=%s", (uid,))
        return "История разговора с ментором очищена.", None
    return None, None  # ask: обрабатывается вне транзакции


def say(token, chat, text, markup=None):
    payload = {"chat_id": chat, "text": clip(text)}
    if markup:
        payload["reply_markup"] = markup
    try:
        providers.telegram(token, "sendMessage", payload)
    except HTTPException:
        pass


def handle(token, message):
    chat, sender = message.get("chat", {}), message.get("from", {}).get("id")
    text = message.get("text")
    if chat.get("type") != "private" or sender != chat.get("id") or not isinstance(text, str) or not text.strip():
        return
    command, args = parse(text)
    with storage.connect() as conn:
        user = conn.execute("SELECT id FROM users WHERE telegram_id=%s AND NOT is_blocked", (sender,)).fetchone()
        if not user:
            reply = (UNKNOWN_USER, None)
        else:
            reply = answer(conn, user[0], command, args)
    if not user:
        say(token, sender, *reply)
        return
    if command == "ask":
        if not args:
            say(token, sender, "Напишите вопрос после команды, например: /ask что такое стоп-лосс?")
            return
        try:
            say(token, sender, mentor.ask(user[0], args))
        except HTTPException as exc:
            say(token, sender, str(exc.detail))
        return
    say(token, sender, *reply)
