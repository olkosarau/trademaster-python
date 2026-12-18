from decimal import Decimal
import json

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field
from typing import Literal

from . import sim, storage
from .cabinet import principal
from .models import Input, Money

router = APIRouter(prefix="/api/v1/academy")
PASS = Decimal("0.7")


def award(conn, uid, source, source_id, amount):
    """Начисляет XP один раз на (источник, объект). Возвращает начисленное количество."""
    row = conn.execute("""INSERT INTO xp_events(user_id,source,source_id,amount) VALUES(%s,%s,%s,%s)
        ON CONFLICT DO NOTHING RETURNING id""", (uid, source, str(source_id), amount)).fetchone()
    if not row or not amount:
        return 0
    conn.execute("UPDATE users SET xp_total=xp_total+%s, level=1+(xp_total+%s)/100 WHERE id=%s", (amount, amount, uid))
    return amount


def lesson_row(conn, lesson_id):
    row = conn.execute("""SELECT id,module_code,module_order,order_index,title,content_md,xp_reward,module_title
        FROM lessons WHERE id=%s AND is_published""", (lesson_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Урок не найден.")
    return row


@router.get("/map")
def learning_map(user=Depends(principal)):
    with storage.connect() as conn:
        rows = conn.execute("""SELECT l.id,l.module_code,l.module_order,l.order_index,l.title,l.xp_reward,l.module_title,
            p.completed_at IS NOT NULL,p.best_score FROM lessons l
            LEFT JOIN user_progress p ON p.lesson_id=l.id AND p.user_id=%s
            WHERE l.is_published ORDER BY l.module_order,l.module_code,l.order_index""", (user[0],)).fetchall()
        me = conn.execute("SELECT xp_total,level FROM users WHERE id=%s", (user[0],)).fetchone()
    modules = {}
    for lid, code, order, idx, title, xp, mtitle, done, best in rows:
        module = modules.setdefault(code, {"code": code, "title": mtitle or code, "lessons": []})
        module["lessons"].append({"id": lid, "title": title, "xp": xp, "done": bool(done),
                                  "best": str(best) if best is not None else None})
    total = len(rows)
    done = sum(1 for r in rows if r[7])
    return {"xp": me[0], "level": me[1], "total": total, "done": done, "modules": list(modules.values())}


@router.get("/lessons/{lesson_id}")
def lesson(lesson_id: int, user=Depends(principal)):
    with storage.connect() as conn:
        lid, code, order, idx, title, md, xp, mtitle = lesson_row(conn, lesson_id)
        neighbours = conn.execute("""SELECT id FROM lessons WHERE is_published ORDER BY module_order,module_code,order_index""").fetchall()
        ids = [r[0] for r in neighbours]
        questions = conn.execute("SELECT count(*) FROM quiz_questions WHERE lesson_id=%s", (lid,)).fetchone()[0]
        progress = conn.execute("SELECT completed_at IS NOT NULL,best_score FROM user_progress WHERE user_id=%s AND lesson_id=%s",
                                (user[0], lid)).fetchone()
    at = ids.index(lid)
    return {"id": lid, "title": title, "module": mtitle or code, "content": md, "xp": xp, "questions": questions,
            "done": bool(progress and progress[0]), "best": str(progress[1]) if progress and progress[1] is not None else None,
            "prev": ids[at - 1] if at else None, "next": ids[at + 1] if at + 1 < len(ids) else None}


@router.get("/lessons/{lesson_id}/quiz")
def quiz(lesson_id: int, user=Depends(principal)):
    with storage.connect() as conn:
        lesson_row(conn, lesson_id)
        rows = conn.execute("SELECT id,question,options FROM quiz_questions WHERE lesson_id=%s ORDER BY id",
                            (lesson_id,)).fetchall()
    return {"pass_percent": int(PASS * 100),
            "questions": [{"id": r[0], "question": r[1], "options": r[2]} for r in rows]}


class Answers(Input):
    answers: dict[int, int] = Field(max_length=40)


def grade(questions, answers):
    """questions: [(id, correct_idx, option_count)]; возвращает (доля правильных, id→верно)."""
    if {q[0] for q in questions} != set(answers):
        raise ValueError("Ответьте на все вопросы.")
    verdict = {}
    for qid, correct, count in questions:
        if not 0 <= answers[qid] < count:
            raise ValueError("Неверный вариант ответа.")
        verdict[qid] = answers[qid] == correct
    return Decimal(sum(verdict.values())) / Decimal(len(verdict)), verdict


@router.post("/lessons/{lesson_id}/quiz")
def submit_quiz(lesson_id: int, body: Answers, user=Depends(principal)):
    with storage.connect() as conn:
        lesson_row(conn, lesson_id)
        rows = conn.execute("""SELECT id,correct_idx,explanation,jsonb_array_length(options) FROM quiz_questions
            WHERE lesson_id=%s ORDER BY id""", (lesson_id,)).fetchall()
        if not rows:
            raise HTTPException(409, "У этого урока нет вопросов. Отметьте его как прочитанный.")
        try:
            score, verdict = grade([(r[0], r[1], r[3]) for r in rows], body.answers)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        passed = score >= PASS
        conn.execute("""INSERT INTO quiz_attempts(user_id,lesson_id,question_ids,answers,score,passed)
            VALUES(%s,%s,%s,%s::jsonb,%s,%s)""", (user[0], lesson_id, [r[0] for r in rows],
                                                  json.dumps({str(k): v for k, v in body.answers.items()}), score, passed))
        gained = 0
        if passed:
            conn.execute("""INSERT INTO user_progress(user_id,lesson_id,best_score,completed_at) VALUES(%s,%s,%s,now())
                ON CONFLICT (user_id,lesson_id) DO UPDATE SET best_score=GREATEST(user_progress.best_score,EXCLUDED.best_score),
                completed_at=COALESCE(user_progress.completed_at,now())""", (user[0], lesson_id, score))
            gained = award(conn, user[0], "lesson", lesson_id,
                           conn.execute("SELECT xp_reward FROM lessons WHERE id=%s", (lesson_id,)).fetchone()[0])
    return {"score": str(score), "passed": passed, "xp": gained,
            "results": [{"id": r[0], "correct": verdict[r[0]], "right": r[1], "why": r[2]} for r in rows]}


@router.post("/lessons/{lesson_id}/complete")
def complete(lesson_id: int, user=Depends(principal)):
    """Для уроков без вопросов."""
    with storage.connect() as conn:
        lesson_row(conn, lesson_id)
        if conn.execute("SELECT 1 FROM quiz_questions WHERE lesson_id=%s LIMIT 1", (lesson_id,)).fetchone():
            raise HTTPException(409, "Сначала пройдите вопросы урока.")
        conn.execute("""INSERT INTO user_progress(user_id,lesson_id,best_score,completed_at) VALUES(%s,%s,1,now())
            ON CONFLICT (user_id,lesson_id) DO UPDATE SET completed_at=COALESCE(user_progress.completed_at,now())""",
                     (user[0], lesson_id))
        gained = award(conn, user[0], "lesson", lesson_id,
                       conn.execute("SELECT xp_reward FROM lessons WHERE id=%s", (lesson_id,)).fetchone()[0])
    return {"xp": gained}


@router.get("/sim")
def scenarios(user=Depends(principal)):
    with storage.connect() as conn:
        rows = conn.execute("""SELECT s.id,s.difficulty,s.symbol,s.timeframe,COALESCE(MAX(a.score),NULL)
            FROM sim_scenarios s LEFT JOIN sim_attempts a ON a.scenario_id=s.id AND a.user_id=%s
            WHERE s.is_published GROUP BY s.id ORDER BY s.difficulty,s.id""", (user[0],)).fetchall()
    return [{"id": r[0], "difficulty": r[1], "symbol": r[2], "timeframe": r[3], "best": r[4]} for r in rows]


@router.get("/sim/{scenario_id}")
def scenario(scenario_id: int, user=Depends(principal)):
    with storage.connect() as conn:
        row = conn.execute("""SELECT id,difficulty,symbol,timeframe,candles_before FROM sim_scenarios
            WHERE id=%s AND is_published""", (scenario_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Сценарий не найден.")
    return {"id": row[0], "difficulty": row[1], "symbol": row[2], "timeframe": row[3], "candles": row[4]}


class Attempt(Input):
    side: Literal["Buy", "Sell"]
    stop_loss: Money
    take_profit: Money | None = None


@router.post("/sim/{scenario_id}/attempt")
def attempt(scenario_id: int, body: Attempt, user=Depends(principal)):
    with storage.connect() as conn:
        row = conn.execute("SELECT candles_after,hint_md FROM sim_scenarios WHERE id=%s AND is_published",
                           (scenario_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Сценарий не найден.")
        after, hint = row
        try:
            out = sim.simulate(body.side, body.stop_loss, body.take_profit, after)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        conn.execute("""INSERT INTO sim_attempts(user_id,scenario_id,side,entry,stop_loss,take_profit,result,rr_realized,score)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""", (user[0], scenario_id, body.side, out["entry"], body.stop_loss,
                                                    body.take_profit, out["result"], out["rr"], out["score"]))
        gained = award(conn, user[0], "sim", scenario_id, 15) if out["score"] >= 70 else 0
    return {"result": out["result"], "entry": str(out["entry"]), "exit": str(out["exit"]), "index": out["index"],
            "rr": str(out["rr"]), "planned_rr": str(out["planned_rr"]), "score": out["score"], "xp": gained,
            "candles": after, "hint": hint}
