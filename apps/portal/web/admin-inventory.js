import { esc } from "./escape.js";
import { access, number, when } from "./activity-view.js";
import { selection } from "./admin-selection.js";
import { scheduleLabel } from "./sandbox-update.js";

const columns = {owner:"Owner / namespace",status:"Status",ports:"Ports & MCP",update:"Update",
  profile:"Profile",resources:"CPU / RAM / disk",created:"Created",last:"Last interaction",
  terminal:"Last terminal",mcp:"Last MCP call",opens:"Terminals · 24h",calls:"MCP calls · 24h",traffic:"Requests · 24h"};
const defaults = ["owner","status","ports","update","last","traffic"];
const sorts = {created:"Created",name:"Sandbox",owner:"Owner",profile:"Profile",ports:"Port count",
  update:"Update",last:"Last interaction",terminal:"Last terminal",mcp:"Last MCP call",
  opens:"Terminals · 24h",calls:"MCP calls · 24h",traffic:"App requests · 24h"};
const options = choices => Object.entries(choices).map(([v,t]) => `<option value="${esc(v)}">${esc(t)}</option>`).join("");
const limits = [5,10,25,50];

export function inventory({byId,api,refresh,error,navigation,details}) {
  const root = byId("sandboxes");
  const field = name => byId(name === "q" ? "admin-filter" : "fleet-" + name);
  let rows = [], visible = defaults, storageKey, page, fleet, timer, editing = false;
  const previous = new Map();
  const selected = selection({api,refresh,byId,error,redraw});
  const params = () => {
    const input = new URLSearchParams(location.search);
    const out = new URLSearchParams();
    for (const [name,n] of [["q",256],["profile",128],["after",2048],["limit",2]]) {
      const value = input.get(name);
      if (value) out.set(name,value.slice(0,n));
    }
    for (const [name,allowed] of [["ports",Object.keys(access)],["sort",Object.keys(sorts)],["direction",["asc","desc"]]]) {
      if (allowed.includes(input.get(name))) out.set(name,input.get(name));
    }
    for (const value of ["scheduled","available"]) {
      if (input.getAll("update").includes(value)) out.append("update",value);
    }
    if (!limits.includes(Number(out.get("limit")))) out.set("limit","25");
    return out;
  };
  const query = () => "/admin/sandboxes?" + params();
  const direction = () => params().get("direction") || "desc";
  const sort = () => params().get("sort") || "created";
  const arrow = () => direction() === "asc" ? "↑" : "↓";
  field("ports").innerHTML = options({"":"All",...access});
  field("sort").innerHTML = options(sorts);

  function restore(ready) {
    const p = params();
    for (const key of ["q","profile","ports"]) field(key).value = p.get(key) || "";
    for (const key of ["available","scheduled"]) field(key).checked = p.getAll("update").includes(key);
    field("sort").value = sort();
    field("direction").textContent = arrow();
    field("direction").ariaLabel = direction() === "asc" ? "Ascending, switch to descending" : "Descending, switch to ascending";
    clearTimeout(timer);
    if (ready) timer = setTimeout(refresh, document.activeElement === field("q") ? 250 : 0);
  }
  function change(key,value,mode) {
    const p = params();
    p.delete("after");
    p.delete(key);
    if (key === "update") {
      for (const v of ["scheduled","available"]) if (field(v).checked) p.append(key,v);
    } else if (value) p.set(key,value);
    if (key === "sort") p.set("direction",["name","profile","owner"].includes(value) ? "asc" : "desc");
    navigation.inventory(p,mode);
  }
  field("q").oninput = e => { change("q",e.target.value,editing ? "replace" : "push"); editing = true; };
  field("q").onblur = () => { editing = false; };
  for (const key of ["profile","ports","sort"]) field(key).onchange = e => change(key,e.target.value);
  for (const key of ["scheduled","available"]) field(key).onchange = () => change("update");
  field("direction").onclick = () => change("direction",direction() === "desc" ? "asc" : "desc");
  field("reset").onclick = () => navigation.inventory(new URLSearchParams());
  const chooser = byId("column-options");
  function choices() {
    chooser.innerHTML = Object.entries(columns).map(([key,title]) =>
      `<label class="check-label"><input type="checkbox" value="${key}" ${visible.includes(key) ? "checked" : ""}>${title}</label>`
    ).join("") + '<button class="secondary">Restore defaults</button>';
    chooser.querySelector("button").onclick = () => { visible = defaults; choices(); save(); };
  }
  function save() {
    try { localStorage.setItem(storageKey,JSON.stringify(visible)); } catch {}
    redraw();
  }
  chooser.onchange = () => {
    visible = [...chooser.querySelectorAll("input:checked")].map(el => el.value);
    save();
  };
  chooser.ontoggle = () => {
    const rect = field("columns").getBoundingClientRect();
    chooser.style.left = Math.max(8,rect.right-chooser.offsetWidth) + "px";
    chooser.style.top = Math.max(8,Math.min(innerHeight-chooser.offsetHeight-8,rect.bottom+4)) + "px";
  };
  root.addEventListener("change", e => {
    if (e.target.id === "page-limit") change("limit",e.target.value);
  });
  root.addEventListener("click", e => {
    const button = e.target.closest("button");
    if (!button) return;
    const {order, turn} = button.dataset;
    if (order) {
      if (order === sort()) field("direction").click();
      else change("sort",order);
    }
    if (turn) {
      const cursor = params().get("after") || "";
      if (turn === "next") {
        previous.set(page.next_after,cursor);
        if (previous.size > 200) previous.delete(previous.keys().next().value);
        change("after",page.next_after);
      } else change("after",previous.get(cursor));
    }
  });

  function metric(s,key) {
    const a = s.activity;
    const event = a?.[key];
    const count = ["opens","calls","traffic"].includes(key);
    if (!s.can_view_activity) return "—";
    const text = count ? number(key === "traffic" ? a?.requests : event) : when(event);
    const detail = count ? (key === "traffic" && a?.errors ? number(a.errors)+" app 5xx" : "") :
      (event ? event.actor + (key === "last" ? (event.channel === "mcp" ? " · MCP" : " · Terminal") : "") : "");
    return `<button class="usage-link" data-action="activity" data-id="${esc(s.id)}" data-namespace="${esc(s.namespace)}"
      aria-label="${columns[key]} for ${esc(s.title)}">${a ? text : "Unavailable"}${a?.partial ? '<small class="attention">Partial</small>' : ""}${detail ? `<small class="fleet-text" title="${esc(detail)}">${esc(detail)}</small>` : ""}</button>`;
  }
  function row(s) {
    const cells = details(s);
    const a = s.allocation;
    const schedule = scheduleLabel(s.scheduled_update);
    const scheduled = s.scheduled_update?.status === "scheduled";
    const label = scheduled ? "Update Scheduled" : schedule || "Update available";
    const date = scheduled ? new Date(s.scheduled_update.scheduled_for).toLocaleString(undefined,
      {month:"short",day:"numeric",hour:"numeric",minute:"2-digit"}) : "";
    cells.update = schedule || s.profile_update ? `<span class="fleet-update" title="${esc(schedule || label)}">${esc(label)}</span>${date ? `<small class="fleet-date">${esc(date)}</small>` : ""}` : "—";
    cells.resources = a ? `${number(a.cpu_limit_millicores/1000)} cores · ${number(a.memory_limit_mib/1024)} GiB · ${number(a.workspace_gib)} GiB` : "—";
    cells.created = s.created_at ? esc(new Date(s.created_at).toLocaleDateString()) : "—";
    cells.profile = esc(s.profile?.title || "—");
    return `<tr data-sandbox="${esc(s.namespace+"/"+s.id)}"><td><input type="checkbox" data-select-sandbox="${esc(s.id)}"
      aria-label="Select ${esc(s.title)}" ${selected.has(s.id) ? "checked" : ""}></td>
      <td>${cells.name}</td>${visible.map(k => `<td data-label="${columns[k]}">${cells[k] ?? metric(s,k)}</td>`).join("")}
      <td>${cells.actions}</td></tr>`;
  }
  function heading(key,title) {
    const active = sort() === key;
    return `<th ${active ? 'aria-sort="'+(direction()==="asc"?"ascending":"descending")+'"' : ""}>${sorts[key] ?
      `<button data-order="${key}">${title} <span aria-hidden="true">${active ? arrow() : "↕"}</span></button>` : title}</th>`;
  }
  function redraw() {
    const left = root.querySelector(".admin-inventory")?.scrollLeft || 0;
    const opened = new Set([...root.querySelectorAll(".runtime-error[open]")].map(e => e.dataset.errorKey));
    const p = params();
    const focus = root.contains(document.activeElement) ? document.activeElement : null;
    const key = focus?.closest("tr")?.dataset.sandbox;
    root.innerHTML = `<div class="admin-inventory" data-access="${esc(p.get("ports"))}"><table><thead><tr>
      <th><input type="checkbox" id="select-page" aria-label="Select this page only" ${rows.length ? "" : "disabled"}></th>
      ${heading("name","Sandbox")}${visible.map(k=>heading(k,k === "owner" ? "Owner" : columns[k])).join("")}<th>Actions</th></tr></thead>
      <tbody>${rows.map(row).join("")}</tbody></table>${rows.length ? "" : '<p class="hint">No matching sandboxes on this page.</p>'}</div>
      <div class="fleet-pagination"><label>Rows per page<select id="page-limit">${limits.map(n=>`<option ${n===Number(p.get("limit"))?"selected":""}>${n}</option>`).join("")}</select></label>
      <button class="secondary" data-turn="previous" ${p.has("after")?"":"disabled"}>${p.has("after") && !previous.has(p.get("after"))?"First page":"Previous"}</button>
      <button class="secondary" data-turn="next" ${page?.next_after?"":"disabled"}>Next</button></div>`;
    root.querySelector(".admin-inventory").scrollLeft = left;
    for (const detail of root.querySelectorAll(".runtime-error")) detail.open = opened.has(detail.dataset.errorKey);
    selected.update(rows);
    if (focus) {
      const controls = root.querySelectorAll("button,input,select");
      [...controls].find(el => el.closest("tr")?.dataset.sandbox === key &&
        (focus.id ? el.id === focus.id : JSON.stringify(el.dataset) === JSON.stringify(focus.dataset)))?.focus({preventScroll:true});
    }
  }
  function render(data) {
    const scope = "sandbox-columns:" + location.pathname + ":" + data.user_id;
    if (scope !== storageKey) {
      storageKey = scope;
      visible = defaults;
      try {
        const saved = JSON.parse(localStorage.getItem(scope));
        if (Array.isArray(saved)) visible = Object.keys(columns).filter(k=>saved.includes(k));
      } catch {}
      choices();
    }
    const profiles = Object.fromEntries((data.profiles || []).map(p => [p.id,p.title]));
    const profile = params().get("profile");
    if (profile && !Object.hasOwn(profiles,profile)) profiles[profile] = profile;
    const markup = options({"":"All profiles",...profiles});
    if (field("profile").innerHTML !== markup) field("profile").innerHTML = markup;
    field("profile").value = profile || "";
    ({page, fleet, sandboxes:rows} = data);
    field("count").textContent = `${number(page?.matching ?? rows.length)} matching · ${number(fleet?.total ?? rows.length)} total · ${number(fleet?.link_ports)} link ports`;
    redraw();
  }
  function firstPage() { change("after","","replace"); }
  return {query,restore,render,firstPage,clear() {
    clearTimeout(timer);
    rows = [];
    selected.clear();
    previous.clear();
    storageKey = null;
    chooser.hidePopover();
  }};
}
