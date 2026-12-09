"use strict";
const $ = id => document.getElementById(id);
const token = document.querySelector('meta[name="turbox-token"]').content;
const split = value => value.split(/[\n,;]+/).map(x => x.trim()).filter(Boolean);
const toIso = value => value ? value.trim().split(".").reverse().join("-") : "";
const toRu = value => value.split("-").reverse().join(".");
const stateNames = {queued:"В очереди",running:"Выполняется",stopping:"Останавливается",stopped:"Остановлено",interrupted:"Прервано",completed:"Готово",partial:"Есть ошибки или неполные данные",failed:"Ошибка",authorization_required:"Требуется ручная авторизация Travelpayouts"};
const kinds = {search:"Поиск туров",hotel:"Гостиничный поиск",affiliate:"Партнёрские ссылки",research:"Сбор отзывов",stats:"Анализ и экспорт"};
let settings = {}, jobs = [], selected = null, renderedDetail = "";
const add = (parent, tag, value) => {const node=document.createElement(tag); node.textContent=value; parent.append(node); return node;};

async function api(url, data) {
  const options = data === undefined ? {} : {method:"POST", headers:{"Content-Type":"application/json","X-TurBox-Token":token}, body:JSON.stringify(data)};
  const response = await fetch(url, options);
  const json = await response.json().catch(() => ({}));
  if (!response.ok) throw Error(json.error || `Ошибка ${response.status}`);
  return json;
}
function show(message, error=false) {
  $("message").textContent=message;
  $("message").hidden=!message;
  $("message").classList.toggle("error", error);
}
const safe = action => async event => {
  event?.preventDefault();
  try { await action(event); } catch (error) { show(error.message,true); }
};
function tab(id) {
  document.querySelectorAll("main > section").forEach(section=>{section.hidden=section.id!==id;});
  document.querySelectorAll("[data-tab]").forEach(button=>{
    if(button.dataset.tab===id) button.setAttribute("aria-current","page");
    else button.removeAttribute("aria-current");
  });
}
function addGroup(group={}) {
  const fieldset=$("group-template").content.firstElementChild.cloneNode(true);
  const field = name=>fieldset.querySelector(`[name="${name}"]`);
  const [from,to]=(group.date_range||"").split("-");
  const [low,high]=(group.nights||"7-8").split("-");
  const filters=group.filters||"";
  const [pmin,pmax]=(filters.match(/цена:([\d-]+)/)?.[1]||"").split("-");
  const meals=(filters.match(/питание:\((.*?)\)/)?.[1]||"").split("|");
  const fields={cities:(group.cities||[]).join("\n"),countries:(group.countries||[]).join("\n"),from:toIso(from),to:toIso(to),nights_min:low,nights_max:high||"",adults:group.adults||"2",rating:filters.match(/рейтинг:(\d)/)?.[1]||"",price_min:pmin,price_max:pmax||"",sort:filters.match(/сортировка:([^|]+)/)?.[1]||"цена"};
  Object.entries(fields).forEach(([name,value])=>{field(name).value=value;});
  Array.from(field("meal").options,o=>{o.selected=meals.includes(o.value);});
  fieldset.querySelector('[data-action="remove"]').onclick=()=>{if($("groups").children.length>1) fieldset.remove();};
  $("groups").append(fieldset);
}
function applySearch(data) {
  $("groups").replaceChildren();
  (data.templates?.length ? data.templates : [{}]).forEach(addGroup);
  $("cheapest").checked=!!data.cheapest;
}
function searchData() {
  const templates=Array.from($("groups").children, group=>{
    const field=name=>group.querySelector(`[name="${name}"]`);
    const v=name=>field(name).value;
    let filters=[];
    if(v("price_min")||v("price_max")) filters.push(`цена:${v("price_min")}-${v("price_max")}`);
    if(v("rating")) filters.push(`рейтинг:${v("rating")}`);
    filters.push(`питание:(${Array.from(field("meal").selectedOptions,o=>o.value).join("|")})`,`сортировка:${v("sort")}`);
    return {cities:split(v("cities")),countries:split(v("countries")),date_range:[v("from"),v("to")].filter(Boolean).map(toRu).join("-"),nights:[v("nights_min"),v("nights_max")].filter(Boolean).join("-"),adults:v("adults"),filters:filters.join("|")};
  });
  return {templates,cheapest:$("cheapest").checked,convert:$("convert").checked};
}
const hotelData=()=>({urls:$("hotel-urls").value,cities:split($("hotel-cities").value).join("\n")});
function researchData() {
  const form=$("research-form");
  const options=Object.fromEntries(new FormData(form));
  return {text:$("research-items").value,options};
}
function putOptions(select, values) {
  const previous=select.value;
  select.replaceChildren(new Option("Выберите…",""));
  for(const [key,value] of values) select.add(new Option(value,key));
  select.value=Array.from(select.options).some(option=>option.value===previous)?previous:"";
}
const jobLabel = job => {
  const kind = job.parameters?.synthetic ? "Синтетический пример" : (kinds[job.kind] || job.kind);
  return `${kind} · ${stateNames[job.status] || job.status} · ${new Date(job.created).toLocaleString("ru")}`;
};
async function refreshJobs() {
  jobs=await api("/api/jobs");
  putOptions($("affiliate-source"),jobs.filter(j=>["search","hotel","affiliate"].includes(j.kind)).map(j=>[j.id,jobLabel(j)]));
  putOptions($("stats-source"),jobs.filter(j=>j.kind==="research").map(j=>[j.id,jobLabel(j)]));
  $("job-list").replaceChildren();
  for(const job of jobs) add($("job-list"),"button",jobLabel(job)).onclick=safe(async()=>{selected=job.id;await detail();});
  if(selected && !$("jobs").hidden) await detail();
}
async function detail() {
  const job=await api(`/api/jobs/detail/${selected}`);
  if (job.id !== selected) return;
  const snapshot = JSON.stringify(job);
  if (snapshot === renderedDetail) return;
  renderedDetail = snapshot;
  const view=$("job-detail");
  const open=view.querySelector("details")?.open;
  view.replaceChildren();
  add(view,"h3",jobLabel(job));
  add(view,"p",`${job.stage ? job.stage + " · " : ""}Обработано ${job.completed}${job.total ? ` из ${job.total}` : ""}`);
  if(job.current) add(view,"p",job.current);
  if(Object.keys(job.counts).length) add(view,"p",Object.entries(job.counts).map(([k,v])=>`${k}: ${v}`).join(" · "));
  if(["queued","running","stopping"].includes(job.status)) {
    if(job.status!=="stopping") add(view,"button","Остановить после текущей операции").onclick=safe(()=>api(`/api/jobs/stop/${job.id}`,{}));
  }
  if(job.status==="authorization_required") {
    add(view,"p","Travelpayouts просит войти вручную. После входа конвертация продолжится автоматически.");
    add(view,"button","Открыть Chrome для входа").onclick=safe(()=>start("affiliate",{source:job.id,manual_login:true}));
  }
  const links=add(view,"div","");links.className="file-list";
  for(const name of [...job.files,"job.log"]) {
    if(name==="job.log"&&!job.log) continue;
    add(links,"a",name).href=`/api/jobs/file/${job.id}/${encodeURIComponent(name)}`;
  }
  if(job.search_rows.length) {const preview=add(view,"details","");preview.open=true;add(preview,"summary","Результаты поиска");add(preview,"pre",job.search_rows.join("\n"));}
  if(job.partners.length) {
    const wrap=add(view,"div","");wrap.className="table-wrap";const table=add(wrap,"table","");
    const header=add(table,"tr",""); ["Запись","Статус","Исходная ссылка","Партнёрская ссылка"].forEach(value=>add(header,"th",value));
    for(const row of job.partners) {const tr=add(table,"tr","");[row.key,row.status,row.source_url||"",row.partner_url||""].forEach(v=>add(tr,"td",v));}
  }
  if(job.research.length) {
    const table=add(view,"table",""); const header=add(table,"tr","");["Отель","Статус","Отзывов","Кандидаты"].forEach(value=>add(header,"th",value));
    const confirmations={};
    for(const row of job.research) {
      const tr=add(table,"tr","");[row.name,row.status,(row.collection?.full||0)+(row.collection?.incomplete||0)].forEach(value=>add(tr,"td",value));
      const container=add(tr,"td","");
      if(row.status==="ambiguous" && row.candidates?.length){
        const select=add(container,"select","");select.setAttribute("aria-label",`Выбор для ${row.name}`);putOptions(select,row.candidates.map(c=>[c.source_id,`${c.name}, ${c.resort||c.country||c.source_id}`]));select.onchange=()=>{confirmations[row.input_index]=select.value;};
      }
    }
    if(!job.parameters?.synthetic && !["queued","running","stopping"].includes(job.status)){
      add(view,"button","Продолжить сбор и применить уточнения").onclick=safe(()=>start("research",{...job.parameters,resume:job.id,confirmation_source:job.id,confirmations}));
    }
  }
  if(job.statistics.length) {
    if (job.statistics.some(row => row.synthetic)) add(view, "p", "Рейтинги и отзывы в этом расчёте вымышлены.");
    const table=add(view,"table","");const header=add(table,"tr","");["Отель","Рейтинг TopHotels","Средняя выборки","Оценок / отзывов","Распределение"].forEach(value=>add(header,"th",value));
    for(const row of job.statistics) {const tr=add(table,"tr","");const sample=row.sample;[row.name,row.official.overall??"—",sample.mean?.toFixed(2)??"—",`${sample.rating_count} / ${sample.reviews}`,Object.entries(sample.distribution).map(([k,v])=>`${k}: ${v}`).join(" · ")].forEach(value=>add(tr,"td",value));}
    for(const row of job.statistics) {
      const points=(row.official.yearly||[]).filter(point=>Number.isFinite(point.rating)).sort((a,b)=>a.year-b.year);
      if(!points.length) continue;
      const chart=add(view,"figure","");add(chart,"figcaption",`${row.name} · Официальные годовые рейтинги`);
      const svg=document.createElementNS("http://www.w3.org/2000/svg","svg");svg.setAttribute("viewBox","0 0 360 95");svg.setAttribute("width","360");svg.setAttribute("role","img");svg.setAttribute("aria-label",points.map(p=>`${p.year}: ${p.rating}`).join(", "));chart.append(svg);
      const coords=points.map((p,i)=>[20+320*i/Math.max(1,points.length-1),72-p.rating*12]);
      const line=document.createElementNS(svg.namespaceURI,"polyline");line.setAttribute("points",coords.map(pair=>pair.join(",")).join(" "));line.setAttribute("fill","none");line.setAttribute("stroke","#006454");line.setAttribute("stroke-width","2");svg.append(line);
      points.forEach((p,i)=>{const label=document.createElementNS(svg.namespaceURI,"text");label.setAttribute("x",coords[i][0]);label.setAttribute("y",86);label.setAttribute("text-anchor","middle");label.setAttribute("font-size","10");label.textContent=p.year;svg.append(label);});
    }
  }
  if(job.log) {const log=add(view,"details",""); log.open=open||false; add(log,"summary","Журнал выполнения");add(log,"pre",job.log);}
}
async function start(kind, data) {
  const result=await api(`/api/jobs/${kind}`,data);
  selected=result.id; tab("jobs"); show("Задание запущено"); await refreshJobs();
}
async function save(values) {const response=await api("/api/settings",values);settings=response.settings;return response;}
document.querySelectorAll("[data-tab]").forEach(button=>button.onclick=()=>{tab(button.dataset.tab);show("");});
document.querySelector('[data-action="group"]').onclick=()=>addGroup();
document.querySelector('[data-action="profile"]').onclick=safe(async()=>{
  const name=$("profile-name").value.trim();if(!name) throw Error("Введите имя шаблона");
  const search=searchData();await api("/api/preview/search",search);
  await save({search,profiles:{...settings.profiles,[name]:search}});
  putOptions($("profile-list"),Object.keys(settings.profiles).map(x=>[x,x]));show("Шаблон сохранён");
});
$("profile-list").onchange=()=>{const name=$("profile-list").value;if(name){applySearch(settings.profiles[name]);$("profile-name").value=name;}};
const inputs={search:searchData,hotel:hotelData,research:researchData};
document.querySelectorAll("[data-preview]").forEach(button=>button.onclick=safe(async()=>{
  const kind=button.dataset.preview;
  const preview=await api(`/api/preview/${kind}`,inputs[kind]());
  const view=$(`${kind}-preview`); view.hidden=false;
  view.textContent=kind==="search"?`Запросов: ${preview.count}\n${preview.rows.join("\n")}`:
    kind==="hotel"?`Запросов: ${preview.count}\nПовторы городов: ${preview.duplicates}\n${preview.cities.join(", ")}\n${preview.hotels.map(h=>`${h.country}, ${h.dates}, ночей: ${h.nights}, взрослых: ${h.adults}`).join("\n")}`:formatResearchPreview(preview);
}));

function formatResearchPreview(preview) {
  const rows = preview.items.map(item => {
    const identity = item.hotel_id ? ` (${item.hotel_id})` : "";
    const price = item.user_price == null ? "" : ` — ${item.user_price} ${item.currency || ""}`.trimEnd();
    return `${item.input_index}. ${item.name}${identity}${price}`;
  });
  const errors = preview.errors.map(error => `Строка ${error.row}: ${error.reason}. Исправьте исходный список.`);
  return [`Распознано: ${rows.length}`, ...rows, ...errors].join("\n");
}
$("search-form").onsubmit=safe(async()=>{const data=searchData();await start("search",data);await save({search:data});});
$("hotel-form").onsubmit=safe(async()=>{const data=hotelData();await start("hotel",data);await save({hotel:data});});
$("affiliate-form").onsubmit=safe(()=>start("affiliate",{source:$("affiliate-source").value,retry:$("affiliate-retry").checked,manual_login:$("affiliate-manual").checked}));
const networkKeys=["timeout","pause","hotel_ttl","review_ttl"];
$("settings-form").onsubmit=safe(async()=>{await save({headless:$("headless").checked,network:Object.fromEntries(networkKeys.map(k=>[k,Number($(k).value)]))});show("Настройки сохранены");});
$("research-form").onsubmit=safe(async()=>{const data=researchData();await start("research",data);await save({research:data.options});});
$("research-file").onchange=safe(async()=>{const file=$("research-file").files[0];if(file){if(file.size>2e6)throw Error("Файл списка больше 2 МБ");$("research-items").value=await file.text();}});
$("stats-source").onchange=safe(async()=>{
  const key=$("stats-source").value;$("stats-hotels").replaceChildren();if(!key)return;
  const response=await api(`/api/jobs/detail/${key}`);
  for(const item of response.research) if(item.hotel_id)$("stats-hotels").add(new Option(item.name,item.hotel_id));
});
const demoButton = $("load-demo");
if (demoButton) demoButton.onclick = safe(async () => {
  const {id} = await api("/api/demo", {});
  await refreshJobs();
  $("stats-source").value = id;
  await $("stats-source").onchange();
  show("Загружены три вымышленных отеля. Можно запустить расчёт или добавить фильтры.");
});
$("stats-form").onsubmit=safe(()=>start("stats",{source:$("stats-source").value,month:$("analysis-month").value,
  stay_from:$("analysis-from").value,stay_to:$("analysis-to").value,published_from:$("analysis-published-from").value,published_to:$("analysis-published-to").value,
  rating_min:$("analysis-min").value,rating_max:$("analysis-max").value,category:$("analysis-category").value,months:$("analysis-months").value,
  hotel_ids:Array.from($("stats-hotels").selectedOptions,o=>o.value),groups:$("analysis-words").value.split("\n").map(split).filter(x=>x.length),
  match_all:$("analysis-all").checked,include_comments:$("analysis-comments").checked,fragments:$("analysis-fragments").checked,statistics_only:$("analysis-only").checked}));
safe(async()=>{
  const response=await api("/api/settings");settings=response.settings;
  applySearch(settings.search); $("hotel-urls").value=settings.hotel.urls;$("hotel-cities").value=settings.hotel.cities;
  $("headless").checked=settings.headless;
  for(const key of networkKeys) $(key).value=settings.network[key];
  for(const [key,value] of Object.entries(settings.research||{})) {const node=$("research-form").elements.namedItem(key);if(node) {if(node.type==="checkbox")node.checked=!!value;else node.value=value;}}
  putOptions($("profile-list"),Object.keys(settings.profiles).map(x=>[x,x]));
  $("result-dir").textContent=`Результаты: ${response.results_path}`;
  $("auth-status").textContent=response.travelpayouts?"Источник настроек Travelpayouts обнаружен. Состояние входа проверяется при запуске.":"Настройте вход Travelpayouts по инструкции в README.";
  await refreshJobs();
  window.setInterval(()=>refreshJobs().catch(()=>{}),2200);
})();
