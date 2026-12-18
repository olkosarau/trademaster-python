"use strict";
const $ = (s, r = document) => r.querySelector(s);
const tg = window.Telegram?.WebApp;
const slot = "tm.session.main." + (tg?.initDataUnsafe?.hash || "outside");
let token = sessionStorage.getItem(slot) || "";

function say(text, bad = false) {
  const box = $("#message");
  box.textContent = text;
  box.className = bad ? "bad" : "";
}

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (v !== false && v != null) node.setAttribute(k, v === true ? "" : v);
  }
  node.append(...children.flat().filter(c => c != null));
  return node;
}

async function request(path, method = "GET", body) {
  const headers = {};
  if (token) headers.Authorization = "Bearer " + token;
  if (body) headers["Content-Type"] = "application/json";
  let r;
  try {
    r = await fetch("/api/v1" + path, { method, headers, body: body ? JSON.stringify(body) : undefined });
  } catch {
    throw new Error("Нет связи с сервером. Повторите попытку.");
  }
  return r;
}

async function api(path, method = "GET", body) {
  const r = await request(path, method, body);
  if (r.status === 401) { token = ""; sessionStorage.removeItem(slot); }
  if (!r.ok) {
    const data = await r.json().catch(() => ({}));
    throw new Error(typeof data.detail === "string" ? data.detail : "Ошибка запроса. Попробуйте ещё раз.");
  }
  return r.json();
}

async function ensureSession() {
  if (token) {
    try { return await api("/me"); } catch (e) { if (token) throw e; }
  }
  if (!tg?.initData) throw new Error("Откройте приложение через кнопку «Кабинет» бота TradeMaster в Telegram.");
  const data = await api("/auth/telegram", "POST", { init_data: tg.initData, bot_id: null });
  token = data.access_token;
  sessionStorage.setItem(slot, token);
  return api("/me");
}

async function run(button, fn) {
  if (button) button.disabled = true;
  try { await fn(); } catch (e) { say(e.message, true); } finally { if (button) button.disabled = false; }
}

// Безопасный показ учебного текста: только DOM-узлы и textContent, без innerHTML.
function inline(text) {
  const frag = document.createDocumentFragment();
  for (const part of text.split(/(\*\*[^*]+\*\*)/)) {
    if (part.length > 4 && part.startsWith("**") && part.endsWith("**")) frag.append(el("strong", { text: part.slice(2, -2) }));
    else if (part) frag.append(part);
  }
  return frag;
}

function renderMarkdown(md) {
  const root = document.createDocumentFragment();
  let list = null, quote = null;
  for (const raw of md.split("\n")) {
    const line = raw.trimEnd();
    let m;
    if (!line.trim()) { list = null; quote = null; continue; }
    if ((m = line.match(/^##\s+(.*)/))) { list = quote = null; root.append(el("h3", { text: m[1] })); }
    else if ((m = line.match(/^>\s?(.*)/))) {
      if (!quote) { quote = el("blockquote"); root.append(quote); }
      quote.append(el("p", {}, inline(m[1])));
    } else if ((m = line.match(/^\d+\.\s+(.*)/))) {
      if (!list || list.tagName !== "OL") { list = el("ol"); root.append(list); }
      list.append(el("li", {}, inline(m[1])));
    } else if ((m = line.match(/^-\s+(.*)/))) {
      if (!list || list.tagName !== "UL") { list = el("ul"); root.append(list); }
      list.append(el("li", {}, inline(m[1])));
    } else { list = quote = null; root.append(el("p", {}, inline(line))); }
  }
  return root;
}

tg?.ready();
tg?.expand?.();
