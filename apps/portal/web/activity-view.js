import { icon } from "./icons.js";
import { terminalCount } from "./terminal-activity.js";
import { esc } from "./escape.js";

export const access = {link:"Anyone with link", private:"Only user (authenticated)", people:"Specific users (authenticated)"};
export const number = value => Number.isFinite(value) ? value.toLocaleString() : "—";

export function when(event) {
  if (!event) return "—";
  const date = new Date(event.at * 1000);
  const minutes = Math.max(0, Math.floor((Date.now() - date) / 60000));
  const ago = minutes < 1 ? "Just now" : minutes < 60 ? minutes + "m ago" :
    minutes < 1440 ? Math.floor(minutes / 60) + "h ago" : date.toLocaleDateString();
  return `<time title="${esc(date.toLocaleString())}">${esc(ago)}</time>`;
}

export function activityView(data) {
  const {last, terminal, mcp, ports} = data;
  const stat = (name, count, detail) => `<div><span><b>${number(count)}</b> ${name}</span><small>${detail}</small></div>`;
  const recent = (title, event) => `<div class="recent-event"><span>${title}</span><strong>${esc(event?.actor || "—")}</strong>
    <span>${event ? esc(new Date(event.at*1000).toLocaleString(undefined,{dateStyle:"medium",timeStyle:"short"})) : "No recorded activity"}</span></div>`;
  const traffic = ports.map(p => `<tr><td>:${esc(p.port)}</td><td>${access[p.mode] || "—"}</td>
    <td>${number(p.requests)}</td><td class="${p.errors ? "attention" : ""}">${number(p.errors)}</td></tr>`).join("");
  return `<div class="last-event">Last interaction<strong>${last ? esc(last.actor) + " · " + (last.channel === "mcp" ? "MCP" : "Terminal") : "No recorded activity"}</strong>${when(last)}</div>
    ${data.partial ? '<p class="attention">Some activity could not be recorded. Counts may be incomplete.</p>' : ""}
    <h3>${icon("activity")}Activity <span>Last 24 hours</span></h3>
    <div class="usage-stats">
      ${stat(data.opens === 1 ? "terminal opened" : "terminals opened",data.opens,terminalCount(data.active_terminals,data.terminal_coverage))}
      ${stat(data.calls === 1 ? "MCP call" : "MCP calls",data.calls,data.mcp_enabled ? "MCP enabled" : "MCP disabled")}
      ${stat(data.requests === 1 ? "app request" : "app requests",data.requests,`<span class="${data.errors ? "attention" : ""}">${number(data.errors)} app 5xx</span>`)}
    </div>
    <h3>${icon("clock")}Recent interactions</h3>${recent("Last terminal opened",terminal)}${recent("Last MCP call",mcp)}
    <p>Last interaction includes successful terminal connections and MCP calls. App visits count separately.</p>
    <h3>${icon("globe")}App traffic <span>Last 24 hours</span></h3>
    ${traffic ? `<div class="usage-table"><table><thead><tr><th>Port</th><th>Sharing</th><th>Requests</th><th>App 5xx</th></tr></thead><tbody>${traffic}</tbody></table></div>
      <p>HTTP requests include assets. App 5xx counts errors returned by the app.</p>` : "<p>No exposed ports.</p>"}
    <p>Approximate counts as of ${esc(new Date(data.observed_at*1000).toLocaleTimeString())} · Current exposures only</p>`;
}

export async function showActivity(dialog, row, api) {
  dialog.querySelector(".hint").textContent = [row.title,row.native_id,row.owner].filter(Boolean).join(" · ");
  const target = document.createElement("section");
  dialog.querySelector("section").replaceWith(target);
  target.textContent = "Loading activity…";
  dialog.showModal();
  try {
    target.innerHTML = activityView(await api("/sandboxes/" + encodeURIComponent(row.id) + "/activity"));
  } catch (err) {
    target.textContent = "Activity unavailable. " + err.message;
  }
}
