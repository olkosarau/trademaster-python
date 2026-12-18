"use strict";
const tabs = ["overview", "users", "deposits", "lessons", "broadcasts", "export", "audit"];
const MODE = { paper: "Paper", bybit_demo: "Demo", live: "Live" };
let lessonId = null;

function show(name) {
  for (const t of tabs) $("#tab-" + t).hidden = t !== name;
  for (const b of document.querySelectorAll(".tabs button")) b.classList.toggle("on", b.dataset.tab === name);
  say("");
}

function table(headers, rows) {
  return el("table", { class: "data" }, el("thead", {}, el("tr", {}, headers.map(h => el("th", { text: h })))),
    el("tbody", {}, rows.map(r => el("tr", {}, r.map(c => el("td", {}, c instanceof Node ? c : String(c ?? "—")))))));
}

async function overview() {
  const o = await api("/admin/overview");
  $("#tab-overview").replaceChildren(table(["Показатель", "Значение"], [
    ["Пользователей", o.users], ["Активных за 7 дней", o.active_7d], ["Заблокировано", o.blocked],
    ["Начали обучение", o.learners], ["Пройдено уроков (всего)", o.lessons_done], ["Подключили ментора", o.mentor_users],
    ["Работающих роботов", o.running_bots], ["Депозиты нетто (учёт)", o.net_deposits]]));
}

async function users(q = "") {
  const rows = await api("/admin/users?limit=100&q=" + encodeURIComponent(q));
  $("#users").replaceChildren(table(["ID", "Telegram", "Имя", "Последняя активность", "XP / ур.", "Депозиты", ""],
    rows.map(u => [u.id, u.telegram_id, u.username ? "@" + u.username : u.first_name, (u.last_active_at || "—").slice(0, 16),
      `${u.xp} / ${u.level}`, u.deposits,
      el("span", { class: "row" },
        el("button", { text: "Метрики", onclick: e => run(e.target, () => metrics(u.id)) }),
        el("button", { text: u.blocked ? "Разблокировать" : "Заблокировать", onclick: e => run(e.target, async () => {
          if (!confirm((u.blocked ? "Разблокировать" : "Заблокировать") + " пользователя " + u.id + "?")) return;
          await api(`/admin/users/${u.id}/block`, "POST", { blocked: !u.blocked }); await users(q);
        }) }))])));
}

async function metrics(id) {
  const d = await api(`/admin/users/${id}/metrics`);
  const fmt = (v, s = "") => v == null ? "—" : v + s;
  const rows = Object.entries(d.modes).map(([mode, m]) => [MODE[mode], m.trades, fmt(m.winrate, "%"),
    m.profit_factor_infinite ? "∞" : fmt(m.profit_factor), fmt(m.rr), fmt(m.avg_r), fmt(m.max_drawdown),
    fmt(m.max_drawdown_pct, "%"), m.net_pnl, m.max_losing_streak]);
  $("#user-metrics").replaceChildren(el("h3", { text: `Метрики пользователя ${id} · депозиты нетто ${d.deposits_net}` }),
    el("div", { class: "scroll" }, table(["Среда", "Сделок", "Winrate", "Profit Factor", "R/R", "Средний R", "Max DD", "Max DD %", "PnL нетто", "Серия убытков"], rows)),
    el("p", { class: "note", text: "Просадка Paper считается от 10000 USDT, Live — от суммы внесённых депозитов, Demo — от пика накопленного результата. Малое число сделок не даёт надёжных выводов." }));
}

async function deposits() {
  const rows = await api("/admin/deposits?limit=100");
  $("#deposits").replaceChildren(table(["ID", "Пользователь", "Тип", "Сумма", "Валюта", "Комментарий", "Дата"],
    rows.map(r => [r.id, r.user_id, r.kind === "deposit" ? "Пополнение" : "Вывод", r.amount, r.currency, r.note, r.created_at.slice(0, 16)])));
}

async function lessons(select = null) {
  const rows = await api("/admin/lessons");
  const pick = $("#lesson-pick");
  pick.replaceChildren(el("option", { value: "", text: "Выберите урок…" }),
    ...rows.map(l => el("option", { value: l.id, text: `${l.module_order}.${l.order_index} ${l.title} (${l.published ? "опубл." : "черновик"}, вопросов: ${l.questions})` })));
  if (select) pick.value = select;
}

async function openLesson(id) {
  lessonId = id;
  const l = await api("/admin/lessons/" + id);
  const f = $("#lessonform");
  for (const k of ["module_code", "module_title", "module_order", "order_index", "title", "xp_reward", "content_md"]) f.elements[k].value = l[k] ?? "";
  f.elements.is_published.checked = l.is_published;
  f.hidden = false;
  $("#qeditor").hidden = false;
  $("#qjson").value = JSON.stringify(l.questions, null, 2);
}

function newLesson() {
  lessonId = null;
  const f = $("#lessonform");
  f.reset(); f.hidden = false; $("#qeditor").hidden = true;
}

async function saveLesson(e) {
  e.preventDefault();
  const f = e.target;
  const body = { module_code: f.module_code.value, module_title: f.module_title.value, module_order: Number(f.module_order.value),
    order_index: Number(f.order_index.value), title: f.elements.title.value, content_md: f.content_md.value,
    xp_reward: Number(f.xp_reward.value), is_published: f.elements.is_published.checked };
  if (lessonId) await api("/admin/lessons/" + lessonId, "PUT", body);
  else lessonId = (await api("/admin/lessons", "POST", body)).id;
  await lessons(lessonId); await openLesson(lessonId);
  say("Урок сохранён.");
}

async function saveQuestions() {
  let questions;
  try { questions = JSON.parse($("#qjson").value); } catch { throw new Error("Это не корректный JSON."); }
  await api(`/admin/lessons/${lessonId}/questions`, "PUT", { questions });
  await lessons(lessonId); say("Вопросы сохранены.");
}

async function broadcasts() {
  const rows = await api("/admin/broadcasts");
  const status = { draft: "Черновик", sending: "Отправляется", done: "Завершена", cancelled: "Отменена", confirmed: "Подтверждена" };
  $("#broadcasts").replaceChildren(table(["ID", "Текст", "Кому", "Статус", "Всего", "Отправлено", "Ошибок", ""],
    rows.map(b => [b.id, b.text.slice(0, 80), b.segment, status[b.status] || b.status, b.total, b.sent, b.failed,
      el("span", { class: "row" },
        b.status === "draft" ? el("button", { text: "Отправить", onclick: e => run(e.target, async () => {
          if (!confirm(`Отправить рассылку ${b.total} получателям? Это действие нельзя отозвать.`)) return;
          await api(`/admin/broadcasts/${b.id}/confirm`, "POST"); await broadcasts(); }) }) : null,
        ["draft", "sending"].includes(b.status) ? el("button", { text: "Отменить", onclick: e => run(e.target, async () => {
          await api(`/admin/broadcasts/${b.id}/cancel`, "POST"); await broadcasts(); }) }) : null)])));
}

async function download(kind, fmt) {
  const r = await request(`/admin/export/${kind}.${fmt}`);
  if (!r.ok) throw new Error("Не удалось выгрузить файл.");
  const url = URL.createObjectURL(await r.blob());
  const a = el("a", { href: url, download: `trademaster-${kind}.${fmt}` });
  document.body.append(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}

async function audit() {
  const rows = await api("/admin/audit?limit=100");
  $("#audit").replaceChildren(table(["Время", "Админ", "Действие", "Объект", "Детали"],
    rows.map(r => [r.at.slice(0, 16), r.admin, r.action, [r.entity, r.entity_id].filter(Boolean).join(" "), JSON.stringify(r.details)])));
}

const loaders = { overview, users: () => users(), deposits, lessons: () => lessons(), broadcasts, audit };
for (const b of document.querySelectorAll(".tabs button")) {
  b.onclick = () => { show(b.dataset.tab); const fn = loaders[b.dataset.tab]; if (fn) run(b, fn); };
}
$("#usearch").onsubmit = e => { e.preventDefault(); run(e.submitter, () => users(new FormData(e.target).get("q"))); };
$("#depform").onsubmit = e => { e.preventDefault(); const d = Object.fromEntries(new FormData(e.target));
  const body = { user_id: Number(d.user_id), kind: d.kind, amount: d.amount.replace(",", "."), currency: d.currency, note: d.note || null };
  run(e.submitter, async () => { await api("/admin/deposits", "POST", body); e.target.reset(); await deposits(); say("Запись добавлена."); }); };
$("#lesson-pick").onchange = e => { if (e.target.value) run(null, () => openLesson(Number(e.target.value))); };
$("#lesson-new").onclick = newLesson;
$("#lessonform").onsubmit = e => run(e.submitter, () => saveLesson(e));
$("#qsave").onclick = e => run(e.target, saveQuestions);
$("#bform").onsubmit = e => { e.preventDefault(); const d = Object.fromEntries(new FormData(e.target));
  run(e.submitter, async () => { const r = await api("/admin/broadcasts", "POST", d); e.target.reset();
    await broadcasts(); say(`Черновик создан. Получателей: ${r.audience}. Нажмите «Отправить» в списке.`); }); };
for (const kind of ["users", "deposits", "trades", "metrics"]) {
  const names = { users: "Пользователи", deposits: "Депозиты", trades: "Сделки", metrics: "Метрики" };
  $("#exports").append(el("button", { text: names[kind] + " · Excel", onclick: e => run(e.target, () => download(kind, "xlsx")) }),
    el("button", { text: names[kind] + " · CSV", onclick: e => run(e.target, () => download(kind, "csv")) }));
}

(async () => {
  try {
    await ensureSession();
    await api("/admin/me");
    $("#content").hidden = false;
    show("overview"); await overview();
  } catch (e) { say(e.message === "Нет доступа." ? "У вас нет доступа к админке." : e.message, true); }
})();
