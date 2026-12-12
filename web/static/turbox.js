"use strict";
const $ = id => document.getElementById(id);
const token = document.querySelector('meta[name="turbox-token"]').content;
const split = value => value.split(/[\n,;]+/).map(x => x.trim()).filter(Boolean);
const toIso = value => value ? value.trim().split(".").reverse().join("-") : "";
const toRu = value => value.split("-").reverse().join(".");
const stateNames = {queued:"В очереди",running:"Выполняется",stopping:"Останавливается",stopped:"Остановлено",interrupted:"Прервано",completed:"Готово",partial:"Есть ошибки или неполные данные",failed:"Ошибка",authorization_required:"Требуется ручная авторизация Travelpayouts"};
const kinds = {search:"Поиск туров",hotel:"Гостиничный поиск",affiliate:"Партнёрские ссылки",research:"Сбор отзывов",stats:"Анализ и экспорт"};
let settings = {}, jobs = [], selected = null, renderedDetail = "";
let reviewTarget = null;
let renderedHistory = "";
const activeStatuses = ["queued", "running", "stopping"];
const months = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"];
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
  show("");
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
  fieldset.querySelectorAll('[name="meal"]').forEach(input=>{input.checked=meals.includes(input.value);});
  fieldset.querySelector('[data-action="remove"]').onclick=()=>{
    if ($("groups").children.length > 1) fieldset.remove();
    describeGroups();
  };
  fieldset.addEventListener("input", describeGroups);
  $("groups").append(fieldset);
  describeGroups();
}
function describeGroups() {
  const today = toIso(new Date().toLocaleDateString("ru-RU"));
  const past = [];
  Array.from($("groups").children).forEach((group, index) => {
    const value = name => group.querySelector(`[name="${name}"]`).value;
    const from = value("from"), to = value("to");
    const cities = split(value("cities")), countries = split(value("countries"));
    const compact = entries => entries.length > 2 ? `${entries.slice(0, 2).join(", ")} +${entries.length - 2}` : entries.join(", ");
    const parts = [compact(cities), compact(countries), [from, to].filter(Boolean).map(toRu).join("–"),
      value("nights_min") && `${[value("nights_min"), value("nights_max")].filter(Boolean).join("–")} ночей`];
    if (from && from < today) past.push(index + 1);
    group.querySelector("summary").textContent = [`Группа ${index + 1}`, ...parts.filter(Boolean)].join(" · ");
  });
  $("past-dates").hidden = !past.length;
  $("past-dates").textContent = past.length ? `Прошедшие даты в группах ${past.join(", ")}. Обновите даты перед запуском.` : "";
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
    const meals = [...group.querySelectorAll('[name="meal"]:checked')].map(input => input.value);
    filters.push(`питание:(${meals.join("|")})`,`сортировка:${v("sort")}`);
    return {cities:split(v("cities")),countries:split(v("countries")),date_range:[v("from"),v("to")].filter(Boolean).map(toRu).join("-"),nights:[v("nights_min"),v("nights_max")].filter(Boolean).join("-"),adults:v("adults"),filters:filters.join("|")};
  });
  return {templates,cheapest:$("cheapest").checked,convert:$("convert").checked};
}
const hotelData=()=>({urls:$("hotel-urls").value,cities:split($("hotel-cities").value).join("\n")});
function monthPicker(id) {
  const picker = $(id);
  months.forEach((name, index) => {
    const label = add(picker, "label", "");
    const box = add(label, "input", "");
    box.type = "checkbox";
    box.value = index + 1;
    label.append(name);
  });
  const clear = add(picker, "button", "Снять выбор");
  clear.type = "button";
  clear.onclick = () => setMonths(id, []);
  add(picker, "p", "Без отметок учитываются все месяцы.");
}
function setMonths(id, value) {
  const keys = Array.isArray(value) ? value.map(String) : String(value || "").split(/[,;\s]+/);
  $(id).querySelectorAll('input[type="checkbox"]').forEach(box => { box.checked = keys.includes(box.value); });
}
const selectedMonths = id => [...$(id).querySelectorAll("input:checked")].map(box => Number(box.value));
monthPicker("research-months");
monthPicker("analysis-months");
months.forEach((name, index) => $("analysis-month").add(new Option(name, String(index + 1))));
function researchData() {
  const form=$("research-form");
  const options=Object.fromEntries(new FormData(form));
  options.months = selectedMonths("research-months");
  for (const key of ["include_unknown_dates", "include_unknown_ratings"]) options[key] = form.elements[key].checked;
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
function affiliateLabel(job) {
  const source = job.affiliate_source;
  return [jobLabel(job), job.kind === "affiliate" ? `исходник: ${kinds[source.kind]}` : "",
    source.destinations.join(", "), source.cities.join(", "), source.hotels.join(", "),
    `ссылок: ${source.links}`, source.converted ? "ранее конвертировали" : ""].filter(Boolean).join(" · ");
}
async function refreshJobs() {
  jobs=await api("/api/jobs");
  putOptions($("affiliate-source"),jobs.filter(j=>j.affiliate_source?.links && !activeStatuses.includes(j.status))
    .map(j=>[j.id,affiliateLabel(j)]));
  putOptions($("stats-source"),jobs.filter(j=>j.kind==="research").map(j=>[j.id,jobLabel(j)]));
  renderHistory();
  if(selected && !$("jobs").hidden) await detail();
}
function renderHistory() {
  const query = $("history-query").value.trim().toLocaleLowerCase("ru");
  const kind = $("history-kind").value, status = $("history-status").value;
  const visible = jobs.filter(job => (!kind || job.kind === kind) && (!status || job.status === status) &&
    (!query || [...(job.result_summary?.names || []), ...(job.affiliate_source?.hotels || [])]
      .some(name => name.toLocaleLowerCase("ru").includes(query))));
  const snapshot = JSON.stringify([selected, visible.map(job => [job.id, jobLabel(job), job.result_summary])]);
  if (snapshot === renderedHistory) return;
  renderedHistory = snapshot;
  $("job-list").replaceChildren();
  for (const job of visible) {
    const summary = job.result_summary;
    const button = add($("job-list"), "button", jobLabel(job));
    if (job.id === selected) button.setAttribute("aria-current", "true");
    if (summary) {
      add(button, "span", summary.names.join(", "));
      add(button, "small", [
        `Отелей ${summary.hotel_count}, отзывов ${summary.review_count}`,
        summary.complete ? "Полнота подтверждена" : "Полнота не подтверждена",
        summary.reason, summary.export ? "Есть архив" : ""
      ].filter(Boolean).join(" · "));
    }
    button.onclick = safe(async () => {
      selected = job.id;
      closeReviews();
      renderHistory();
      await detail();
    });
  }
  if (!visible.length) add($("job-list"), "p", "Подходящих заданий нет.");
}
async function detail() {
  const job=await api(`/api/jobs/detail/${selected}`);
  if (job.id !== selected) return;
  const active = activeStatuses.includes(job.status);
  const snapshot = JSON.stringify(job);
  updateProgressTimer(job);
  if (snapshot === renderedDetail) return;
  renderedDetail = snapshot;
  const view=$("job-detail");
  const open=view.querySelector("details")?.open;
  view.replaceChildren();
  if (job.reason_label) add(view, "p", job.reason_label);
  add(view,"p",`${job.stage ? job.stage + " · " : ""}Обработано ${job.completed}${job.total ? ` из ${job.total}` : ""}`);
  if(job.progress) renderResearchProgress(view, job);
  else if(job.current) add(view,"p",job.current);
  if(Object.keys(job.counts).length) add(view,"p",Object.entries(job.counts).map(([k,v])=>`${k}: ${v}`).join(" · "));
  if(active) {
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
  for (const filename of job.exports) add(links, "a", filename).href = `/api/jobs/export/${job.id}/${encodeURIComponent(filename)}`;
  if(job.search_rows.length) {const preview=add(view,"details","");preview.open=true;add(preview,"summary","Результаты поиска");add(preview,"pre",job.search_rows.join("\n"));}
  if(job.partners.length) renderPartners(view, job.partners);
  const confirmations={}, directReferences={};
  if(job.research.length) {
    const wrap = add(view, "div", "");
    wrap.className = "table-wrap";
    const table=add(wrap,"table",""); const header=add(table,"tr","");["Отель","Результат сбора","Отзывов","Действия"].forEach(value=>add(header,"th",value));
    for(const row of job.research) {
      const tr=add(table,"tr","");
      const label = row.hotel_id ? `${row.name} · ${row.hotel_id}` : row.name;
      const report = row.collection;
      const outcome = [row.reason_label || row.status, row.message, report &&
        (report.complete ? "Полнота подтверждена" : "Полнота не подтверждена"),
        report?.error_count ? `Ошибок в этом запуске ${report.error_count}` : ""].filter(Boolean).join(" · ");
      [label,outcome,(report?.full||0)+(report?.incomplete||0)].forEach(value=>add(tr,"td",value));
      const container=add(tr,"td","");
      if(row.status==="ambiguous" && row.candidates?.length){
        const select=add(container,"select","");select.setAttribute("aria-label",`Выбор для ${row.name}`);putOptions(select,row.candidates.map(c=>[c.source_id,[c.name,c.stars && `${c.stars}★`,c.rating,c.region || c.resort || c.country || c.source_id].filter(Boolean).join(" · ")]));select.onchange=()=>{confirmations[row.input_index]=select.value;};
      }
      if (!row.hotel_id && !active) {
        const direct = add(container, "input", "");
        direct.placeholder = "Ссылка TopHotels или ID";
        direct.setAttribute("aria-label", `Ссылка или ID для ${row.name}`);
        direct.oninput = () => { directReferences[row.input_index] = direct.value; };
      }
      if (row.hotel_id && report) {
        const actions = add(container, "div", "");
        actions.className = "file-list";
        add(actions, "button", "Читать отзывы").onclick = safe(() => showReviews(job.id, row.hotel_id, 1));
        for (const format of ["md", "json", "jsonl"]) {
          add(actions, "a", format.toUpperCase()).href = `/api/jobs/reviews/${job.id}/${row.hotel_id}/${format}`;
        }
        if (!active) add(actions, "button", "ZIP отеля").onclick = safe(() => exportCollection(job.id, row.hotel_id));
      }
    }
  }
  if (job.kind === "research" && !job.parameters?.synthetic && !active) {
    const actions = add(view, "div", "");
    actions.className = "toolbar";
    const resume = {...job.parameters,resume:job.id,confirmation_source:job.id,confirmations,direct_references:directReferences};
    const limitLabel = add(actions, "label", "Новый лимит полных отзывов на отель");
    const limit = add(limitLabel, "input", "");
    limit.type = "number";
    limit.min = "1";
    limit.value = resume.options?.limit || "";
    limit.placeholder = "Без ограничения";
    add(actions,"button","Продолжить сбор и применить уточнения").onclick=safe(()=>{
      if (!limit.reportValidity()) return;
      return start("research",{...resume,options:{...resume.options,limit:limit.value},retry_reviews:false});
    });
    if (job.research.some(row => row.collection?.retryable)) {
      add(actions,"button","Повторить проблемные отзывы").onclick=safe(()=>start("research",{...resume,retry_reviews:true}));
    }
  }
  if (job.kind === "research" && !active && job.research.some(row => row.hotel_id && row.collection)) {
    add(view, "button", "ZIP всего задания").onclick = safe(() => exportCollection(job.id));
  }
  if(job.statistics.length) {
    if (job.statistics.some(row => row.synthetic)) add(view, "p", "Рейтинги и отзывы в этом расчёте вымышлены.");
    const table=add(view,"table","");const header=add(table,"tr","");["Отель","Рейтинг TopHotels","Средняя выборки","Оценок / отзывов","Распределение"].forEach(value=>add(header,"th",value));
    for(const row of job.statistics) {const tr=add(table,"tr","");const sample=row.sample;[row.name,row.official.overall??"—",sample.mean?.toFixed(2)??"—",`${sample.rating_count} / ${sample.reviews}`,Object.entries(sample.distribution).map(([k,v])=>`${k}: ${v}`).join(" · ")].forEach(value=>add(tr,"td",value));}
    for(const row of job.statistics) {
      if (row.period) {
        const period = row.period;
        const dates = period.stay_from ? `${period.stay_from} … ${period.stay_to}` : "даты отдыха неизвестны";
        const note = row.sample.reviews === period.core_review_count ? "" :
          " Core учитывает отзывы с датой отдыха и оценкой, влияющие на рейтинг, в сопоставимых годах.";
        add(view, "p", `${row.name} · общая выборка ${dates}, ${row.sample.reviews} отзывов, без даты ${period.unknown_stay_dates}. ` +
          `Месяцы и сезоны Core ${period.core_years.join(", ")}, ${period.core_review_count} оценок.${note}`);
      }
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
async function exportCollection(id, hotel) {
  const {file} = await api(`/api/jobs/export/${id}`, {hotel_id: hotel});
  const link = document.createElement("a");
  link.href = `/api/jobs/export/${id}/${encodeURIComponent(file)}`;
  link.download = file;
  link.click();
  await refreshJobs();
}
function closeReviews() {
  reviewTarget = null;
  $("review-view").hidden = true;
}
async function showReviews(id, hotel, page) {
  const target = {id, hotel, page};
  reviewTarget = target;
  const result = await api(`/api/jobs/reviews/${id}/${hotel}?page=${page}`);
  if (reviewTarget !== target) return;
  $("review-heading").textContent = result.hotel;
  const entries = $("review-entries");
  entries.replaceChildren();
  for (const row of result.rows) renderReview(entries, row);
  if (!result.rows.length) add(entries, "p", "Сохранённых отзывов пока нет.");
  const pages = Math.max(1, Math.ceil(result.total / result.page_size));
  $("reviews-page").textContent = `Страница ${page} из ${pages} · отзывов ${result.total}`;
  $("reviews-prev").disabled = page <= 1;
  $("reviews-next").disabled = page >= pages;
  $("review-view").hidden = false;
  $("review-heading").scrollIntoView({block:"start"});
}
function renderReview(parent, row) {
  const entry = add(parent, "article", "");
  add(entry, "h4", row.title || `Отзыв ${row.id}`);
  add(entry, "p", [`Оценка ${row.rating ?? "—"}`, `Опубликован ${row.published_at || "—"}`,
    `Отдых ${row.stay_date || row.stay_month || "—"}`, row.tourist_category].filter(Boolean).join(" · "));
  if (!row.text_complete) add(entry, "p", {
    absent: "Источник подтвердил отсутствие текста", extraction_error: "Ошибка извлечения текста",
    partial: "Неполный текст",
  }[row.text_status] || "Полнота текста не подтверждена");
  const text = add(entry, "p", row.text || "");
  text.className = "review-text";
  for (const [label, value] of [["Преимущества", row.advantages], ["Недостатки", row.disadvantages]]) {
    if (value) add(entry, "p", `${label}: ${value}`).className = "review-text";
  }
  for (const comment of row.comments || []) {
    add(entry, "h5", comment.kind === "hotel_response" ? "Ответ отеля" : "Комментарий");
    add(entry, "p", comment.text).className = "review-text";
  }
  if (/^https:\/\/(?:www\.)?tophotels\.ru\/review\/\d+\/?(?:[?#].*)?$/.test(row.url || "")) {
    const link = add(entry, "a", "Оригинал на TopHotels");
    link.href = row.url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
  }
}
$("reviews-close").onclick = closeReviews;
$("reviews-prev").onclick = safe(() => showReviews(reviewTarget.id, reviewTarget.hotel, reviewTarget.page - 1));
$("reviews-next").onclick = safe(() => showReviews(reviewTarget.id, reviewTarget.hotel, reviewTarget.page + 1));
for (const [key, label] of Object.entries(kinds)) $("history-kind").add(new Option(label, key));
for (const [key, label] of Object.entries(stateNames)) $("history-status").add(new Option(label, key));
$("history-filters").addEventListener("input", renderHistory);
function updateProgressTimer(job) {
  const timer = $("research-elapsed");
  if (timer && job.progress && timer.dataset.job === job.id) {
    timer.textContent = progressDuration(job);
  }
}
function progressDuration(job) {
  const elapsed = activeStatuses.includes(job.status) ?
    Math.max(job.progress.elapsed_seconds, Math.floor((Date.now() - Date.parse(job.created)) / 1000)) :
    job.progress.elapsed_seconds;
  return `${Math.floor(elapsed / 60)} мин ${elapsed % 60} сек`;
}
function renderResearchProgress(view, job) {
  const p = job.progress;
  const status = activeStatuses.includes(job.status);
  add(view, "p", `Отель ${p.hotel_index} из ${p.hotel_total} · ${p.hotel_name} · ${p.stage}${
    p.waiting && status ? " · ожидание сетевого ответа" : ""}`);
  add(view, "p", `Страницы: ${p.pages} · найдено: ${p.discovered} · попытки: ${p.attempted} · скачано: ${p.downloaded} · подходит: ${p.matched} · отсеяно: ${p.filtered}`);
  const last = p.last_success ? new Date(p.last_success).toLocaleTimeString("ru") : "—";
  const metrics = add(view, "p", `Ошибки: ${p.errors} · повторы: ${p.retries} · из кэша: ${p.cache_hits} · прошло `);
  const timer = add(metrics, "span", progressDuration(job));
  timer.id = "research-elapsed";
  timer.dataset.job = job.id;
  metrics.append(` · последняя успешная операция: ${last}`);
}
function partnerCell(row, url) {
  const cell = add(row, "td", "");
  if (!url || !/^https?:\/\//i.test(url)) {
    cell.textContent = "—";
    return;
  }
  cell.className = "partner-cell";
  const link = add(cell, "a", "Открыть");
  link.href = url;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  const copy = add(cell, "button", "Копировать");
  copy.onclick = safe(async () => { await navigator.clipboard.writeText(url); show("Адрес скопирован"); });
}
function renderPartners(view, rows) {
  const wrap = add(view, "div", "");
  wrap.className = "table-wrap";
  const table = add(wrap, "table", ""), header = add(table, "tr", "");
  ["Запись", "Отель / направление", "Город вылета", "Статус", "Исходная ссылка", "Партнёрская ссылка"]
    .forEach(value => add(header, "th", value));
  for (const row of rows) {
    const tr = add(table, "tr", "");
    [row.key, row.hotel || row.country || "—", row.city || "—", row.status].forEach(value => add(tr, "td", value));
    partnerCell(tr, row.source_url);
    partnerCell(tr, row.partner_url);
  }
}
async function start(kind, data) {
  const result=await api(`/api/jobs/${kind}`,data);
  selected=result.id; closeReviews(); tab("jobs"); show("Задание запущено"); await refreshJobs();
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
  const view=$(`${kind}-preview`);
  view.hidden=true;
  const preview=await api(`/api/preview/${kind}`,inputs[kind]());
  view.hidden=false;
  view.textContent=kind==="search"?`Запросов: ${preview.count}\n${preview.rows.join("\n")}`:
    kind==="hotel"?`Запросов: ${preview.count}\nПовторы городов: ${preview.duplicates}\n${preview.hotels.map(h=>`${h.slug} · ${h.country} · ${h.dates} · ночей: ${h.nights} · взрослых: ${h.adults}\n${h.url}\nВылет: ${preview.cities.join(", ")}`).join("\n\n")}`:formatResearchPreview(preview);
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
const secondsPerUnit = key => key.endsWith("_ttl") ? 3600 : 1;
$("settings-form").onsubmit=safe(async()=>{
  const network = Object.fromEntries(networkKeys.map(key => [key, Number($(key).value) * secondsPerUnit(key)]));
  for (const key of ["hotel_ttl", "review_ttl"]) network[key] = Math.round(network[key]);
  await save({headless:$("headless").checked,network});show("Настройки сохранены");
});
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
  rating_min:$("analysis-min").value,rating_max:$("analysis-max").value,category:$("analysis-category").value,months:selectedMonths("analysis-months"),
  include_unknown_dates:$("analysis-unknown-dates").checked,include_unknown_ratings:$("analysis-unknown-ratings").checked,
  hotel_ids:Array.from($("stats-hotels").selectedOptions,o=>o.value),groups:$("analysis-words").value.split("\n").map(split).filter(x=>x.length),
  match_all:$("analysis-all").checked,include_comments:$("analysis-comments").checked,fragments:$("analysis-fragments").checked,statistics_only:$("analysis-only").checked}));
safe(async()=>{
  const response=await api("/api/settings");settings=response.settings;
  applySearch(settings.search); $("hotel-urls").value=settings.hotel.urls;$("hotel-cities").value=settings.hotel.cities;
  $("headless").checked=settings.headless;
  for(const key of networkKeys) $(key).value=settings.network[key] / secondsPerUnit(key);
  setMonths("research-months", settings.research?.months);
  for (const key of ["include_unknown_dates", "include_unknown_ratings"]) {
    $("research-form").elements[key].checked = Boolean(settings.research?.[key] ?? settings.research?.include_unknown);
  }
  for(const [key,value] of Object.entries(settings.research||{})) {const node=$("research-form").elements.namedItem(key);if(node) {if(node.type==="checkbox")node.checked=!!value;else node.value=value;}}
  putOptions($("profile-list"),Object.keys(settings.profiles).map(x=>[x,x]));
  $("result-dir").textContent=`Результаты: ${response.results_path}`;
  $("auth-status").textContent=response.travelpayouts?"Источник настроек Travelpayouts обнаружен. Состояние входа проверяется при запуске.":"Настройте вход Travelpayouts по инструкции в README.";
  await refreshJobs();
  window.setInterval(()=>refreshJobs().catch(()=>{}),2200);
})();
