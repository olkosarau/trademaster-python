"""Transactional notifications from the main Telegram bot."""

import hmac
import os
import re
import time
import logging
from fastapi import APIRouter, Header, HTTPException

from . import assistant, engine, providers, robot, robot_api, service, storage

router = APIRouter()
NAMES = {"paper": "Paper", "bybit_demo": "Demo", "live": "LIVE · реальные средства"}


def secret(token):
    return hmac.digest(token.encode(), b"trademaster-callback-v1", "sha256").hex()


def seen(update_id):
    """Telegram может повторить доставку; обрабатываем каждое обновление один раз."""
    if not isinstance(update_id, int):
        return False
    with storage.connect() as conn:
        fresh = conn.execute("INSERT INTO tg_updates_seen(update_id) VALUES(%s) ON CONFLICT DO NOTHING RETURNING update_id",
                             (update_id,)).fetchone()
        conn.execute("DELETE FROM tg_updates_seen WHERE seen<now()-interval '2 days'")
    return not fresh


def halt_from_telegram(telegram_id, mode):
    with storage.connect() as conn:
        user = conn.execute("SELECT id FROM users WHERE telegram_id=%s AND NOT is_blocked", (telegram_id,)).fetchone()
        if not user:
            return "Кнопка недоступна."
        engine.lock_account(conn, user[0])
        bot = robot.read(conn, user[0], mode)
        if not bot:
            return "Робот не найден."
        if bot["status"] == "halted":
            return "Робот уже заблокирован."
        robot.transition(conn, bot, "halted", "Аварийная остановка из Telegram", service.utcnow())
    return "Робот остановлен: новые входы заблокированы."


@router.post("/telegram/updates")
def callback(update: dict, x_telegram_bot_api_secret_token: str = Header(default="")):
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    if not token or not hmac.compare_digest(
        secret(token), x_telegram_bot_api_secret_token
    ):
        raise HTTPException(403, "Неверная подпись Telegram")
    if seen(update.get("update_id")):
        return {"ok": True}
    if isinstance(update.get("message"), dict):
        assistant.handle(token, update["message"])
        return {"ok": True}
    q = update.get("callback_query", {})
    if not q.get("id"):
        return {"ok": True}
    sender = q.get("from", {}).get("id")
    chat = q.get("message", {}).get("chat", {})
    kill = re.fullmatch(r"tm:kill:(paper|bybit_demo|live):(yes|no)", str(q.get("data", "")))
    match = re.fullmatch(
        r"tm:(paper|bybit_demo|live):([1-9][0-9]{0,17}):(accept|reject)",
        str(q.get("data", "")),
    )
    result = "Кнопка недоступна."
    if kill and chat.get("type") == "private" and sender == chat.get("id"):
        result = halt_from_telegram(sender, kill.group(1)) if kill.group(2) == "yes" else "Отменено."
    elif match and chat.get("type") == "private" and sender == chat.get("id"):
        with storage.connect() as conn:
            user = conn.execute(
                "SELECT id,telegram_id FROM users WHERE telegram_id=%s AND NOT is_blocked",
                (sender,),
            ).fetchone()
        if user:
            mode, did, choice = match.groups()
            try:
                robot_api.decide(int(did), choice, mode, user)
                result = "Передано воркеру" if choice == "accept" else "Отклонено"
            except HTTPException as exc:
                result = str(exc.detail)
    try:
        providers.telegram(
            token,
            "answerCallbackQuery",
            {"callback_query_id": q["id"], "text": result[:180]},
        )
    except HTTPException:
        pass
    return {"ok": True}


def deliver_one(token):
    with storage.connect() as conn:
        row = conn.execute("""SELECT o.id,o.kind,o.ref,o.message,u.telegram_id,b.mode,o.attempts,u.is_blocked
            FROM tg_outbox o JOIN bot_instances b ON b.id=o.bot_id JOIN users u ON u.id=b.user_id
            WHERE delivered IS NULL AND due<=now() ORDER BY due,o.id LIMIT 1 FOR UPDATE OF o SKIP LOCKED""").fetchone()
        if not row:
            return False
        oid, kind, ref, msg, chat, mode, n, blocked = row
        payload = {"chat_id": chat, "text": f"TradeMaster · {NAMES[mode]}\n{msg}"}
        send = bool(chat and not blocked)
        if kind == "proposed":
            d = conn.execute(
                """SELECT scenario,expires_at, status='proposed' AND expires_at>now() FROM bot_decisions WHERE id=%s""",
                (ref,),
            ).fetchone()
            send = send and d and d[2]
            if send:
                s = d[0]
                payload["text"] += (
                    f"\n{'Покупка' if s['direction'] == 'long' else 'Продажа'} · {s['qty']} · {s['leverage']}×\nВход {s['entry_low']}–{s['entry_high']} · SL {s['stop_loss']} · TP {s['take_profit']}\nДо {d[1].strftime('%d.%m %H:%M:%S %Z')}"
                )
                payload["reply_markup"] = {
                    "inline_keyboard": [
                        [
                            {
                                "text": label,
                                "callback_data": f"tm:{mode}:{ref}:{choice}",
                            }
                            for label, choice in (
                                ("Принять", "accept"),
                                ("Отклонить", "reject"),
                            )
                        ]
                    ]
                }
        if kind == "executed" and mode == "paper":
            t = conn.execute(
                """SELECT t.qty,t.avg_entry FROM trades t JOIN bot_decisions d ON d.trade_id=t.id WHERE d.id=%s""",
                (ref,),
            ).fetchone()
            if t:
                payload["text"] += f"\nИсполнено {t[0]} по {t[1]}"
        if send:
            try:
                providers.telegram(token, "sendMessage", payload)
            except HTTPException:
                conn.execute(
                    "UPDATE tg_outbox SET attempts=attempts+1,due=now()+%s*interval '1 second' WHERE id=%s",
                    (min(3600, 2 ** min(n + 1, 12)), oid),
                )
                return True
        conn.execute("UPDATE tg_outbox SET delivered=now() WHERE id=%s", (oid,))
    return True


def deliver_broadcast_one(token):
    """Отправляет одно сообщение рассылки. Возвращает True, если была запись в очереди."""
    with storage.connect() as conn:
        row = conn.execute("""SELECT d.broadcast_id,d.user_id,u.telegram_id,b.text_html,d.attempts
            FROM broadcast_deliveries d JOIN broadcasts b ON b.id=d.broadcast_id JOIN users u ON u.id=d.user_id
            WHERE d.status='pending' AND d.due<=now() AND b.status='sending'
            ORDER BY d.due,d.user_id LIMIT 1 FOR UPDATE OF d SKIP LOCKED""").fetchone()
        if not row:
            return False
        bid, uid, chat, text, attempts = row
        reply = providers.telegram_raw(token, "sendMessage", {"chat_id": chat, "text": text, "disable_web_page_preview": True})
        code = (reply or {}).get("error_code")
        if reply and reply.get("ok") is True:
            status, error, delay = "sent", None, 0
        elif code == 429:
            status, error, delay = "pending", "limit", int(reply.get("parameters", {}).get("retry_after", 5)) + 1
        elif code == 403:
            status, error, delay = "failed", "blocked", 0
            conn.execute("UPDATE users SET bot_blocked=true WHERE id=%s", (uid,))
        elif reply is None or (code or 500) >= 500:
            status, error, delay = ("failed" if attempts >= 4 else "pending"), "network", min(600, 5 * 2 ** attempts)
        else:
            status, error, delay = "failed", str((reply or {}).get("description", ""))[:120], 0
        conn.execute("""UPDATE broadcast_deliveries SET status=%s,error=%s,attempts=attempts+%s,
            due=now()+%s*interval '1 second' WHERE broadcast_id=%s AND user_id=%s""",
                     (status, error, 0 if code == 429 else 1, delay, bid, uid))
        conn.execute("""UPDATE broadcasts b SET sent=s.sent,failed=s.failed FROM (SELECT
            count(*) FILTER (WHERE status='sent') AS sent,count(*) FILTER (WHERE status='failed') AS failed
            FROM broadcast_deliveries WHERE broadcast_id=%s) s WHERE b.id=%s""", (bid, bid))
        conn.execute("""UPDATE broadcasts SET status='done',finished_at=now() WHERE id=%s AND status='sending'
            AND NOT EXISTS (SELECT 1 FROM broadcast_deliveries WHERE broadcast_id=%s AND status='pending')""", (bid, bid))
    return True


def watchdog():
    with storage.connect() as conn:
        conn.execute("""INSERT INTO tg_outbox(bot_id,kind,ref,event_key,message)
            SELECT id,'heartbeat',id,'heartbeat:'||id||':'||heartbeat,'Нет связи с торговым воркером'
            FROM bot_instances WHERE status='running'
            AND heartbeat<now()-CASE WHEN mode='paper' THEN interval '90 seconds' ELSE interval '300 seconds' END
            ON CONFLICT DO NOTHING""")


def main():
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    while True:
        try:
            if token:
                watchdog()
                for _ in range(30):
                    if not deliver_one(token):
                        break
                for _ in range(20):  # не более ~10 сообщений в секунду, лимит Telegram 30
                    if not deliver_broadcast_one(token):
                        break
        except Exception as exc:
            logging.warning("Notification loop: %s", type(exc).__name__)
        time.sleep(2)


if __name__ == "__main__":
    main()
