import unittest
from decimal import Decimal

from app import academy_content, assistant, export, metrics, mentor, sim


class ContentTests(unittest.TestCase):
    def test_every_lesson_is_complete(self):
        seen = set()
        for lesson in academy_content.LESSONS:
            self.assertIn(lesson["module"], academy_content.MODULES)
            key = (lesson["module"], lesson["order"])
            self.assertNotIn(key, seen)
            seen.add(key)
            self.assertGreater(len(lesson["md"].split()), 120, lesson["title"])
            self.assertGreaterEqual(len(lesson["quiz"]), 3, lesson["title"])
            for question, options, correct, why in lesson["quiz"]:
                self.assertTrue(2 <= len(options) <= 6 and 0 <= correct < len(options))
                self.assertTrue(why)

    def test_lessons_cover_path_from_setup_to_first_trade(self):
        titles = " ".join(l["title"] for l in academy_content.LESSONS).lower()
        for word in ("телефон", "компьютер", "2fa", "регистрация", "demo", "первая сделка", "api-ключ", "робот"):
            self.assertIn(word, titles)


class SimTests(unittest.TestCase):
    def test_scenarios_are_deterministic_and_well_formed(self):
        for seed, level, drift, segments, hint in sim.SCENARIOS:
            before, after = sim.build(seed, drift, segments)
            self.assertEqual((len(before), len(after)), (sim.BEFORE, sum(s[0] for s in segments)))
            self.assertEqual(sim.build(seed, drift, segments), (before, after))
            for c in before + after:
                self.assertTrue(c["l"] <= min(c["o"], c["c"]) and c["h"] >= max(c["o"], c["c"]) > 0)
            self.assertEqual(after[0]["o"], before[-1]["c"])

    @staticmethod
    def candles(*rows):
        return [{"t": i, "o": o, "h": h, "l": l, "c": c} for i, (o, h, l, c) in enumerate(rows)]

    def test_long_take_profit(self):
        out = sim.simulate("Buy", "98", "104", self.candles((100, 101, 99, 100.5), (100.5, 104.5, 100, 104)))
        self.assertEqual((out["result"], out["exit"], out["index"]), ("tp", Decimal("104"), 1))
        self.assertEqual(out["rr"], Decimal("2.000"))
        self.assertEqual(out["score"], 100)

    def test_stop_wins_when_both_levels_touched_in_one_candle(self):
        out = sim.simulate("Buy", "98", "104", self.candles((100, 105, 97, 100)))
        self.assertEqual(out["result"], "sl")
        self.assertEqual(out["rr"], Decimal("-1.000"))

    def test_short_and_timeout(self):
        out = sim.simulate("Sell", "102", "96", self.candles((100, 101, 99, 99.5), (99.5, 100, 98, 99)))
        self.assertEqual(out["result"], "open")
        self.assertEqual(out["rr"], Decimal("0.500"))

    def test_rejects_stop_on_wrong_side(self):
        with self.assertRaises(ValueError):
            sim.simulate("Buy", "101", "104", self.candles((100, 101, 99, 100)))
        with self.assertRaises(ValueError):
            sim.simulate("Sell", "98", "96", self.candles((100, 101, 99, 100)))


class MetricsTests(unittest.TestCase):
    def test_basic_metrics(self):
        trades = [{"pnl": "10", "risk": "5"}, {"pnl": "-5", "risk": "5"}, {"pnl": "-5", "risk": "5"}, {"pnl": "20", "risk": "5"}]
        m = metrics.compute(trades, base=100)
        self.assertEqual((m["trades"], m["wins"], m["losses"]), (4, 2, 2))
        self.assertEqual(m["winrate"], Decimal(50))
        self.assertEqual(m["profit_factor"], Decimal(3))
        self.assertEqual(m["rr"], Decimal(3))
        self.assertEqual(m["avg_r"], Decimal(1))
        self.assertEqual(m["net_pnl"], Decimal(20))
        self.assertEqual(m["max_drawdown"], Decimal(10))
        self.assertAlmostEqual(float(m["max_drawdown_pct"]), 10 / 110 * 100, places=6)
        self.assertEqual(m["max_losing_streak"], 2)

    def test_no_losses_and_empty(self):
        m = metrics.compute([{"pnl": "5", "risk": None}])
        self.assertIsNone(m["profit_factor"])
        self.assertTrue(metrics.rounded(m)["profit_factor_infinite"])
        empty = metrics.compute([])
        self.assertEqual((empty["trades"], empty["winrate"], empty["max_drawdown"]), (0, None, 0))

    def test_drawdown_without_base_is_absolute_and_has_no_percent(self):
        m = metrics.compute([{"pnl": "-5"}, {"pnl": "-5"}])
        self.assertEqual(m["max_drawdown"], 10)  # от нулевой точки накопленного результата
        self.assertIsNone(m["max_drawdown_pct"])  # пик равен нулю, процент не определён


class ExportTests(unittest.TestCase):
    def test_csv_protects_formulas_and_keeps_numbers(self):
        data = export.to_csv(["a", "b"], [["=SUM(A1)", Decimal("-5.5")], ["@x", 3]]).decode("utf-8-sig")
        self.assertIn("'=SUM(A1)", data)
        self.assertIn("'@x", data)
        self.assertIn("-5.5", data)
        self.assertNotIn("'-5.5", data)

    def test_xlsx_is_valid_zip_with_sheet(self):
        import io
        import zipfile
        raw = export.to_xlsx(["Имя", "PnL"], [["Иван <&>", Decimal("1.5")]])
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            self.assertIn("xl/worksheets/sheet1.xml", z.namelist())
            sheet = z.read("xl/worksheets/sheet1.xml").decode()
        self.assertIn("Иван &lt;&amp;&gt;", sheet)
        self.assertIn("<v>1.5</v>", sheet)


class MentorTests(unittest.TestCase):
    def test_redacts_keys_and_secrets(self):
        text = "мой ключ sk-ant-abcdefghijklmnopqrstuvwxyz012345 и secret Ab3dEf7hIj9kLm2nOp5qRs8tUv"
        out = mentor.redact(text)
        self.assertNotIn("sk-ant", out)
        self.assertNotIn("Ab3dEf7hIj9kLm2nOp5qRs8tUv", out)
        self.assertEqual(mentor.redact("что такое стоп-лосс на Bitcoin?"), "что такое стоп-лосс на Bitcoin?")

    def test_provider_requests_use_fixed_hosts(self):
        url, headers, body = mentor.request_for("anthropic", "k", "sys", [{"role": "user", "content": "q"}], "m")
        self.assertTrue(url.startswith("https://api.anthropic.com/"))
        self.assertEqual(body["system"], "sys")
        url, headers, body = mentor.request_for("openai", "k", "sys", [{"role": "user", "content": "q"}], "m")
        self.assertTrue(url.startswith("https://api.openai.com/"))
        self.assertEqual(body["messages"][0], {"role": "system", "content": "sys"})

    def test_parse_replies(self):
        self.assertEqual(mentor.parse_reply("anthropic", {"content": [{"type": "text", "text": " Привет "}],
                                                            "usage": {"input_tokens": 3, "output_tokens": 4}}), ("Привет", 3, 4))
        self.assertEqual(mentor.parse_reply("openai", {"choices": [{"message": {"content": "ok"}}],
                                                         "usage": {"prompt_tokens": 1, "completion_tokens": 2}}), ("ok", 1, 2))

    def test_key_format(self):
        import re
        self.assertTrue(re.fullmatch(mentor.KEY_FORMAT["anthropic"], "sk-ant-api03-" + "a" * 40))
        self.assertFalse(re.fullmatch(mentor.KEY_FORMAT["anthropic"], "sk-" + "a" * 40))
        self.assertTrue(re.fullmatch(mentor.KEY_FORMAT["openai"], "sk-proj-" + "a" * 40))


class AssistantTests(unittest.TestCase):
    def test_parse_commands(self):
        self.assertEqual(assistant.parse("/status"), ("status", ""))
        self.assertEqual(assistant.parse("/ask@TradeBot что такое R/R?"), ("ask", "что такое R/R?"))
        self.assertEqual(assistant.parse("привет"), ("ask", "привет"))
        self.assertEqual(assistant.parse("/unknown x"), ("help", ""))

    def test_formatters(self):
        self.assertIn("Demo: заблокирован (Потеря связи)", assistant.fmt_status([("bybit_demo", "halted", "Потеря связи")]))
        self.assertIn("Paper: 10000", assistant.fmt_balance([("paper", Decimal("10000"), None, "USDT")]))
        self.assertEqual(assistant.fmt_positions([], []), "Открытых позиций нет.")
        self.assertLessEqual(len(assistant.clip("x" * 10000)), 3900)

    def test_help_lists_all_commands(self):
        for command, _ in assistant.COMMANDS:
            self.assertIn("/" + command, assistant.HELP)


if __name__ == "__main__":
    unittest.main()
