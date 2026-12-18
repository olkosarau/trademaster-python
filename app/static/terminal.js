import { chartScale, cleanNumber, decimals, fmt, newClientId, parseCandles, pickMessage, preview, qtyFromRisk, signed }
  from "./terminal-lib.js";

const $ = (s, r = document) => r.querySelector(s);
const tg = window.Telegram?.WebApp;
const botId = new URLSearchParams(location.search).get("bot");
const home = "/" + (botId ? "?bot=" + encodeURIComponent(botId) : "");
const slot = "tm.session." + (botId || "main") + "." + (tg?.initDataUnsafe?.hash || "outside");
const token = sessionStorage.getItem(slot) || "";
const REASONS = { sl: "Стоп", tp: "Тейк", liquidation: "Ликвидация", manual: "Вручную", sync: "Синхр." };

if (!token) location.replace(home);
$("#back").href = home;
tg?.ready();
tg?.expand?.();

const S = {
  symbol: "BTCUSDT", interval: "15m", catalog: new Map(), snap: null, candles: [], state: null,
  side: "Buy", kind: "market", qtyAuto: true, clientId: newClientId(), signalId: null,
};

// ---------- сеть ----------
async function api(path, method = "GET", body) {
  const headers = { Authorization: "Bearer " + token };
  if (body) headers["Content-Type"] = "application/json";
  let r;
  try {
    r = await fetch("/api/v1" + path, { method, headers, body: body ? JSON.stringify(body) : undefined });
  } catch {
    throw new Error("Нет связи с сервером. Повторите попытку.");
  }
  if (r.status === 401) {
    sessionStorage.removeItem(slot);
    location.replace(home);
    throw new Error("Сессия истекла. Откройте кабинет заново.");
  }
  const data = await r.json().catch(() => null);
  if (!r.ok) throw new Error(pickMessage(data?.detail));
  return data;
}

function say(text, kind = "") {
  const m = $("#message");
  m.textContent = text;
  m.className = kind;
}

function ask(text) {
  return new Promise((resolve) => (tg?.showConfirm ? tg.showConfirm(text, resolve) : resolve(confirm(text))));
}

function loop(fn, ms) {
  let busy = false;
  const tick = async () => {
    if (busy || document.hidden) return;
    busy = true;
    try { await fn(); $("#source").classList.remove("down"); }
    catch (e) { $("#source").classList.add("down"); $("#source").textContent = "нет данных"; }
    finally { busy = false; }
  };
  tick();
  setInterval(tick, ms);
  return tick;
}

// ---------- вспомогательное ----------
const rules = () => S.catalog.get(S.symbol);
const dp = () => decimals(rules()?.tick ?? "0.01");
const price = (v) => fmt(v, dp());
const entryRef = () => (S.kind === "limit" ? Number(cleanNumber($("#price").value)) || 0 : Number(S.snap?.last) || 0);
const equity = () => Number(S.state?.account.equity) || 0;
const pnlClass = (v) => (Number(v) > 0 ? "up" : Number(v) < 0 ? "down" : "");

function setText(el, text, cls) {
  el.textContent = text;
  if (cls !== undefined) el.className = cls;
}

// ---------- график ----------
function levels() {
  const out = [];
  const pos = S.state?.positions.find((p) => p.symbol === S.symbol);
  if (pos) {
    out.push({ p: Number(pos.avg_entry), c: "#3d8bfd", t: "вход" });
    if (Number(pos.stop_loss)) out.push({ p: Number(pos.stop_loss), c: "#ef5350", t: "SL", d: [6, 4] });
    if (Number(pos.take_profit)) out.push({ p: Number(pos.take_profit), c: "#26a69a", t: "TP", d: [6, 4] });
  }
  const lim = S.state?.limits.find((o) => o.symbol === S.symbol);
  if (lim) out.push({ p: Number(lim.price), c: "#f0b429", t: "лимит", d: [2, 4] });
  if (S.snap) out.push({ p: Number(S.snap.last), c: "#c0a9b1", t: "", d: [1, 3] });
  return out;
}

function drawChart() {
  const cv = $("#chart");
  const ratio = window.devicePixelRatio || 1;
  const w = cv.clientWidth, h = cv.clientHeight;
  if (!w || !h) return;
  if (cv.width !== Math.round(w * ratio) || cv.height !== Math.round(h * ratio)) {
    cv.width = Math.round(w * ratio);
    cv.height = Math.round(h * ratio);
  }
  const ctx = cv.getContext("2d");
  ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
  ctx.clearRect(0, 0, w, h);
  const candles = S.candles;
  if (!candles.length) return;
  const lv = levels();
  const { lo, hi, y } = chartScale(candles, lv.map((l) => l.p), h);
  const axis = 66, plotW = w - axis, cw = plotW / candles.length;
  ctx.font = "11px system-ui, sans-serif";
  ctx.fillStyle = "#c0a9b1";
  ctx.strokeStyle = "#49333d";
  ctx.lineWidth = 1;
  for (let i = 0; i <= 5; i++) {
    const v = hi - ((hi - lo) * i) / 5, yy = y(v);
    ctx.beginPath(); ctx.moveTo(0, yy); ctx.lineTo(plotW, yy); ctx.stroke();
    ctx.fillText(price(v), plotW + 6, yy + 4);
  }
  candles.forEach((c, i) => {
    const x = i * cw + cw / 2, up = c.c >= c.o;
    ctx.strokeStyle = ctx.fillStyle = up ? "#26a69a" : "#ef5350";
    ctx.beginPath(); ctx.moveTo(x, y(c.h)); ctx.lineTo(x, y(c.l)); ctx.stroke();
    const top = y(Math.max(c.o, c.c)), bh = Math.max(1, Math.abs(y(c.o) - y(c.c)));
    ctx.fillRect(x - Math.max(1, cw * 0.35), top, Math.max(2, cw * 0.7), bh);
  });
  for (const l of lv) {
    const yy = y(l.p);
    ctx.strokeStyle = l.c; ctx.fillStyle = l.c;
    ctx.setLineDash(l.d || []);
    ctx.beginPath(); ctx.moveTo(0, yy); ctx.lineTo(plotW, yy); ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillText((l.t ? l.t + " " : "") + price(l.p), plotW + 6, yy - 3);
  }
}

// ---------- стакан и тикер ----------
function buildBook() {
  for (const id of ["#asks", "#bids"]) {
    const ol = $(id);
    ol.replaceChildren(...Array.from({ length: 14 }, () => {
      const li = document.createElement("li");
      li.append(document.createElement("span"), document.createElement("span"));
      return li;
    }));
  }
}

function renderBook(s) {
  const fill = (id, rows) => {
    const max = Math.max(...rows.map(([, q]) => Number(q)), 1e-12);
    [...$(id).children].forEach((li, i) => {
      const row = rows[i];
      li.hidden = !row;
      if (!row) return;
      li.firstChild.textContent = price(row[0]);
      li.lastChild.textContent = fmt(row[1], Math.min(4, decimals(rules()?.step ?? "0.001")));
      li.style.setProperty("--w", (Number(row[1]) / max) * 100 + "%");
    });
  };
  fill("#asks", s.asks.slice(0, 14).reverse());
  fill("#bids", s.bids.slice(0, 14));
  $("#mid").textContent = price(s.last);
}

function renderSnap(s) {
  S.snap = s;
  setText($("#last"), price(s.last));
  const ch = Number(s.change24h);
  setText($("#change"), signed(ch, 2) + "% · 24ч", pnlClass(ch));
  setText($("#funding"), "Фандинг " + fmt(Number(s.funding) * 100, 4) + "%");
  setText($("#source"), s.source + " · " + s.ping + " мс");
  renderBook(s);
  updateTicket();
  drawChart();
}

async function loadSnap() {
  const sym = S.symbol;
  const s = await api("/market/snapshot?symbol=" + sym);
  if (sym === S.symbol) renderSnap(s);
}

async function loadCandles() {
  const sym = S.symbol, tf = S.interval;
  const rows = await api("/market/candles?symbol=" + sym + "&interval=" + tf);
  if (sym === S.symbol && tf === S.interval) { S.candles = parseCandles(rows); drawChart(); }
}

// ---------- счёт, позиции, история ----------
function upsert(root, items, key, create, update) {
  const seen = new Set();
  for (const item of items) {
    const k = String(key(item));
    seen.add(k);
    let el = [...root.children].find((c) => c.dataset.key === k);
    if (!el) { el = create(item); el.dataset.key = k; root.append(el); }
    update(el, item);
  }
  for (const el of [...root.children]) if (!seen.has(el.dataset.key)) el.remove();
}

const field = (el, name) => $(`[data-f=${name}]`, el);

function createPosition(p) {
  const el = $("#poscard").content.firstElementChild.cloneNode(true);
  field(el, "sym").onclick = () => selectSymbol(el.dataset.symbol);
  for (const name of ["qtyin", "slin", "tpin"]) field(el, name).addEventListener("input", (e) => (e.target.dataset.dirty = "1"));
  const id = p.id;
  const run = (btn, text, fn) => (btn.onclick = () => act(btn, text, fn));
  run($("[data-a=close]", el), "Позиция закрыта.", async () => {
    if (await ask("Закрыть позицию по рынку?")) await api(`/trade/positions/${id}/close`, "POST");
    else throw new Error("");
  });
  run($("[data-a=partial]", el), "Часть позиции закрыта.", () =>
    api(`/trade/positions/${id}/partial`, "POST", { qty: need(field(el, "qtyin").value, "объём") }));
  run($("[data-a=add]", el), "Позиция увеличена.", () =>
    api(`/trade/positions/${id}/add`, "POST", { qty: need(field(el, "qtyin").value, "объём") }));
  run($("[data-a=protect]", el), "Стоп и тейк обновлены.", () => {
    const tp = cleanNumber(field(el, "tpin").value);
    return api(`/trade/positions/${id}/protection`, "PUT",
      { stop_loss: need(field(el, "slin").value, "стоп"), ...(tp ? { take_profit: tp } : {}) });
  });
  return el;
}

function updatePosition(el, p) {
  const d = decimals(S.catalog.get(p.symbol)?.tick ?? "0.01");
  el.dataset.symbol = p.symbol;
  field(el, "sym").textContent = p.symbol;
  setText(field(el, "side"), p.side === "Buy" ? "Long" : "Short", "tag " + p.side);
  field(el, "lev").textContent = Number(p.leverage) + "×";
  setText(field(el, "pnl"), signed(p.upnl) + " USDT (" + signed(p.roe, 1) + "%)", pnlClass(p.upnl));
  field(el, "qty").textContent = fmt(p.qty, decimals(S.catalog.get(p.symbol)?.step ?? "0.001"));
  field(el, "entry").textContent = fmt(p.avg_entry, d);
  field(el, "last").textContent = fmt(p.last, d);
  field(el, "sl").textContent = Number(p.stop_loss) ? fmt(p.stop_loss, d) : "—";
  field(el, "tp").textContent = Number(p.take_profit) ? fmt(p.take_profit, d) : "—";
  field(el, "liq").textContent = p.liq_price ? fmt(p.liq_price, d) : "—";
  const sl = field(el, "slin");
  if (!sl.dataset.dirty && document.activeElement !== sl) sl.value = Number(p.stop_loss) ? p.stop_loss : "";
}

function renderState(st) {
  S.state = st;
  const a = st.account;
  setText($("#equity"), fmt(a.equity) + " USDT");
  setText($("#available"), fmt(a.available) + " USDT");
  setText($("#upnl"), signed(a.upnl) + " USDT", pnlClass(a.upnl));
  setText($("#openrisk"), fmt(a.open_risk) + " USDT" + (Number(a.equity) ? " · " + fmt((a.open_risk / a.equity) * 100, 1) + "%" : ""));
  upsert($("#positions"), st.positions, (p) => p.id, createPosition, updatePosition);
  $("#nopos").hidden = st.positions.length > 0;

  const lim = $("#limits");
  lim.replaceChildren(...st.limits.map((o) => {
    const li = document.createElement("li");
    const text = document.createElement("span");
    text.textContent = `${o.symbol} · ${o.side === "Buy" ? "Long" : "Short"} ${o.qty} @ ${o.price} · SL ${o.stop_loss}`;
    const btn = document.createElement("button");
    btn.textContent = "Отменить";
    btn.onclick = () => act(btn, "Заявка отменена.", () => api("/trade/limit-orders/" + o.id, "DELETE"));
    li.append(text, btn);
    return li;
  }));
  $("#nolim").hidden = st.limits.length > 0;

  const s = st.stats;
  const cells = [["Сделок", s.count], ["Winrate", fmt(s.winrate, 1) + "%"],
    ["Profit factor", s.profit_factor == null ? "∞" : fmt(s.profit_factor)], ["Средний R", fmt(s.avg_rr)],
    ["Макс. просадка", fmt(s.max_dd, 1) + "%"], ["Итог", signed(s.pnl) + " USDT"]];
  $("#stats").replaceChildren(...cells.flatMap(([k, v]) => {
    const dt = document.createElement("dt"), dd = document.createElement("dd");
    dt.textContent = k; dd.textContent = v;
    return [dt, dd];
  }));
  $("#history").replaceChildren(...st.history.slice(0, 20).map((t) => {
    const li = document.createElement("li");
    const left = document.createElement("span"), right = document.createElement("span");
    left.textContent = `${t.symbol} · ${t.side === "Buy" ? "Long" : "Short"} · ${REASONS[t.close_reason] || t.close_reason}`;
    right.textContent = signed(t.pnl_net) + " USDT";
    right.className = pnlClass(t.pnl_net);
    li.append(left, right);
    return li;
  }));
  $("#nohist").hidden = st.history.length > 0;
  updateTicket();
  drawChart();
}

async function loadState() { renderState(await api("/trade/state")); }

function need(text, what) {
  const v = cleanNumber(text);
  if (!v) throw new Error("Введите корректное значение: " + what + ".");
  return v;
}

async function act(button, okText, fn) {
  button.disabled = true;
  try {
    await fn();
    say(okText, "ok");
    await Promise.all([loadState(), loadSnap().catch(() => {})]);
  } catch (e) {
    if (e.message) say(e.message, "err");
  } finally {
    button.disabled = false;
  }
}

// ---------- радар ----------
function createSignal(sg) {
  const el = $("#sigcard").content.firstElementChild.cloneNode(true);
  field(el, "sym").onclick = () => selectSymbol(el.dataset.symbol);
  $("[data-a=use]", el).onclick = () => useSignal(el.signal);
  return el;
}

function updateSignal(el, sg) {
  el.signal = sg;
  el.dataset.symbol = sg.symbol;
  const d = decimals(S.catalog.get(sg.symbol)?.tick ?? "0.01");
  const long = sg.direction === "long";
  field(el, "sym").textContent = sg.symbol;
  setText(field(el, "dir"), long ? "Long" : "Short", "tag " + sg.direction);
  setText(field(el, "score"), "оценка " + sg.score, "score " + (sg.score >= 75 ? "hi" : sg.score >= 60 ? "mid" : ""));
  const left = Math.max(0, Math.round((Date.parse(sg.expires_at) - Date.now()) / 60000));
  field(el, "ttl").textContent = "ещё " + Math.floor(left / 60) + " ч " + (left % 60) + " мин";
  field(el, "entry").textContent = fmt(sg.entry, d) + " (" + fmt(sg.entry_low, d) + "–" + fmt(sg.entry_high, d) + ")";
  field(el, "sl").textContent = fmt(sg.stop_loss, d);
  field(el, "tp").textContent = fmt(sg.take_profit, d);
  field(el, "rr").textContent = fmt(sg.rr, 2);
  field(el, "why").replaceChildren(...sg.reasons.map((r) => { const li = document.createElement("li"); li.textContent = "• " + r; return li; }));
  field(el, "inv").textContent = sg.invalidation;
}

function useSignal(sg) {
  selectSymbol(sg.symbol);
  S.side = sg.direction === "long" ? "Buy" : "Sell";
  S.kind = "market";
  document.querySelectorAll("[data-side]").forEach((x) => x.classList.toggle("on", x.dataset.side === S.side));
  document.querySelectorAll("[data-kind]").forEach((x) => x.classList.toggle("on", x.dataset.kind === "market"));
  $("#pricebox").hidden = true;
  $("#sl").value = sg.stop_loss;
  $("#tp").value = sg.take_profit;
  S.qtyAuto = true;
  touchTicket();
  S.signalId = sg.id;
  say("Уровни сигнала подставлены в заявку. Проверьте объём и риск.", "ok");
  $("#ticket").scrollIntoView({ behavior: "smooth", block: "center" });
}

async function loadSignals() {
  const data = await api("/signals");
  upsert($("#signals"), data.signals, (x) => x.id, createSignal, updateSignal);
  $("#nosig").hidden = data.signals.length > 0;
  const st = data.stats;
  $("#radar-stats").textContent = st.resolved
    ? `Исходы прошлых сигналов: закрыто ${st.resolved} · тейк ${st.tp} · стоп ${st.sl} · по сроку ${st.expired}` +
      (st.hit_rate == null ? "" : ` · тейк достигался в ${fmt(st.hit_rate, 0)}% решённых. Это теоретический исход от цены сигнала, не прогноз.`)
    : "Статистика исходов появится, когда первые сигналы дойдут до тейка, стопа или истечения срока.";
}

// ---------- заявка ----------
function updateTicket() {
  const r = rules();
  if (!r || !S.snap) return;
  const ref = entryRef();
  if (S.qtyAuto) {
    $("#qty").value = qtyFromRisk({ equity: equity(), riskPct: Number($("#risk").value.replace(",", ".")),
      entry: ref, stop: Number(cleanNumber($("#sl").value)), step: r.step });
  }
  const p = preview({ side: S.side, entry: ref, qty: Number(cleanNumber($("#qty").value)),
    stop: Number(cleanNumber($("#sl").value)), target: Number(cleanNumber($("#tp").value)),
    leverage: Number($("#lev").value), equity: equity(), minQty: r.min_qty, minNotional: r.min_notional });
  const f = (v, d = 2, suffix = "") => (v == null ? "—" : fmt(v, d) + suffix);
  setText($("#p-risk"), p.risk == null ? "—" : fmt(p.risk) + " USDT (" + fmt(p.riskPct, 2) + "%)");
  setText($("#p-rr"), f(p.rr));
  setText($("#p-margin"), f(p.margin, 2, " USDT"));
  setText($("#p-fee"), f(p.fee, 3, " USDT"));
  setText($("#p-liq"), p.liq == null ? "—" : price(p.liq));
  $("#notes").replaceChildren(...p.notes.map((n) => { const li = document.createElement("li"); li.textContent = "⚠ " + n; return li; }));
  const b = $("#submit");
  b.className = "submit" + (S.side === "Sell" ? " sell" : "");
  b.textContent = (S.kind === "limit" ? "Поставить лимитную заявку · " : "Открыть · ") + (S.side === "Buy" ? "Long" : "Short");
}

function touchTicket() { S.clientId = newClientId(); updateTicket(); }

$("#ticket").addEventListener("submit", (e) => {
  e.preventDefault();
  act($("#submit"), S.kind === "limit" ? "Лимитная заявка поставлена." : "Позиция открыта.", async () => {
    const sl = cleanNumber($("#sl").value);
    if (!sl) throw new Error("Укажите стоп-лосс — без него заявка не принимается.");
    const body = { client_order_id: S.clientId, symbol: S.symbol, side: S.side, qty: need($("#qty").value, "объём"),
      leverage: Number($("#lev").value), stop_loss: sl };
    const tp = cleanNumber($("#tp").value);
    if (tp) body.take_profit = tp;
    if (S.signalId && S.kind === "market") body.signal_id = S.signalId;
    if (S.kind === "limit") body.price = need($("#price").value, "цена заявки");
    await api(S.kind === "limit" ? "/trade/limit-orders" : "/trade/orders", "POST", body);
    S.clientId = newClientId();
    S.signalId = null;
    for (const id of ["#sl", "#tp", "#price"]) $(id).value = "";
    S.qtyAuto = true;
  });
});

for (const id of ["#sl", "#risk", "#price"]) $(id).addEventListener("input", () => { S.qtyAuto = true; touchTicket(); });
for (const id of ["#sl", "#tp"]) $(id).addEventListener("input", () => { S.signalId = null; });
$("#tp").addEventListener("input", touchTicket);
$("#lev").addEventListener("change", touchTicket);
$("#qty").addEventListener("input", () => { S.qtyAuto = false; touchTicket(); });

for (const b of document.querySelectorAll("[data-side]")) b.onclick = () => {
  S.side = b.dataset.side;
  S.signalId = null;
  document.querySelectorAll("[data-side]").forEach((x) => x.classList.toggle("on", x === b));
  touchTicket();
};
for (const b of document.querySelectorAll("[data-kind]")) b.onclick = () => {
  S.kind = b.dataset.kind;
  document.querySelectorAll("[data-kind]").forEach((x) => x.classList.toggle("on", x === b));
  $("#pricebox").hidden = S.kind !== "limit";
  S.qtyAuto = true;
  touchTicket();
};
for (const b of document.querySelectorAll("[data-tf]")) b.onclick = () => {
  S.interval = b.dataset.tf; S.candles = [];
  document.querySelectorAll("[data-tf]").forEach((x) => x.classList.toggle("on", x === b));
  drawChart();
  loadCandles().catch(() => {});
};

$("#lev").replaceChildren(...Array.from({ length: 10 }, (_, i) => {
  const o = document.createElement("option");
  o.value = o.textContent = String(i + 1);
  if (i + 1 === 3) o.selected = true;
  return o;
}));
$("#lev").querySelectorAll("option").forEach((o) => (o.textContent += "×"));

$("#reset").onclick = () => act($("#reset"), "Учебный счёт сброшен на 10 000 USDT.", async () => {
  if (!(await ask("Сбросить счёт на 10 000 USDT? История текущего цикла скроется из статистики."))) throw new Error("");
  await api("/trade/reset", "POST");
});

// ---------- символ ----------
function selectSymbol(value) {
  const sym = String(value || "").trim().toUpperCase();
  if (!S.catalog.has(sym)) { $("#symbol").value = S.symbol; return; }
  if (sym !== S.symbol) {
    S.symbol = sym; S.snap = null; S.candles = []; S.qtyAuto = true; S.signalId = null;
    for (const id of ["#sl", "#tp", "#price", "#qty"]) $(id).value = "";
    try { localStorage.setItem("tm.symbol", sym); } catch { /* хранилище может быть недоступно */ }
    buildBook();
    drawChart();
    Promise.all([loadSnap(), loadCandles()]).catch(() => {});
    touchTicket();
  }
  $("#symbol").value = sym;
}
$("#symbol").addEventListener("change", (e) => selectSymbol(e.target.value));
$("#symbol").addEventListener("focus", (e) => e.target.select());

// ---------- запуск ----------
async function start() {
  const cat = await api("/market/symbols");
  for (const r of cat.list) S.catalog.set(r.symbol, r);
  $("#symbols").replaceChildren(...cat.list.map((r) => { const o = document.createElement("option"); o.value = r.symbol; return o; }));
  let saved = "BTCUSDT";
  try { saved = localStorage.getItem("tm.symbol") || saved; } catch { /* ignore */ }
  S.symbol = S.catalog.has(saved) ? saved : cat.list[0]?.symbol || "BTCUSDT";
  $("#symbol").value = S.symbol;
  buildBook();
  $("#app").hidden = false;
  say("");
  loop(loadSnap, 2000);
  loop(loadCandles, 8000);
  const refresh = loop(loadState, 5000);
  loop(loadSignals, 30000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) { refresh(); loadSnap().catch(() => {}); } });
  new ResizeObserver(drawChart).observe($("#chart"));
}

start().catch((e) => say(e.message, "err"));
