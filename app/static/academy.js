"use strict";
const views = ["map", "lesson", "sim", "mentor"];
let lesson = null, quizQuestions = [], mentorLesson = null, scenario = null;

function show(name) {
  for (const v of views) $("#view-" + v).hidden = v !== name;
  for (const b of document.querySelectorAll(".tabs button")) b.classList.toggle("on", b.dataset.tab === (name === "lesson" ? "map" : name));
  say("");
}

// ---------- карта обучения ----------
async function loadMap() {
  const data = await api("/academy/map");
  $("#summary").textContent = `Пройдено уроков: ${data.done} из ${data.total} · Уровень ${data.level} · ${data.xp} XP`;
  $("#progress").style.width = (data.total ? data.done / data.total * 100 : 0) + "%";
  const root = $("#modules");
  root.replaceChildren();
  for (const m of data.modules) {
    const list = el("ul", { class: "lessons" });
    for (const l of m.lessons) {
      list.append(el("li", {}, el("button", { class: l.done ? "done" : "", onclick: () => openLesson(l.id) },
        el("span", { text: l.title }), el("small", { text: l.done ? "пройден" : "+" + l.xp + " XP" }))));
    }
    root.append(el("div", { class: "module" }, el("h3", { text: m.title }), list));
  }
}

async function openLesson(id) {
  lesson = await api("/academy/lessons/" + id);
  $("#lesson-title").textContent = lesson.title;
  $("#lesson-module").textContent = lesson.module + " · +" + lesson.xp + " XP за прохождение";
  $("#lesson-body").replaceChildren(renderMarkdown(lesson.content));
  $("#quiz").hidden = true; $("#quiz-result").replaceChildren();
  $("#start-quiz").hidden = !lesson.questions; $("#mark-read").hidden = !!lesson.questions || lesson.done;
  $("#prev").hidden = !lesson.prev; $("#next").hidden = !lesson.next;
  show("lesson");
  window.scrollTo(0, 0);
}

async function startQuiz() {
  const data = await api("/academy/lessons/" + lesson.id + "/quiz");
  quizQuestions = data.questions;
  const form = $("#quiz");
  form.replaceChildren();
  quizQuestions.forEach((q, i) => {
    const set = el("fieldset", { "data-id": q.id }, el("legend", { text: `${i + 1}. ${q.question}` }));
    q.options.forEach((o, j) => set.append(el("label", {}, el("input", { type: "radio", name: "q" + q.id, value: j, required: true }), " " + o)));
    set.append(el("p", { class: "why" }));
    form.append(set);
  });
  form.append(el("button", { type: "submit", text: `Проверить (нужно ${data.pass_percent}% верных)` }));
  form.hidden = false;
  form.scrollIntoView({ behavior: "smooth" });
}

async function submitQuiz(e) {
  e.preventDefault();
  const answers = {};
  for (const q of quizQuestions) answers[q.id] = Number(new FormData(e.target).get("q" + q.id));
  const r = await api("/academy/lessons/" + lesson.id + "/quiz", "POST", { answers });
  for (const item of r.results) {
    const set = $(`fieldset[data-id="${item.id}"]`);
    const why = $(".why", set);
    why.className = "why " + (item.correct ? "ok" : "no");
    why.textContent = (item.correct ? "Верно. " : "Неверно. ") + (item.why || "");
  }
  const text = r.passed ? `Урок пройден! Результат ${Math.round(r.score * 100)}%` + (r.xp ? `, +${r.xp} XP.` : ".")
                        : `Результат ${Math.round(r.score * 100)}%. Перечитайте урок и попробуйте ещё раз.`;
  $("#quiz-result").replaceChildren(el("p", { class: r.passed ? "ok" : "no", text }));
  if (r.passed) { await loadMap(); lesson.done = true; }
}

// ---------- симулятор ----------
function draw(canvas, candles, lines = [], split = null) {
  const ctx = canvas.getContext("2d"), W = canvas.width, H = canvas.height, pad = 28;
  ctx.clearRect(0, 0, W, H);
  const prices = candles.flatMap(c => [c.h, c.l]).concat(lines.map(l => l.price));
  const lo = Math.min(...prices), hi = Math.max(...prices), span = hi - lo || 1;
  const y = p => pad + (hi - p) / span * (H - 2 * pad);
  const step = (W - 2 * pad) / Math.max(candles.length, 100);
  const body = Math.max(2, step * 0.6);
  ctx.font = "12px system-ui";
  candles.forEach((c, i) => {
    const x = pad + i * step + step / 2, up = c.c >= c.o;
    ctx.strokeStyle = ctx.fillStyle = up ? "#2e8b57" : "#c0392b";
    ctx.beginPath(); ctx.moveTo(x, y(c.h)); ctx.lineTo(x, y(c.l)); ctx.stroke();
    ctx.fillRect(x - body / 2, Math.min(y(c.o), y(c.c)), body, Math.max(1, Math.abs(y(c.o) - y(c.c))));
  });
  if (split != null) {
    const x = pad + split * step;
    ctx.strokeStyle = "rgba(127,127,127,.6)"; ctx.setLineDash([2, 4]);
    ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, H); ctx.stroke();
  }
  for (const l of lines) {
    ctx.strokeStyle = ctx.fillStyle = l.color; ctx.setLineDash([6, 4]);
    ctx.beginPath(); ctx.moveTo(0, y(l.price)); ctx.lineTo(W, y(l.price)); ctx.stroke();
    ctx.setLineDash([]); ctx.fillText(l.label + " " + l.price.toFixed(2), 4, y(l.price) - 3);
  }
  ctx.setLineDash([]);
}

function simLines() {
  const f = $("#simform"), entry = scenario.candles.at(-1).c;
  const sl = parseFloat(f.sl.value), tp = parseFloat(f.tp.value);
  const lines = [{ price: entry, color: "#7f8c8d", label: "Вход" }];
  if (sl) lines.push({ price: sl, color: "#c0392b", label: "Стоп" });
  if (tp) lines.push({ price: tp, color: "#2e8b57", label: "Тейк" });
  const risk = Math.abs(entry - sl), reward = Math.abs(tp - entry);
  $("#plan").textContent = risk > 0 && reward > 0
    ? `Риск ${risk.toFixed(2)} · потенциал ${reward.toFixed(2)} · R/R ${(reward / risk).toFixed(2)} · стоп ${(risk / entry * 100).toFixed(2)}% от цены`
    : "";
  return lines;
}

function presetSim() {
  const f = $("#simform"), entry = scenario.candles.at(-1).c, long = f.side.value === "Buy";
  f.sl.value = (entry * (long ? 0.985 : 1.015)).toFixed(2);
  f.tp.value = (entry * (long ? 1.03 : 0.97)).toFixed(2);
  draw($("#chart"), scenario.candles, simLines());
}

async function loadScenarios() {
  const rows = await api("/academy/sim");
  $("#scenarios").replaceChildren(...rows.map((s, i) => el("button", { onclick: () => openScenario(s.id) },
    `Сценарий ${i + 1} · сложность ${s.difficulty}` + (s.best != null ? ` · лучший ${s.best}` : ""))));
}

async function openScenario(id) {
  scenario = await api("/academy/sim/" + id);
  $("#sim-play").hidden = false; $("#sim-result").replaceChildren();
  presetSim();
}

async function trade(e) {
  e.preventDefault();
  const f = e.target;
  const r = await api(`/academy/sim/${scenario.id}/attempt`, "POST",
    { side: f.side.value, stop_loss: Number(f.sl.value).toFixed(2), take_profit: Number(f.tp.value).toFixed(2) });
  const lines = simLines(), end = r.index + 1, before = scenario.candles;
  let shown = 0;
  const timer = setInterval(() => {
    shown++;
    draw($("#chart"), before.concat(r.candles.slice(0, shown)), lines, before.length);
    if (shown >= end) {
      clearInterval(timer);
      const names = { tp: "Сработал тейк-профит", sl: "Сработал стоп-лосс", open: "Время вышло, позиция закрыта по рынку" };
      $("#sim-result").replaceChildren(
        el("p", { class: Number(r.rr) > 0 ? "ok" : "no", text: `${names[r.result]} · результат ${r.rr} R · плановый R/R ${r.planned_rr} · оценка ${r.score}/100` + (r.xp ? ` · +${r.xp} XP` : "") }),
        el("p", { text: r.hint || "" }),
        el("p", { class: "note", text: "Оценка учитывает стоп-лосс, плановый R/R, разумное расстояние до стопа и итог." }));
      loadScenarios(); loadMap();
    }
  }, 90);
}

// ---------- ментор ----------
function bubble(role, text) {
  const chat = $("#chat");
  chat.append(el("div", { class: "msg " + role, text }));
  chat.scrollTop = chat.scrollHeight;
}

async function loadMentor() {
  const s = await api("/mentor");
  $("#mentor-setup").hidden = s.connected;
  $("#mentor-chat").hidden = !s.connected;
  if (!s.connected) return;
  $("#mentor-state").textContent = `Подключено: ${s.provider === "anthropic" ? "Anthropic" : "OpenAI"} ····${s.hint} · осталось вопросов сегодня: ${s.left} из ${s.limit}` +
    (mentorLesson ? " · контекст: урок «" + mentorLesson.title + "»" : "");
  $("#chat").replaceChildren();
  for (const m of await api("/mentor/history")) bubble(m.role, m.content);
}

async function ask(e) {
  e.preventDefault();
  const f = e.target, text = f.message.value.trim();
  if (!text) return;
  f.message.value = "";
  bubble("user", text);
  const wait = el("div", { class: "msg assistant", text: "Думаю…" });
  $("#chat").append(wait);
  try {
    const r = await api("/mentor/chat", "POST", { message: text, lesson_id: mentorLesson?.id ?? null });
    wait.textContent = r.answer;
  } catch (err) { wait.remove(); throw err; }
  await loadMentor().catch(() => {});
}

// ---------- запуск ----------
for (const b of document.querySelectorAll(".tabs button")) {
  b.onclick = async () => {
    show(b.dataset.tab);
    if (b.dataset.tab === "map") await run(b, loadMap);
    if (b.dataset.tab === "sim") await run(b, loadScenarios);
    if (b.dataset.tab === "mentor") await run(b, loadMentor);
  };
}
$("#back").onclick = () => { show("map"); loadMap().catch(e => say(e.message, true)); };
$("#start-quiz").onclick = e => run(e.target, startQuiz);
$("#mark-read").onclick = e => run(e.target, async () => { const r = await api(`/academy/lessons/${lesson.id}/complete`, "POST"); say(r.xp ? `Урок отмечен, +${r.xp} XP.` : "Урок отмечен."); await loadMap(); });
$("#quiz").onsubmit = e => run(e.submitter, () => submitQuiz(e));
$("#prev").onclick = e => run(e.target, () => openLesson(lesson.prev));
$("#next").onclick = e => run(e.target, () => openLesson(lesson.next));
$("#ask-mentor").onclick = async e => { mentorLesson = lesson; show("mentor"); await run(e.target, loadMentor); };
$("#simform").onsubmit = e => run(e.submitter, () => trade(e));
$("#simform").oninput = e => { if (e.target.name === "side") presetSim(); else draw($("#chart"), scenario.candles, simLines()); };
$("#keyform").onsubmit = e => { e.preventDefault(); const d = Object.fromEntries(new FormData(e.target)); e.target.reset();
  run(e.submitter, async () => { await api("/mentor/key", "PUT", d); say("Токен сохранён."); await loadMentor(); }); };
$("#askform").onsubmit = e => { e.preventDefault(); run(e.submitter, () => ask(e)); };
$("#clear-chat").onclick = e => run(e.target, async () => { await api("/mentor/history", "DELETE"); await loadMentor(); });
$("#remove-token").onclick = e => run(e.target, async () => { if (!confirm("Удалить токен ИИ-провайдера из TradeMaster?")) return; await api("/mentor/key", "DELETE"); mentorLesson = null; await loadMentor(); });

(async () => {
  try {
    await ensureSession();
    $("#content").hidden = false;
    say("");
    const tab = location.hash.slice(1);
    if (tab === "sim") { show("sim"); await loadScenarios(); }
    else if (tab === "mentor") { show("mentor"); await loadMentor(); }
    else { show("map"); await loadMap(); }
  } catch (e) { say(e.message, true); }
})();
