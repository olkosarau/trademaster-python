"use strict";
const replayFields=[
  ["symbol","Торговая пара","BTCUSDT"],["days","Период, суток (1–7)",3],["capital","Стартовый капитал, USDT",10000],
  ["notional","Номинал позиции, USDT",1000],["fee_bps","Комиссия за сторону, б.п.",5.5],["spread_bps","Полный спред, б.п.",2],
  ["slip_bps","Проскальзывание за сторону, б.п.",2],["funding_8h_bps","Расход funding за 8 ч, б.п.",1],
  ["analytics_hour","Прочие расходы аналитики, USDT/ч",0],["input_tokens_hour","Входных токенов за час",0],["output_tokens_hour","Выходных токенов за час",0],["input_per_million","USDT за 1 млн входных токенов",0],["output_per_million","USDT за 1 млн выходных токенов",0],["trades_hour","Плановое число сделок в час",1]
];
for(const [name,title,value] of replayFields){
  const label=document.createElement("label"),input=document.createElement("input");
  label.textContent=title;input.name=name;input.value=value;input.required=true;
  if(name!=="symbol"){input.type="number";input.step=name==="days"?"1":"any";input.min=["capital","notional","trades_hour","days"].includes(name)?"0.00000001":"0";}
  if(name==="days"){input.min="1";input.max="7";}
  label.append(input);$("#replay-inputs").append(label);
}
function displayNum(value){return value==null?"—":Number(value).toLocaleString("ru",{maximumFractionDigits:5});}
function line(root,text){const p=document.createElement("p");p.textContent=text;root.append(p);}
function table(root,headers,rows){
  const grid=document.createElement("table");
  for(const [i,row] of [headers,...rows].entries()){
    const tr=grid.insertRow();for(const x of row){const cell=document.createElement(i?"td":"th");cell.textContent=x;tr.append(cell);}
  }
  root.append(grid);
}
function renderReplay(r){
  const el=$("#replay-report");el.replaceChildren();if(!r)return;
  const c=r.costs;
  line(el,`Период ${new Date(r.start).toLocaleString("ru")} – ${new Date(r.end).toLocaleString("ru")}. Сделок: ${r.trades.length}. Чистый результат: ${displayNum(r.net)} USDT. Просадка: ${displayNum(r.drawdown_pct)}%.`);
  if(r.limits)line(el,`Лимиты в расчёте: риск ${r.limits.risk_pct}% на вход, до ${r.limits.daily_trades} сделок в сутки, дневной предел ${r.limits.daily_loss_pct}%, серия ${r.limits.losses}.`);
  table(el,["Затраты, USDT","Бэктест","Один оборот за час"],[["Комиссии","fees"],["Спред","spread"],["Проскальзывание","slippage"],["Funding","funding"],["Аналитика","analytics"]].map(([label,key])=>[label,displayNum(r[key]),displayNum(c[key])]));
  line(el,`Аналитика: ${displayNum(c.hourly)} USDT/ч. Для покрытия затрат на часовую позицию нужно движение около ${displayNum(c.break_even_pct)}% (${displayNum(c.total)} USDT). За последние 60 закрытых минутных свечей: ${displayNum(r.moves)} неперекрывающихся движений этого размера по ценам закрытия. Это оценка амплитуды, а не число прибыльных сделок.`);
  const details=document.createElement("details"),sum=document.createElement("summary");sum.textContent="Сделки и основания входа";details.append(sum);el.append(details);
  for(const t of r.trades)line(details,`${new Date(t.opened).toLocaleString("ru")} · ${t.side} · ${displayNum(t.entry)} → ${displayNum(t.exit)} · ${t.reason} · ${displayNum(t.net_before_analytics)} USDT до расходов на аналитику. ${t.why.join(". ")}`);
}
$("#replay-form").onsubmit=async e=>{
  e.preventDefault();const button=$("button",e.target);button.disabled=true;$("#replay-status").textContent="Загружаем историю Bybit…";
  try{const p=Object.fromEntries(new FormData(e.target));p.days=Number(p.days);p.symbol=p.symbol.toUpperCase();renderReplay(await api("/research/replay","POST",p));$("#replay-status").textContent="Расчёт сохранён · "+p.symbol;}
  catch(err){$("#replay-status").textContent=err.message;}finally{button.disabled=false;}
};
async function comparisons(){
  const [rows,model]=await Promise.all([api("/research/compare?days="+$("#comparison-days").value),api("/research/observer")]);
  const root=$("#comparison");root.replaceChildren();
  table(root,["Среда","Закрыто","PnL, USDT","Комиссии","Просадка, %","Вход к mid, б.п."],rows.map(r=>[modeNames[r.mode],r.count,...[r.net,r.fees,r.drawdown,r.slippage].map(displayNum)]));
  line(root,"Просадка по минутным замерам работающего робота. Вход к mid учитывает спред. Прочерк означает, что измерений недостаточно.");
  const obs=$("#observer");obs.replaceChildren();
  line(obs,"Оценка TP раньше SL по ранее завершённым сигналам того же направления и диапазона score. Наблюдатель не управляет ордерами.");
  for(const [sym,side,prob,n] of model.latest)line(obs,`${sym} · ${side}: ${displayNum(Number(prob)*100)}% · исторических исходов: ${n}`);
  if(model.groups.length)table(obs,["Сигналы","Исходы","Brier наблюдателя","Brier базовой оценки"],model.groups.map(([used,n,b,base])=>[used?"Исполненные":"Пропущенные",n,displayNum(b),displayNum(base)]));
  else line(obs,"Пока нет завершённых сигналов с прогнозом. Оценки накапливаются после обновления.");
}
bind($("#compare-load"),comparisons);
async function loadResearch(){
  if(!token || $("#content").hidden){setTimeout(loadResearch,1000);return;}
  try{const r=await api("/research/last");if(r){for(const [key,value] of Object.entries(r.params))$("#replay-form").elements[key].value=value;renderReplay(r);}await comparisons();}
  catch(err){$("#replay-status").textContent=err.message;}
}
loadResearch();

bind($("#journal-load"),async()=>{
  const rows=await api("/research/journal?mode="+$("#journal-mode").value),root=$("#trade-audit");root.replaceChildren();
  if(!rows.length)line(root,"В выбранной среде пока нет сделок робота.");
  for(const t of rows){
    line(root,`${new Date(t.opened).toLocaleString("ru")} · ${t.symbol} · ${t.side} · вход ${displayNum(t.entry)} · SL ${displayNum(t.sl)} · TP ${displayNum(t.tp)}`);
    if(t.why)line(root,t.why);
    if(t.partials||t.adds)line(root,`Добавлений: ${t.adds}. Частичных закрытий: ${t.partials}.`);
    for(const [kind,amount,note] of t.actions||[])line(root,`${kind} · ${amount} · ${note}`);
    for(const fill of t.fills||[])line(root,`Закрыто ${fill.qty} по ${displayNum(fill.price)} · PnL ${displayNum(fill.pnl)} · ордер ${fill.order}`);
    if(t.reason)line(root,`Выход: ${t.reason} · ${displayNum(t.exit)}`);
    line(root,t.closed?`Закрыта ${new Date(t.closed).toLocaleString("ru")} · итог ${displayNum(t.net)} USDT`:"Позиция открыта");
  }
});
