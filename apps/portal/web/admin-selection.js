import { acknowledgement, canRestart, canUpdateRestart, prepareRestart } from "./restarts.js";
import { esc } from "./escape.js";

const actions = {
  update: {batch:"update",verb:"Update & Restart",eligible:canUpdateRestart,
    detail:"Apply each reviewed profile. Running sandboxes restart once. Suspended sandboxes stay suspended. Matching owner schedules are replaced."},
  restart: {batch:"restart",verb:"Restart", detail:"Running sandboxes restart one at a time with the current configuration. Terminals disconnect and apps may need restarting. Pending updates are retained. Overlapping schedules require a new review.",eligible:canRestart},
  suspend: {batch:"suspend",verb:"Suspend", detail:"Running processes stop. Workspace storage is retained. Owner schedules will need review.",
    eligible:canRestart},
  resume: {batch:"resume",verb:"Resume",detail:"Start suspended sandboxes with their saved configuration. Owner schedules will need review.",
    eligible:s => s.state === "Suspended" && !s.disabled && !s.operation && !s.configuration_drift},
  disable: {verb:"Disable", detail:"Stops processes and blocks startup.",
    eligible:s => !s.admin_control?.disabled,
    update:{disabled:true,reason:"Access disabled by an administrator"}},
  enable: {verb:"Re-enable", detail:"Clears the sandbox restriction. Suspended sandboxes stay suspended. Other restrictions still apply.",
    eligible:s => s.admin_control?.disabled,
    update:{disabled:false,reason:""}},
};

function problem(original, row) {
  if (!row || row.missing) return "Missing";
  if (!row.uid || !row.resource_version || ["Unknown","Deleting","Deleted"].includes(row.state)) return "Unavailable";
  if (["uid","owner","namespace","resource_version"].some(k => row[k] !== original[k])) return "Changed";
  if (row.operation) return "Operation in progress";
  return "";
}

export function selection({api, refresh, byId, error, redraw}) {
  const selected = new Map();
  const dialog = byId("selection-dialog");
  let generation = 0, pending = false, page = [];
  function update(rows = page) {
    page = rows;
    const visible = rows.filter(s => selected.has(s.id)).length;
    const off = selected.size - visible;
    byId("selection-count").textContent = selected.size + " selected" + (off ? " · " + off + " off this page" : "");
    byId("selection-count").parentNode.hidden = !selected.size;
    const box = byId("select-page");
    if (box) {
      box.checked = !!visible && visible === page.length;
      box.indeterminate = visible > 0 && visible < page.length;
    }
  }
  function toggle(rows, on) {
    const extra = rows.filter(s => !selected.has(s.id));
    if (on && selected.size + extra.length > 50) error(new Error("Select up to 50 sandboxes. No rows were added."));
    else if (on) for (const s of extra) selected.set(s.id,s);
    else for (const s of rows) selected.delete(s.id);
    redraw();
  }
  byId("sandboxes").addEventListener("change", ({target}) => {
    if (target.id === "select-page") toggle(page,target.checked);
    if (target.dataset.selectSandbox) toggle(page.filter(s => s.id === target.dataset.selectSandbox),target.checked);
  });
  function clear() {
    generation++;
    selected.clear();
    dialog.close();
    dialog.querySelector("section").replaceChildren();
    update([]);
  }
  byId("clear-selected").onclick = () => { clear(); redraw(); };
  byId("review-selected").onclick = () => review();
  const menu = byId("bulk-menu"), trigger = byId("bulk-trigger");
  menu.ontoggle = () => {
    if (!menu.matches(":popover-open")) return;
    const rect = trigger.getBoundingClientRect();
    menu.style.left = Math.max(8,rect.right-menu.offsetWidth)+"px";
    menu.style.top = Math.max(8,Math.min(innerHeight-menu.offsetHeight-8,rect.bottom+5))+"px";
    for (const [key,action] of Object.entries(actions)) {
      const count = [...selected.values()].filter(action.eligible).length;
      const button = byId(key+"-selected");
      button.textContent = action.verb+" ("+count+")";
      button.disabled = !count;
    }
  };
  for (const key of Object.keys(actions)) byId(key + "-selected").onclick = () => {
    menu.hidePopover();
    review(actions[key]);
  };
  dialog.oncancel = e => { if (pending) e.preventDefault(); };

  async function review(action) {
    if (pending || !selected.size) return;
    const session = ++generation;
    const ids = [...selected.keys()];
    const body = dialog.querySelector("section");
    const close = dialog.querySelector("[data-close-dialog]");
    close.disabled = false;
    byId("selection-title").textContent = action ? action.verb + " selected sandboxes" : "Review selection";
    body.textContent = "Checking selected sandboxes…";
    if (!dialog.open) dialog.showModal();
    try {
      const result = await api("/admin/sandboxes/selection","POST",{ids});
      if (session !== generation || !dialog.open) return;
      const rows = new Map(result.sandboxes.map(row => [row.portal_id,row]));
      const entries = ids.map(id => {
        const original = selected.get(id), row = rows.get(id);
        const reason = problem(original,row);
        return {id,original,row,reason,eligible:!reason && (!action || action.eligible(row))};
      });
      const blocked = entries.some(e=>e.reason);
      const candidates = entries.filter(e=>e.eligible).map(e=>e.row);
      if (action === actions.update) candidates.sort((a,b)=>Number(b.state==="Running")-Number(a.state==="Running"));
      const preflight = action?.batch && !blocked && candidates.length
        ? await prepareRestart(api,candidates,true,action.batch) : null;
      if (session !== generation || !dialog.open) return;
      const targets = candidates.filter(row=>!preflight?.skipped[row.portal_id]);
      const restart = targets.length ? preflight : null;
      const partial = result.terminal_activity?.coverage !== "complete";
      let active = 0, exposed = 0, scheduled = 0;
      const items = entries.map(({id,original,row,reason,eligible}) => {
        const skip = preflight?.skipped[row?.portal_id];
        const included = eligible && !skip;
        let effect = action?.verb || "Selected";
        if (action === actions.update) effect = row?.state === "Suspended" ? "Update · stay suspended" : "Update & Restart";
        const plan = row?.scheduled_update;
        const valid = ["scheduled","pending"].includes(plan?.status);
        const ports = row?.exposed_ports?.length || 0;
        const count = row?.active_terminals;
        const terminals = partial ? (count ? "≥"+count : "Unknown") : count ?? "—";
        if (included) {
          if (valid) scheduled++;
          if (row.active_terminals) active++;
          if (ports) exposed++;
        }
        return `<tr><td>${esc(original.title)}</td><td>${esc(original.owner)}</td><td>${esc(row?.state || "—")}</td>
          <td>${esc(terminals)}</td><td>${reason === "Missing" ? "—" : ports}</td>
          <td>${valid ? esc(new Date(plan.scheduled_for).toLocaleString()) : "—"}</td>
          <td class="${reason ? "attention" : ""}">${esc(reason || (included ? effect : skip ? "Skip · "+skip : "Skip"))}</td>
          <td><button class="secondary" data-remove="${esc(id)}" aria-label="Deselect ${esc(original.title)}">×</button></td></tr>`;
      });
      const replacements = restart?.updates.filter(u=>u.replacement).length;
      body.innerHTML = `<p>${action?.detail || "Removing a row here only clears its selection."}</p>
        <p>${targets.length} eligible · ${partial ? "at least " : ""}${active} with active terminals · ${exposed} with exposed ports · ${scheduled} owner scheduled</p>
        ${replacements ? `<p class="attention">${replacements} workspace${replacements===1?"":"s"} will be retained. Files outside the workspace may be lost and startup tasks may repeat.</p>` : ""}
        ${restart?.updates.length ? `<details><summary>Review changes</summary>${restart.updates.map((u,i)=>`<p><b>${esc(targets[i].title)}</b> · ${esc(u.summary.join(" · "))}</p>`).join("")}</details>` : ""}
        ${partial ? '<p class="attention">Terminal counts may be incomplete.</p>' : ""}
        ${action ? "<p>Consider posting a global maintenance message before proceeding.</p>" : ""}
        <div class="review-list"><table><thead><tr>${["Sandbox","Owner","Status","Terminals","Ports","Owner scheduled","Action",""].map(h => "<th>"+h+"</th>").join("")}</tr></thead>
        <tbody>${items.join("")}</tbody></table></div>
        ${blocked ? '<p class="attention">Remove unavailable or changed entries and reselect them after checking their current state.</p>' : ""}
        ${restart ? `<p>First sandbox · <b>${esc(targets[0].title)}</b> · Start remaining by ${esc(restart.deadline)}. Pause on failure.</p>${acknowledgement()}` : ""}
        <div class="dialog-actions"><button class="secondary" data-dismiss>${action ? "Cancel" : "Close"}</button>
          ${action ? `<button data-apply class="${action === actions.enable ? "" : "secondary attention"}" ${blocked || !targets.length || restart ? "disabled" : ""}>${esc(action.verb)} ${targets.length}</button>` : ""}</div>`;
      body.querySelector("[data-dismiss]").onclick = () => dialog.close();
      for (const remove of body.querySelectorAll("[data-remove]")) remove.onclick = () => {
        selected.delete(remove.dataset.remove);
        redraw();
        if (selected.size) review(action); else dialog.close();
      };
      if (restart) body.querySelector("[data-owners]").onchange = e => {
        body.querySelector("[data-apply]").disabled = !e.target.checked;
      };
      if (action) body.querySelector("[data-apply]").onclick = async () => {
        pending = true;
        close.disabled = true;
        let done = 0;
        try {
          if (restart) {
            body.textContent = "Submitting reviewed action…";
            await restart.submit();
            if (session !== generation) return;
            for (const row of targets) selected.delete(row.portal_id);
            dialog.close();
            return;
          }
          for (const row of targets) {
            if (session !== generation) return;
            body.textContent = action.verb + " · " + (done+1) + " of " + targets.length;
            const params = new URLSearchParams({uid:row.uid,namespace:row.namespace});
            await api("/admin/sandboxes/"+encodeURIComponent(row.portal_id)+"/control?"+params,
              "PUT",{resource_version:row.resource_version,...action.update});
            if (session !== generation) return;
            selected.delete(row.portal_id);
            done++;
          }
          dialog.close();
        } catch (e) {
          body.textContent = restart ? "Check action progress before retrying. " + e.message : done + " completed. Stopped before continuing. Review remaining selections. " + e.message;
        } finally {
          close.disabled = pending = false;
          if (session === generation) { redraw(); await refresh(); }
        }
      };
    } catch (e) {
      if (session === generation) body.textContent = "Cannot review selection. " + e.message;
    }
  }
  return {clear,update,has:id => selected.has(id)};
}
