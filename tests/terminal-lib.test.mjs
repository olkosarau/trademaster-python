import test from "node:test";
import assert from "node:assert/strict";
import * as L from "../app/static/terminal-lib.js";

test("cleanNumber", () => {
  assert.equal(L.cleanNumber("0,5"), "0.5");
  assert.equal(L.cleanNumber(" 10 "), "10");
  for (const bad of ["", "abc", "-1", "0", "1e5", "1.123456789", "1.", ".5", null]) assert.equal(L.cleanNumber(bad), null, String(bad));
});
test("decimals and floorToStep", () => {
  assert.equal(L.decimals("0.001"), 3);
  assert.equal(L.decimals("10"), 0);
  assert.equal(L.floorToStep(0.0399999, "0.001"), "0.039");
  assert.equal(L.floorToStep(0.04, "0.001"), "0.040");
  assert.equal(L.floorToStep(0.3, "0.1"), "0.3");
  assert.equal(L.floorToStep(-1, "0.1"), "0");
});
test("qtyFromRisk matches 1% of 10000 over 500 stop distance", () => {
  assert.equal(L.qtyFromRisk({ equity: 10000, riskPct: 1, entry: 50000, stop: 49500, step: "0.001" }), "0.200");
  assert.equal(L.qtyFromRisk({ equity: 10000, riskPct: 1, entry: 50000, stop: 50000, step: "0.001" }), "");
  assert.equal(L.qtyFromRisk({ equity: 0, riskPct: 1, entry: 50000, stop: 49500, step: "0.001" }), "");
});
test("preview flags", () => {
  const ok = L.preview({ side: "Buy", entry: 50000, qty: 0.04, stop: 49500, target: 51000, leverage: 5, equity: 10000, minQty: 0.001, minNotional: 5 });
  assert.deepEqual(ok.notes, []);
  assert.equal(ok.risk, 20); assert.equal(ok.rr, 2); assert.equal(ok.margin, 400);
  assert.ok(Math.abs(ok.liq - 40250) < 1e-6);
  const bad = L.preview({ side: "Buy", entry: 50000, qty: 0.5, stop: 50500, target: 50100, leverage: 50, equity: 10000, minQty: 0.001, minNotional: 5 });
  assert.ok(bad.notes.some((n) => n.includes("Стоп должен быть ниже")));
  assert.ok(bad.notes.some((n) => n.includes("Плечо")));
  const none = L.preview({ side: "Sell", entry: 100, qty: 1, stop: 0, target: 0, leverage: 2, equity: 10000, minQty: 0.1, minNotional: 5 });
  assert.ok(none.notes.includes("Стоп-лосс обязателен"));
  const rr = L.preview({ side: "Sell", entry: 100, qty: 1, stop: 105, target: 98, leverage: 2, equity: 10000, minQty: 0.1, minNotional: 5 });
  assert.ok(rr.notes.includes("R/R ниже 1.5"));
});
test("chartScale keeps levels in view", () => {
  const s = L.chartScale([{ h: 110, l: 100 }], [120, 95, 0, NaN], 300);
  assert.ok(s.hi > 120 && s.lo < 95);
  assert.ok(s.y(120) < s.y(95));
  const flat = L.chartScale([], [], 300);
  assert.ok(flat.hi > flat.lo);
});
test("pickMessage and ids", () => {
  assert.equal(L.pickMessage({ code: "X", message: "m" }), "m");
  assert.equal(L.pickMessage("s"), "s");
  assert.match(L.pickMessage(undefined), /Ошибка/);
  assert.notEqual(L.newClientId(), L.newClientId());
  assert.ok(/^[A-Za-z0-9_-]{8,36}$/.test(L.newClientId()));
});
test("parseCandles", () => {
  assert.deepEqual(L.parseCandles([{ t: 1, o: "1", h: "2", l: "0.5", c: "1.5" }]), [{ t: 1, o: 1, h: 2, l: 0.5, c: 1.5 }]);
});
