// Чистые функции терминала. Числа здесь — только для отображения и подсказок;
// решения о риске, объёме и исполнении всегда принимает сервер (Decimal).

export const MMR = 0.005;
export const TAKER = 0.00055;
export const NUMBER_RE = /^\d{1,16}(\.\d{1,8})?$/;

/** Строка из поля ввода → строка для API, либо null. Запятая допускается. */
export function cleanNumber(text) {
  const s = String(text ?? "").trim().replace(",", ".");
  return NUMBER_RE.test(s) && Number(s) > 0 ? s : null;
}

/** Количество знаков после запятой в шаге инструмента ("0.001" → 3). */
export function decimals(step) {
  const s = String(step);
  const i = s.indexOf(".");
  return i < 0 ? 0 : s.length - i - 1;
}

export function fmt(value, digits = 2) {
  const n = Number(value);
  if (!Number.isFinite(n)) return "—";
  return n.toLocaleString("ru-RU", { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

export function signed(value, digits = 2) {
  const n = Number(value);
  return Number.isFinite(n) ? (n > 0 ? "+" : "") + fmt(n, digits) : "—";
}

export function floorToStep(value, step) {
  const st = Number(step);
  if (!(st > 0) || !(value > 0)) return "0";
  const lots = Math.floor(value / st + 1e-9);
  return (lots * st).toFixed(decimals(step));
}

/** Объём под риск в % от эквити. Возвращает строку для поля ввода или "". */
export function qtyFromRisk({ equity, riskPct, entry, stop, step }) {
  const e = Number(entry), s = Number(stop), eq = Number(equity), r = Number(riskPct);
  if (!(e > 0) || !(s > 0) || e === s || !(eq > 0) || !(r > 0)) return "";
  const q = floorToStep((eq * r) / 100 / Math.abs(e - s), step);
  return Number(q) > 0 ? q : "";
}

/** Подсказки по заявке: риск, R/R, маржа, комиссия, ликвидация и список замечаний. */
export function preview({ side, entry, qty, stop, target, leverage, equity, minQty, minNotional }) {
  const e = Number(entry), q = Number(qty), s = Number(stop), t = Number(target), lev = Number(leverage);
  const out = { risk: null, riskPct: null, rr: null, margin: null, fee: null, liq: null, notes: [] };
  if (!(e > 0) || !(q > 0)) return out;
  const buy = side === "Buy";
  out.margin = (e * q) / lev;
  out.fee = e * q * TAKER;
  const d = (1 / lev - MMR) * e;
  out.liq = buy ? e - d : e + d;
  if (q < Number(minQty)) out.notes.push("Объём меньше минимального для инструмента");
  else if (e * q < Number(minNotional)) out.notes.push("Сумма сделки меньше минимальной");
  if (s > 0) {
    if (buy ? s >= e : s <= e) out.notes.push("Стоп должен быть " + (buy ? "ниже" : "выше") + " цены входа");
    else {
      out.risk = Math.abs(e - s) * q;
      out.riskPct = equity > 0 ? (out.risk / equity) * 100 : null;
      if (out.riskPct > 2) out.notes.push("Риск выше 2% эквити");
      if (buy ? s <= out.liq : s >= out.liq) out.notes.push("Ликвидация сработает раньше стопа");
      if (t > 0) {
        if (buy ? t <= e : t >= e) out.notes.push("Тейк-профит стоит не с той стороны");
        else {
          out.rr = Math.abs(t - e) / Math.abs(e - s);
          if (out.rr < 1.5) out.notes.push("R/R ниже 1.5");
        }
      }
    }
  } else out.notes.push("Стоп-лосс обязателен");
  if (lev > 10 || lev < 1) out.notes.push("Плечо в paper — от 1 до 10×");
  return out;
}

/** Геометрия свечного графика: границы цены и функции преобразования в пиксели. */
export function chartScale(candles, levels, height, pad = 18) {
  let lo = Infinity, hi = -Infinity;
  for (const c of candles) { lo = Math.min(lo, c.l); hi = Math.max(hi, c.h); }
  for (const v of levels) if (v > 0 && Number.isFinite(v)) { lo = Math.min(lo, v); hi = Math.max(hi, v); }
  if (!Number.isFinite(lo) || !Number.isFinite(hi)) { lo = 0.99; hi = 1.01; }
  else if (lo === hi) { lo *= 0.99; hi *= 1.01; }
  const margin = (hi - lo) * 0.04;
  lo -= margin; hi += margin;
  const y = (price) => pad + ((hi - price) / (hi - lo)) * (height - 2 * pad);
  return { lo, hi, y };
}

/** Строковые значения API → числа для графика. */
export function parseCandles(rows) {
  return rows.map((c) => ({ t: c.t, o: +c.o, h: +c.h, l: +c.l, c: +c.c })).filter((c) => c.h >= c.l);
}

export function pickMessage(detail) {
  if (detail && typeof detail === "object" && detail.message) return detail.message;
  if (typeof detail === "string") return detail;
  return "Ошибка запроса. Попробуйте ещё раз.";
}

export function newClientId() {
  if (globalThis.crypto?.randomUUID) return globalThis.crypto.randomUUID();
  const a = new Uint8Array(16);
  globalThis.crypto.getRandomValues(a);
  return Array.from(a, (b) => b.toString(16).padStart(2, "0")).join("");
}
