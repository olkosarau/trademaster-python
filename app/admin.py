import json
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import Field
from psycopg.errors import UniqueViolation

from . import export, identity, metrics, storage
from .cabinet import principal
from .models import Input, Money

router = APIRouter(prefix="/api/v1/admin")
MODES = ("paper", "bybit_demo", "live")
SEGMENTS = {
    "all": "NOT u.is_blocked AND NOT u.bot_blocked AND u.telegram_id IS NOT NULL",
    "active_7d": "NOT u.is_blocked AND NOT u.bot_blocked AND u.telegram_id IS NOT NULL AND u.last_active_at>now()-interval '7 days'",
    "learners": """NOT u.is_blocked AND NOT u.bot_blocked AND u.telegram_id IS NOT NULL
        AND EXISTS (SELECT 1 FROM user_progress p WHERE p.user_id=u.id)""",
}


def admin_user(user=Depends(principal)):
    with storage.connect() as conn:
        if not identity.is_admin(conn, user[0], user[1]):
            raise HTTPException(403, "Нет доступа.")
    return user


def audit(conn, admin, action, entity_type=None, entity_id=None, details=None):
    conn.execute("""INSERT INTO admin_audit_log(admin_user_id,action,entity_type,entity_id,details)
        VALUES(%s,%s,%s,%s,%s::jsonb)""", (admin[0], action, entity_type, None if entity_id is None else str(entity_id),
                                           json.dumps(details or {}, ensure_ascii=False, default=str)))


def net_deposits(conn, uid):
    return conn.execute("""SELECT COALESCE(sum(CASE kind WHEN 'deposit' THEN amount ELSE -amount END),0)
        FROM deposits WHERE user_id=%s""", (uid,)).fetchone()[0]


def user_metrics(conn, uid):
    result = {}
    deposits = net_deposits(conn, uid)
    for mode in MODES:
        base = {"paper": storage.START_BALANCE, "live": deposits if deposits > 0 else None}.get(mode)
        trades = metrics.load_trades(conn, uid, mode)
        data = metrics.compute(trades, base)
        curve, total = [], Decimal(0)
        for t in trades:
            total += Decimal(t["pnl"])
            curve.append(str(total.quantize(Decimal("0.01"))))
        step = max(1, len(curve) // 300)
        result[mode] = {**metrics.rounded(data), "curve": curve[::step]}
    return result, deposits


@router.get("/me")
def whoami(user=Depends(admin_user)):
    return {"admin": True}


@router.get("/overview")
def overview(user=Depends(admin_user)):
    with storage.connect() as conn:
        one = lambda sql: conn.execute(sql).fetchone()[0]
        return {
            "users": one("SELECT count(*) FROM users"),
            "active_7d": one("SELECT count(*) FROM users WHERE last_active_at>now()-interval '7 days'"),
            "blocked": one("SELECT count(*) FROM users WHERE is_blocked"),
            "learners": one("SELECT count(DISTINCT user_id) FROM user_progress WHERE completed_at IS NOT NULL"),
            "lessons_done": one("SELECT count(*) FROM user_progress WHERE completed_at IS NOT NULL"),
            "mentor_users": one("SELECT count(*) FROM llm_keys"),
            "running_bots": one("SELECT count(*) FROM bot_instances WHERE status='running'"),
            "net_deposits": str(one("""SELECT COALESCE(sum(CASE kind WHEN 'deposit' THEN amount ELSE -amount END),0)
                FROM deposits""")),
        }


@router.get("/users")
def users(q: str = Query("", max_length=64), limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0, le=100000),
          user=Depends(admin_user)):
    where, params = "", []
    if q.strip():
        where = "WHERE position(lower(%s) in lower(COALESCE(u.username,'')||' '||COALESCE(u.first_name,''))) > 0 OR u.telegram_id::text=%s"
        params = [q.strip(), q.strip()]
    with storage.connect() as conn:
        rows = conn.execute(f"""SELECT u.id,u.telegram_id,u.username,u.first_name,u.created_at,u.last_active_at,u.is_blocked,
            u.xp_total,u.level,COALESCE((SELECT sum(CASE kind WHEN 'deposit' THEN amount ELSE -amount END)
            FROM deposits d WHERE d.user_id=u.id),0) FROM users u {where} ORDER BY u.id DESC LIMIT %s OFFSET %s""",
                            params + [limit, offset]).fetchall()
    keys = ("id", "telegram_id", "username", "first_name", "created_at", "last_active_at", "blocked", "xp", "level", "deposits")
    return [dict(zip(keys, (str(v) if isinstance(v, (Decimal,)) or hasattr(v, "isoformat") else v for v in r))) for r in rows]


@router.get("/users/{uid}/metrics")
def metrics_of(uid: int, user=Depends(admin_user)):
    with storage.connect() as conn:
        if not conn.execute("SELECT 1 FROM users WHERE id=%s", (uid,)).fetchone():
            raise HTTPException(404, "Пользователь не найден.")
        data, deposits = user_metrics(conn, uid)
    return {"modes": data, "deposits_net": str(deposits)}


class Block(Input):
    blocked: bool


@router.post("/users/{uid}/block")
def block(uid: int, body: Block, user=Depends(admin_user)):
    with storage.connect() as conn:
        row = conn.execute("SELECT telegram_id FROM users WHERE id=%s", (uid,)).fetchone()
        if not row:
            raise HTTPException(404, "Пользователь не найден.")
        if uid == user[0] or row[0] in identity.admin_telegram_ids():
            raise HTTPException(409, "Администратора заблокировать нельзя.")
        conn.execute("UPDATE users SET is_blocked=%s WHERE id=%s", (body.blocked, uid))
        if body.blocked:
            conn.execute("DELETE FROM user_sessions WHERE user_id=%s", (uid,))
        audit(conn, user, "user_block" if body.blocked else "user_unblock", "user", uid)
    return {"ok": True}


class DepositIn(Input):
    user_id: int
    kind: Literal["deposit", "withdrawal"]
    amount: Money
    currency: Literal["USDT", "USDC", "USD"] = "USDT"
    note: str | None = Field(None, max_length=200)


@router.get("/deposits")
def deposits(user_id: int | None = None, limit: int = Query(100, ge=1, le=500), user=Depends(admin_user)):
    with storage.connect() as conn:
        rows = conn.execute("""SELECT id,user_id,kind,amount,currency,note,created_at FROM deposits
            WHERE (%s::bigint IS NULL OR user_id=%s) ORDER BY id DESC LIMIT %s""", (user_id, user_id, limit)).fetchall()
    return [{"id": r[0], "user_id": r[1], "kind": r[2], "amount": str(r[3]), "currency": r[4], "note": r[5],
             "created_at": r[6].isoformat()} for r in rows]


@router.post("/deposits")
def add_deposit(body: DepositIn, user=Depends(admin_user)):
    if body.amount <= 0:
        raise HTTPException(422, "Сумма должна быть больше нуля.")
    with storage.connect() as conn:
        if not conn.execute("SELECT 1 FROM users WHERE id=%s", (body.user_id,)).fetchone():
            raise HTTPException(404, "Пользователь не найден.")
        row = conn.execute("""INSERT INTO deposits(user_id,kind,amount,currency,note,created_by) VALUES(%s,%s,%s,%s,%s,%s)
            RETURNING id""", (body.user_id, body.kind, body.amount, body.currency, body.note, user[0])).fetchone()
        audit(conn, user, "deposit_add", "deposit", row[0],
              {"user": body.user_id, "kind": body.kind, "amount": str(body.amount), "currency": body.currency})
    return {"id": row[0]}


class LessonIn(Input):
    module_code: str = Field(pattern=r"^[a-z0-9_-]{2,20}$")
    module_title: str = Field(min_length=1, max_length=80)
    module_order: int = Field(ge=1, le=99)
    order_index: int = Field(ge=1, le=99)
    title: str = Field(min_length=1, max_length=120)
    content_md: str = Field(min_length=1, max_length=20000)
    xp_reward: int = Field(20, ge=0, le=200)
    is_published: bool = False


class QuestionIn(Input):
    question: str = Field(min_length=1, max_length=300)
    options: list[str] = Field(min_length=2, max_length=6)
    correct_idx: int = Field(ge=0, le=5)
    explanation: str | None = Field(None, max_length=500)


class Questions(Input):
    questions: list[QuestionIn] = Field(max_length=20)


@router.get("/lessons")
def lessons(user=Depends(admin_user)):
    with storage.connect() as conn:
        rows = conn.execute("""SELECT l.id,l.module_code,l.module_title,l.module_order,l.order_index,l.title,l.xp_reward,
            l.is_published,l.version,(SELECT count(*) FROM quiz_questions q WHERE q.lesson_id=l.id)
            FROM lessons l ORDER BY l.module_order,l.module_code,l.order_index""").fetchall()
    keys = ("id", "module_code", "module_title", "module_order", "order_index", "title", "xp_reward", "published", "version", "questions")
    return [dict(zip(keys, r)) for r in rows]


@router.get("/lessons/{lesson_id}")
def lesson_full(lesson_id: int, user=Depends(admin_user)):
    with storage.connect() as conn:
        row = conn.execute("""SELECT id,module_code,module_title,module_order,order_index,title,content_md,xp_reward,
            is_published FROM lessons WHERE id=%s""", (lesson_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Урок не найден.")
        questions = conn.execute("""SELECT question,options,correct_idx,explanation FROM quiz_questions
            WHERE lesson_id=%s ORDER BY id""", (lesson_id,)).fetchall()
    keys = ("id", "module_code", "module_title", "module_order", "order_index", "title", "content_md", "xp_reward", "is_published")
    return {**dict(zip(keys, row)), "questions": [dict(zip(("question", "options", "correct_idx", "explanation"), q)) for q in questions]}


@router.post("/lessons")
def lesson_create(body: LessonIn, user=Depends(admin_user)):
    try:
        with storage.connect() as conn:
            row = conn.execute("""INSERT INTO lessons(module_code,module_title,module_order,order_index,title,content_md,
                xp_reward,is_published) VALUES(%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                               (body.module_code, body.module_title, body.module_order, body.order_index, body.title,
                                body.content_md, body.xp_reward, body.is_published)).fetchone()
            audit(conn, user, "lesson_create", "lesson", row[0], {"title": body.title})
    except UniqueViolation:
        raise HTTPException(409, "Урок с таким модулем и номером уже есть.") from None
    return {"id": row[0]}


@router.put("/lessons/{lesson_id}")
def lesson_update(lesson_id: int, body: LessonIn, user=Depends(admin_user)):
    try:
        with storage.connect() as conn:
            row = conn.execute("""UPDATE lessons SET module_code=%s,module_title=%s,module_order=%s,order_index=%s,title=%s,
                content_md=%s,xp_reward=%s,is_published=%s,version=version+1 WHERE id=%s RETURNING id""",
                               (body.module_code, body.module_title, body.module_order, body.order_index, body.title,
                                body.content_md, body.xp_reward, body.is_published, lesson_id)).fetchone()
            if not row:
                raise HTTPException(404, "Урок не найден.")
            audit(conn, user, "lesson_update", "lesson", lesson_id, {"published": body.is_published})
    except UniqueViolation:
        raise HTTPException(409, "Урок с таким модулем и номером уже есть.") from None
    return {"ok": True}


@router.put("/lessons/{lesson_id}/questions")
def questions_replace(lesson_id: int, body: Questions, user=Depends(admin_user)):
    for q in body.questions:
        if q.correct_idx >= len(q.options):
            raise HTTPException(422, "Номер правильного ответа выходит за список вариантов.")
    with storage.connect() as conn:
        if not conn.execute("SELECT 1 FROM lessons WHERE id=%s", (lesson_id,)).fetchone():
            raise HTTPException(404, "Урок не найден.")
        conn.execute("DELETE FROM quiz_questions WHERE lesson_id=%s", (lesson_id,))
        for q in body.questions:
            conn.execute("""INSERT INTO quiz_questions(lesson_id,question,options,correct_idx,explanation)
                VALUES(%s,%s,%s::jsonb,%s,%s)""", (lesson_id, q.question, json.dumps(q.options, ensure_ascii=False),
                                                  q.correct_idx, q.explanation))
        conn.execute("UPDATE lessons SET version=version+1 WHERE id=%s", (lesson_id,))
        audit(conn, user, "questions_replace", "lesson", lesson_id, {"count": len(body.questions)})
    return {"ok": True}


class BroadcastIn(Input):
    text: str = Field(min_length=1, max_length=3500)
    segment: Literal["all", "active_7d", "learners"] = "all"


@router.get("/broadcasts")
def broadcasts(user=Depends(admin_user)):
    with storage.connect() as conn:
        rows = conn.execute("""SELECT id,text_html,segment->>'name',status,total,sent,failed,created_at FROM broadcasts
            ORDER BY id DESC LIMIT 30""").fetchall()
    return [{"id": r[0], "text": r[1], "segment": r[2], "status": r[3], "total": r[4], "sent": r[5], "failed": r[6],
             "created_at": r[7].isoformat()} for r in rows]


@router.post("/broadcasts")
def broadcast_create(body: BroadcastIn, user=Depends(admin_user)):
    with storage.connect() as conn:
        audience = conn.execute(f"SELECT count(*) FROM users u WHERE {SEGMENTS[body.segment]}").fetchone()[0]
        row = conn.execute("""INSERT INTO broadcasts(created_by,text_html,segment,status,total) VALUES(%s,%s,%s::jsonb,'draft',%s)
            RETURNING id""", (user[0], body.text, json.dumps({"name": body.segment}), audience)).fetchone()
        audit(conn, user, "broadcast_draft", "broadcast", row[0], {"segment": body.segment, "audience": audience})
    return {"id": row[0], "audience": audience}


@router.post("/broadcasts/{bid}/confirm")
def broadcast_confirm(bid: int, user=Depends(admin_user)):
    with storage.connect() as conn:
        row = conn.execute("SELECT status,segment->>'name' FROM broadcasts WHERE id=%s FOR UPDATE", (bid,)).fetchone()
        if not row:
            raise HTTPException(404, "Рассылка не найдена.")
        if row[0] != "draft":
            raise HTTPException(409, "Рассылка уже запущена или завершена.")
        conn.execute(f"""INSERT INTO broadcast_deliveries(broadcast_id,user_id,status) SELECT %s,u.id,'pending'
            FROM users u WHERE {SEGMENTS[row[1]]} ON CONFLICT DO NOTHING""", (bid,))
        total = conn.execute("SELECT count(*) FROM broadcast_deliveries WHERE broadcast_id=%s", (bid,)).fetchone()[0]
        conn.execute("UPDATE broadcasts SET status='sending',total=%s WHERE id=%s", (total, bid))
        audit(conn, user, "broadcast_confirm", "broadcast", bid, {"total": total})
    return {"total": total}


@router.post("/broadcasts/{bid}/cancel")
def broadcast_cancel(bid: int, user=Depends(admin_user)):
    with storage.connect() as conn:
        row = conn.execute("""UPDATE broadcasts SET status='cancelled',finished_at=now()
            WHERE id=%s AND status IN ('draft','sending') RETURNING id""", (bid,)).fetchone()
        if not row:
            raise HTTPException(409, "Эту рассылку отменить нельзя.")
        conn.execute("UPDATE broadcast_deliveries SET status='cancelled' WHERE broadcast_id=%s AND status='pending'", (bid,))
        audit(conn, user, "broadcast_cancel", "broadcast", bid)
    return {"ok": True}


@router.get("/audit")
def audit_log(limit: int = Query(50, ge=1, le=200), user=Depends(admin_user)):
    with storage.connect() as conn:
        rows = conn.execute("""SELECT id,admin_user_id,action,entity_type,entity_id,details,created_at FROM admin_audit_log
            ORDER BY id DESC LIMIT %s""", (limit,)).fetchall()
    return [{"id": r[0], "admin": r[1], "action": r[2], "entity": r[3], "entity_id": r[4], "details": r[5],
             "at": r[6].isoformat()} for r in rows]


def table(conn, kind):
    if kind == "users":
        rows = conn.execute("""SELECT u.id,u.telegram_id,u.username,u.first_name,u.created_at,u.last_active_at,u.is_blocked,
            u.xp_total,u.level,COALESCE((SELECT sum(CASE kind WHEN 'deposit' THEN amount ELSE -amount END)
            FROM deposits d WHERE d.user_id=u.id),0) FROM users u ORDER BY u.id LIMIT %s""", (export.MAX_ROWS,)).fetchall()
        return ["id", "telegram_id", "username", "имя", "создан", "активность", "заблокирован", "xp", "уровень", "депозиты нетто"], rows
    if kind == "deposits":
        rows = conn.execute("""SELECT id,user_id,kind,amount,currency,note,created_by,created_at FROM deposits
            ORDER BY id LIMIT %s""", (export.MAX_ROWS,)).fetchall()
        return ["id", "user_id", "тип", "сумма", "валюта", "комментарий", "кто внёс", "дата"], rows
    if kind == "trades":
        rows = conn.execute("""SELECT user_id,mode,symbol,side,COALESCE(pnl_net,pnl_gross-fee_total),opened_at,closed_at
            FROM trades WHERE status IN ('closed','liquidated') ORDER BY closed_at,id LIMIT %s""", (export.MAX_ROWS,)).fetchall()
        rows += conn.execute("""SELECT b.user_id,b.mode,e.symbol,e.payload->>'side',e.net_pnl,e.created_at,e.closed_at
            FROM exchange_entries e JOIN bot_instances b ON b.id=e.bot_id WHERE e.state='closed' ORDER BY e.closed_at
            LIMIT %s""", (export.MAX_ROWS,)).fetchall()
        return ["user_id", "среда", "символ", "сторона", "pnl нетто", "открыта", "закрыта"], rows
    ids = [r[0] for r in conn.execute("SELECT id FROM users ORDER BY id LIMIT 5000").fetchall()]
    rows = []
    for uid in ids:
        data, _ = user_metrics(conn, uid)
        for mode, m in data.items():
            if m["trades"]:
                rows.append([uid, mode, m["trades"], m["winrate"], m["profit_factor"], m["rr"], m["avg_r"],
                             m["max_drawdown"], m["max_drawdown_pct"], m["net_pnl"]])
    return ["user_id", "среда", "сделок", "winrate %", "profit factor", "R/R", "средний R", "max drawdown", "max drawdown %",
            "pnl нетто"], rows


def numeric(rows):
    return [[Decimal(v) if isinstance(v, str) and _is_number(v) else v for v in row] for row in rows]


def _is_number(text):
    try:
        Decimal(text)
        return True
    except Exception:
        return False


@router.get("/export/{kind}.{fmt}")
def export_table(kind: Literal["users", "deposits", "trades", "metrics"], fmt: Literal["csv", "xlsx"],
                 user=Depends(admin_user)):
    with storage.connect() as conn:
        header, rows = table(conn, kind)
        audit(conn, user, "export", "table", kind, {"format": fmt, "rows": len(rows)})
    rows = numeric([list(r) for r in rows]) if kind == "metrics" else [list(r) for r in rows]
    if fmt == "csv":
        body, media = export.to_csv(header, rows), "text/csv; charset=utf-8"
    else:
        body, media = export.to_xlsx(header, rows, kind), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return Response(body, media_type=media, headers={"Content-Disposition": f'attachment; filename="trademaster-{kind}.{fmt}"'})
