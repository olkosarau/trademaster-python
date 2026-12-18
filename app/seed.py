"""Первичная загрузка учебных материалов. Идемпотентна: существующие уроки и сценарии не трогает."""
import json

from . import sim, storage
from .academy_content import LESSONS, MODULES


def run():
    with storage.connect() as conn:
        for lesson in LESSONS:
            order, title = MODULES[lesson["module"]]
            row = conn.execute("""INSERT INTO lessons(module_code,module_order,order_index,title,content_md,xp_reward,
                is_published,module_title) VALUES(%s,%s,%s,%s,%s,%s,true,%s)
                ON CONFLICT (module_code,order_index) DO NOTHING RETURNING id""",
                (lesson["module"], order, lesson["order"], lesson["title"], lesson["md"].strip(), lesson["xp"], title)).fetchone()
            if row:
                for question, options, correct, why in lesson["quiz"]:
                    conn.execute("""INSERT INTO quiz_questions(lesson_id,question,options,correct_idx,explanation)
                        VALUES(%s,%s,%s::jsonb,%s,%s)""", (row[0], question, json.dumps(options, ensure_ascii=False), correct, why))
        if not conn.execute("SELECT 1 FROM sim_scenarios LIMIT 1").fetchone():
            for seed, level, drift, segments, hint in sim.SCENARIOS:
                before, after = sim.build(seed, drift, segments)
                conn.execute("""INSERT INTO sim_scenarios(module_code,difficulty,symbol,timeframe,candles_before,candles_after,
                    hint_md,is_published) VALUES('basics',%s,'SIM/USDT','15m',%s::jsonb,%s::jsonb,%s,true)""",
                    (level, json.dumps(before), json.dumps(after), hint))
