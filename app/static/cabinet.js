"use strict";
const $ = (s, root=document) => root.querySelector(s);
const tg = window.Telegram?.WebApp;
const botId = new URLSearchParams(location.search).get("bot");
const slot = "tm.session." + (botId || "main") + "." + (tg?.initDataUnsafe?.hash || "outside");
let token = sessionStorage.getItem(slot) || "";
function status(text) { $("#message").textContent = text; }
function clearSession() {
  token = ""; sessionStorage.removeItem(slot);
  $("#content").hidden = true; $("#logout").hidden = true;
}
async function api(path, method="GET", body) {
  const headers = {};
  if (token) headers.Authorization = "Bearer " + token;
  if (body) headers["Content-Type"] = "application/json";
  const r = await fetch("/api/v1" + path, {method,headers,body:body ? JSON.stringify(body) : undefined});
  if (!r.ok) {
    if (r.status === 401) clearSession();
    const data = await r.json().catch(() => ({}));
    throw new Error(typeof data.detail === "string" ? data.detail : "Ошибка запроса. Попробуйте ещё раз.");
  }
  return r.json();
}
async function action(button, fn) {
  button.disabled = true;
  try { await fn(); } catch (error) { status(error.message); } finally { button.disabled=false; }
}
function bind(button, fn) { button.onclick = () => action(button, fn); }
function formHandler(form, fn) {
  form.onsubmit = e => {e.preventDefault(); const data = Object.fromEntries(new FormData(form));
    form.reset(); action($("button",form), () => fn(data));};
}
function renderKeys(keys) {
  const root = $("#keys"); root.replaceChildren();
  for (const [env,label] of [["bybit_demo","Demo"],["live","Live"]]) {
    const row = keys.find(x => x.env === env);
    const el = $("#keycard").content.firstElementChild.cloneNode(true);
    $("h3",el).textContent = label;
    $(".state",el).textContent = row ? "•••• " + row.hint + " · " +
      (row.status === "active" ? "проверен" : "недействителен") + (row.ip_restricted ? " · IP ограничен" : " · без ограничения по IP") +
      (row.expires_at ? " · до " + new Date(row.expires_at).toLocaleDateString("ru") : "") : "Ключ не подключён";
    $(".actions",el).hidden = !row;
    const path = "/me/bybit/" + env;
    formHandler($("form",el), async data => {await api(path,"PUT",data); await refresh(); status("Ключ "+label+" сохранён.");});
    bind($("[data-action=verify]",el),async () => {
      try {await api(path+"/verify","POST"); status("Проверка пройдена.");}
      finally {await refresh();}
    });
    bind($("[data-action=remove]",el),async () => {
      if (!confirm("Удалить ключ "+label+" из кабинета?")) return;
      await api(path,"DELETE"); await refresh(); status("Ключ отвязан.");
    });
    root.append(el);
  }
}
let paperAccount;
async function refresh() {
  const [data,trades] = await Promise.all([api("/me"),api("/me/trades")]);
  paperAccount=data.account;
  if(!selectedMode || selectedMode==="paper") renderAccount("paper",null);
  renderKeys(data.keys);
  $("#botstate").textContent = data.bot ? "@"+data.bot.username : "Бот не подключён";
  $("#botactions").hidden=!data.bot;
  if(data.bot) $("#botlink").href="https://t.me/"+data.bot.username;
  $("#trades").replaceChildren();
  for (const s of trades.length ? trades.map(t => t.symbol+" · "+t.side+" · "+t.status) : ["Сделок пока нет"]) {
    const li=document.createElement("li"); li.textContent=s; $("#trades").append(li);
  }
  $("#terminal").href = "/terminal.html" + (botId ? "?bot=" + encodeURIComponent(botId) : "");
  $("#learn-links").hidden = !!botId;
  $("#admin-link").hidden = !data.is_admin;
  $("#content").hidden=false; $("#logout").hidden=false;
}
async function start() {
  tg?.ready();
  if (token) {
    try { await refresh(); status(""); return; } catch (e) { if (token) throw e; }
  }
  if (!tg?.initData) throw new Error("Откройте кабинет через кнопку меню бота TradeMaster в Telegram.");
  const data = await api("/auth/telegram","POST",{init_data:tg.initData,bot_id:botId ? Number(botId) : null});
  token=data.access_token; sessionStorage.setItem(slot,token);
  await refresh(); status("");
}
formHandler($("#botform"), async d => {
  await api("/me/bot","PUT",d);
  if (botId) { clearSession(); status("Откройте кабинет заново из основного бота."); return; }
  await refresh(); status("Личный бот подключён.");
});
bind($("#testbot"), async () => {await api("/me/bot/test","POST");status("Тестовое сообщение отправлено.");});
bind($("#botmenu"), async () => {await api("/me/bot/menu","POST");status("Кнопка кабинета установлена в вашем чате.");});
bind($("#delbot"), async () => {if(!confirm("Отключить личного бота?")) return;
  await api("/me/bot","DELETE"); if(botId) clearSession(); else await refresh(); status("Личный бот отключён.");});
bind($("#logout"), async () => {await api("/auth/logout","POST");clearSession();status("Вы вышли. Для входа переоткройте кабинет в Telegram.");});


const robotFields = [
  ["risk_pct","Риск на сделку, %",2], ["total_pct","Суммарный риск, %",6],
  ["positions","Открытые позиции",3], ["leverage","Плечо",10],
  ["daily_trades","Сделки за сутки UTC",20], ["daily_loss_pct","Дневной убыток, %",10],
  ["losses","Убытки подряд",10], ["drawdown_pct","Просадка от максимума, %",30]
];
for (const [name, title, max] of robotFields) {
  const label=document.createElement("label"), input=document.createElement("input");
  label.textContent=title; input.name=name; input.type="number"; input.required=true;
  input.step=name.endsWith("_pct")?"0.01":"1"; input.min=input.step; input.max=max;
  label.append(input); $("#robot-fields").append(label);
}
const robotStatuses={stopped:"Остановлен",running:"Работает",paused:"На паузе",halted:"Заблокирован"};
const decisionLabels={proposed:"На подтверждении",confirmed:"В очереди воркера",blocked:"Пропуск",
  expired:"Истекло",executed:"Исполнено",rejected:"Отклонено"};
const modeNames={paper:"Paper",bybit_demo:"Demo",live:"Live"};
const modeNotices={
  bybit_demo:"Заявки будут поступать на учебный счёт Bybit Demo.",
  live:"Заявки будут поступать на реальный счёт Bybit. Сделки могут привести к потере средств."
};
let robotLoaded=false, robotRequest=0, selectedMode=null;
function scoped(path, mode=selectedMode) {
  return path+(mode ? "?mode="+encodeURIComponent(mode) : "");
}
const amount = value=>Number(value).toLocaleString("ru-RU",{maximumFractionDigits:8});
function renderAccount(mode,account) {
  const paper=mode==="paper";
  $("#account-title").textContent=paper?"Учебный счёт · Paper":"Эквити Bybit · "+modeNames[mode];
  const value=paper?paperAccount?.balance:account?.equity;
  $("#balance").textContent=value!=null?amount(value)+" USDT":"—";
  $("#account").textContent=paper ? "Счёт №"+paperAccount.id : (account ?
    "Доступно "+amount(account.available)+" USDT · сверка "+new Date(account.synced_at).toLocaleString("ru") :
    "Данные появятся после подключения и запуска робота.");
}
function showNotice(mode) {
  $("#mode-notice").hidden=mode==="paper";
  $("#mode-notice").textContent=modeNotices[mode]||"";
  $("#mode-notice").dataset.mode=mode;
}
$("#robot-mode").onchange=async e=>{
  selectedMode=e.target.value;robotLoaded=false;
  showNotice(selectedMode); renderAccount(selectedMode,null);
  $("#robot-form").inert=true; $("#robot-log").replaceChildren();
  $("#exchange-list").replaceChildren();
  for(const name of ["stop","kill","reset","emergency"]) $("#robot-"+name).hidden=true;
  try {await refreshRobot(true);} catch(error){status(error.message);}
};
function confirmLaunch(mode,control) {
  const d=$("#mode-dialog");
  $("#mode-description").textContent=modeNotices[mode]+" "+
    (control==="auto"?"Робот сможет самостоятельно открывать позиции.":"Для каждого входа потребуется ваше подтверждение.");
  $("#mode-confirm").textContent="Запустить "+modeNames[mode];
  $("#backtest-label").hidden=mode!=="live"; $("#backtest-check").checked=false;
  $("#mode-confirm").disabled=mode==="live";
  $("#backtest-check").onchange=()=>{$("#mode-confirm").disabled=!$("#backtest-check").checked;};
  d.returnValue="cancel"; d.showModal();
  return new Promise(resolve=>d.addEventListener("close",()=>resolve(d.returnValue==="confirm"),{once:true}));
}
async function refreshRobot(force=false) {
  const request=++robotRequest;
  const r=await api(scoped("/robot"));
  if(request!==robotRequest || !token) return;
  const form=$("#robot-form"), running=r.status==="running", stopped=r.status==="stopped";
  selectedMode=r.mode||"paper"; $("#robot-mode").value=selectedMode;
  $("#robot-mode").disabled=running || r.status==="paused";
  showNotice(selectedMode); renderAccount(selectedMode,r.exchange_account); form.inert=false;
  $("#robot-start").disabled=false;
  form.elements.leverage.max=selectedMode==="live"?5:10;
  if(force || !robotLoaded) {
    form.elements.control.value=r.control;
    for(const [name] of robotFields) form.elements[name].value=r.limits[name];
    robotLoaded=true;
  }
  $("#robot-settings").disabled=!stopped; $("#robot-start").hidden=!stopped;
  $("#robot-stop").hidden=!running; $("#robot-kill").hidden=r.status==="halted";
  $("#robot-reset").hidden=r.status!=="halted" && r.halt_reason!=="Серия убытков";
  $("#robot-emergency").hidden=selectedMode==="paper" || !(r.exchange_history||[]).some(i=>i.state==="open");
  const beat=r.heartbeat?new Date(r.heartbeat):null;
  $("#robot-state").textContent=[modeNames[selectedMode],robotStatuses[r.status],r.halt_reason,
    beat?"Связь с воркером "+beat.toLocaleTimeString("ru"):null,
    running && beat && Date.now()-beat.getTime()>90000?"Воркер не отвечает":null].filter(Boolean).join(" · ");
  const log=$("#robot-log"); log.replaceChildren();
  if(!r.decisions.length) log.textContent="Решений пока нет.";
  for(const d of r.decisions) {
    const row=document.createElement("p"), s=d.scenario;
    row.textContent=[new Date(d.created_at).toLocaleTimeString("ru"),d.symbol,
      decisionLabels[d.status],d.reason,d.trade_id?"Сделка №"+d.trade_id:null].filter(Boolean).join(" · ");
    if(d.rationale){const why=document.createElement("details"), title=document.createElement("summary");title.textContent="Почему возник сигнал";why.append(title,document.createTextNode(d.rationale));row.append(why);}
    if(s && s.qty) row.append(document.createElement("br"),(s.direction==="long"?"Покупка":"Продажа")+
      " · "+s.qty+" · "+s.leverage+"× · вход "+s.entry_low+"–"+s.entry_high+" · SL "+s.stop_loss+" · TP "+s.take_profit);
    if(d.status==="proposed" && Date.parse(d.expires_at)>Date.now()) {
      row.append(document.createElement("br"),"До "+new Date(d.expires_at).toLocaleTimeString("ru")+" ");
      for(const [choice,label] of [["accept","Принять"],["reject","Отклонить"]]) {
        const button=document.createElement("button");button.textContent=label;row.append(button);
        bind(button,async()=>{await api(scoped("/robot/decisions/"+d.id+"/"+choice),"POST");await refreshRobot();});
      }
    }
    log.append(row);
  }
  $("#exchange-journal").hidden=selectedMode==="paper";
  const list=$("#exchange-list"); list.replaceChildren();
  const states={sending:"Уточняется отправка",accepted:"Принят биржей",open:"Исполнен",closed:"Закрыт",cancelled:"Без исполнения",rejected:"Отклонён"};
  for(const item of r.exchange_history||[]) {
    const row=document.createElement("p");
    row.textContent=[item.symbol,states[item.state],item.filled>0?"Объём "+item.filled:null,
      item.avg_price?"Цена "+item.avg_price:null,item.fees!=null?"Комиссия входа "+item.fees:null,
      item.net_pnl!=null?"PnL "+item.net_pnl+" USDT":null,item.link].filter(Boolean).join(" · ");
    if(item.state==="sending" && r.status==="halted") {
      const resolve=document.createElement("button");
      resolve.textContent="Проверить отсутствующую заявку";
      bind(resolve,async()=>{
        if(!confirm("Вы проверили "+item.link+" в Bybit? Если ордер, исполнения и позиция отсутствуют, запись будет закрыта без повторной отправки.")) return;
        await api(scoped("/robot/entries/"+item.decision_id+"/resolve"),"POST");
        await refreshRobot();
      });
      row.append(document.createElement("br"),resolve);
    }
    for(const c of item.commands||[]){
      const actions={partial:"Закрыть часть",close:"Закрыть позицию",stop:"Перенести SL"};
      row.append(document.createElement("br"),actions[c.kind]+" · "+c.amount+" · "+c.note);
      if(c.state==="sending" && r.status==="halted"){
        const btn=document.createElement("button");btn.textContent="Сверить спорную команду";row.append(btn);
        bind(btn,async()=>{if(confirm("Проверили позицию и ордер в Bybit? Закрыть запись, если команда не исполнилась?")){
          await api(scoped("/position-commands/"+c.id+"/resolve"),"POST");await refreshRobot();
        }});
      }
    }
    if(item.state==="open"){
      const remaining=String(item.remaining??item.filled),mode=selectedMode;
      row.append(document.createElement("br"),"Остаток "+remaining+" · SL "+item.stop_loss+" · TP "+item.take_profit);
      for(const [kind,label] of [["partial","Закрыть часть"],["stop","Перенести SL"],["close","Закрыть позицию"]]){
        const btn=document.createElement("button");btn.textContent=label;row.append(btn);
        bind(btn,async()=>{
          const amount=kind==="close"?remaining:prompt(kind==="stop"?"Новая цена SL":"Объём части позиции");
          if(!amount || !confirm(modeNames[mode]+" · "+item.symbol+" · "+label+" · "+amount+" (объём позиции "+remaining+")?")) return;
          await api("/positions/"+item.decision_id+"/commands","POST",{request_id:crypto.randomUUID(),mode,symbol:item.symbol,kind,amount,expected:remaining});
          status("Команда передана воркеру");await refreshRobot();
        });
      }
    }
    list.append(row);
  }
  if(!list.children.length) list.textContent="Биржевых заявок пока нет.";

}
$("#robot-form").onsubmit=e=>{
  e.preventDefault();
  const data=Object.fromEntries(new FormData(e.target));
  for(const [name] of robotFields) data[name]=Number(data[name]);
  const mode=selectedMode;
  action($("#robot-start"),async()=>{
    if(!robotLoaded || !mode) return;
    if(mode!=="paper") {
      if(!await confirmLaunch(mode,data.control) || selectedMode!==mode) return;
      data.acknowledge=mode;
      if(mode==="live") data.backtest_reviewed=$("#backtest-check").checked;
    }
    await api(scoped("/robot/start",mode),"POST",data);await refreshRobot(true);
  });
};
for(const command of ["stop","kill","reset"]) bind($("#robot-"+command),async()=>{
  if(command==="reset" && !confirm("Начать новый отсчёт общей просадки и серии убытков? Робот останется остановлен.")) return;
  await api(scoped("/robot/"+command),"POST");await refreshRobot(true);
});
bind($("#robot-emergency"),async()=>{
  if(!confirm(modeNames[selectedMode]+": остановить робота и закрыть все его позиции по рынку?")) return;
  const r=await api("/positions/emergency-close","POST",{mode:selectedMode});
  status("В очереди воркера: "+r.queued+" из "+r.open);await refreshRobot(true);
});
async function pollRobot(){
  if(token && !document.hidden) {
    try {await refreshRobot();} catch(e){$("#robot-state").textContent=e.message;}
  }
  setTimeout(pollRobot,5000);
}
start().then(()=>refreshRobot(true)).catch(e=>status(e.message)).finally(()=>setTimeout(pollRobot,5000));
