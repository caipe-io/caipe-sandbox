import { esc } from "./escape.js";

import { jsonDiffBlock } from "./json-view.js";
import { updateSummary } from "./sandbox-update.js";

const labels = {restart:"Restart",update:"Update & Restart",suspend:"Suspend",resume:"Resume"};
const impact = "Terminals disconnect and running processes stop. Apps may need restarting. The workspace and current configuration are retained.";
export const canRestart = row => row.state === "Running" && !row.operation && !row.disabled &&
  !row.configuration_drift && row.capabilities?.suspend !== false;

export const canUpdateRestart = row => row.profile_update && !row.operation && !row.disabled &&
  !row.configuration_drift && (row.state === "Suspended" || canRestart(row));

// Keep the exact review and request ID on a retry after a lost response.
export async function prepareRestart(api, rows, admin, action="restart") {
  const candidates = rows.map(r => ({id:r.portal_id, uid:r.uid, revision:Number(r.resource_version)}));
  const query = admin ? "?admin=true" : "";
  const {proofs,deadline,active_terminals,updates=[],skipped={}} =
    await api("/restarts/review"+query,"POST",{targets:candidates,action});
  const targets = candidates.filter(t=>!skipped[t.id]);
  const body = {targets,action,proofs,deadline,request_id:crypto.randomUUID()};
  return {
    skipped, updates, active:active_terminals, deadline:new Date(deadline*1000).toLocaleTimeString(),
    submit:() => api("/restarts"+query,"POST",body),
  };
}

export function acknowledgement() {
  return '<label class="check-label"><input type="checkbox" data-owners> I’ve coordinated this action with the affected owners</label>';
}

function updateImpact(update, running) {
  const {changes,image} = update;
  const items = updateSummary({...changes,image_update:image});
  return `<ul>${items.map(item=>"<li>"+esc(item)+"</li>").join("")}</ul>
    <details class="restart-diff"><summary>Compact diff</summary>${jsonDiffBlock(changes.current, changes.latest, {
      beforeLabel:"Current sandbox", afterLabel:"Latest profile", compact:true,
      emptyMessage:"No changes to profile-managed configuration.",
    })}</details>
    <p>${running ? "The sandbox will restart. Terminals disconnect and apps may need restarting." :
    "The sandbox will stay suspended."}</p>
    ${image ? '<p class="attention">Save work in the workspace. Other files may be lost and startup tasks may repeat.</p>' : ""}`;
}

export async function restartDialog(dialog, row, admin, api, refresh, action="restart") {
  const updating = action === "update";
  const body = dialog.querySelector("section");
  const close = dialog.querySelector("[data-close-dialog]");
  dialog.querySelector("h2").textContent = labels[action]+" "+row.title+"?";
  dialog.classList.add("single-restart");
  const pending = document.createElement("p");
  pending.textContent = "Checking the sandbox and workspace…";
  body.replaceChildren(pending);
  dialog.addEventListener("close",()=>dialog.classList.remove("single-restart"),{once:true});
  dialog.showModal();
  let restart;
  try {
    restart = await prepareRestart(api,[row],admin,action);
    if (restart.skipped[row.portal_id]) {
      pending.textContent = restart.skipped[row.portal_id];
      return;
    }
  } catch (e) {
    pending.textContent = e.message;
    return;
  }
  if (!dialog.open || !body.contains(pending)) return;
  const plan = row.scheduled_update;
  const scheduled = ["scheduled","pending"].includes(plan?.status);
  body.innerHTML = `${updating ? updateImpact(restart.updates[0], row.state==="Running") : "<p>"+impact+"</p>"}
    <p><b>${esc(row.owner)}</b> · ${restart.active == null ? "Terminal count unavailable" : restart.active + (restart.active===1 ? " active terminal" : " active terminals")} · ${row.exposed_ports?.length || 0} exposed port${row.exposed_ports?.length===1 ? "" : "s"}</p>
    ${updating && plan ? '<p class="attention">This replaces the matching owner schedule for '+esc(new Date(plan.scheduled_for).toLocaleString())+'.</p>' : ''}
    ${!updating && (row.profile_update || scheduled) ? '<p class="attention">Pending updates won’t be applied.' +
      (scheduled ? ' Update scheduled for '+esc(new Date(plan.scheduled_for).toLocaleString())+'. An overlap requires a new review.' : '')+'</p>' : ''}
    ${admin ? acknowledgement() : ""}
    <p role="alert" hidden></p>
    <div class="dialog-actions"><button class="secondary" data-dismiss>Cancel</button>
    <button class="secondary attention" data-apply ${admin ? "disabled" : ""}>${esc(labels[action])}</button></div>`;
  const apply = body.querySelector("[data-apply]"), cancel = body.querySelector("[data-dismiss]");
  const consent = body.querySelector("[data-owners]");
  if (consent) consent.onchange = () => { apply.disabled = !consent.checked; };
  cancel.onclick = () => dialog.close();
  apply.onclick = async () => {
    close.disabled = cancel.disabled = apply.disabled = true;
    if (consent) consent.disabled = true;
    const prevent = e => e.preventDefault();
    dialog.addEventListener("cancel",prevent);
    try {
      await restart.submit();
      dialog.close();
      await refresh();
    } catch (e) {
      const alert = body.querySelector("[role=alert]");
      alert.hidden = false;
      alert.textContent = e.message;
      apply.disabled = !!e.status;
      if (consent) consent.disabled = !!e.status;
    } finally {
      dialog.removeEventListener("cancel",prevent);
      cancel.disabled = close.disabled = false;
    }
  };
}

function outcome(target) {
  const power = target.phase === "completed" && target.final ? " · "+target.final : "";
  const check = target.image_verification;
  return esc(target.title+" · "+target.phase+power+(check === "pending" ? " · image check on resume" :
    check === "verified" ? " · image verified" : ""));
}

export function restartProgress(root, batches, api, refresh, error) {
  const batch = batches?.[0];
  root.hidden = !batch;
  if (!batch) { delete root.dataset.state; return root.replaceChildren(); }
  const targets = batch.targets;
  const done = targets.filter(t => t.phase === "completed").length;
  const running = ["running","stopping"].includes(batch.state);
  const expanded = root.querySelector("details[open]") && root.dataset.id === batch.id;
  const markup = `<details><summary>${esc(labels[batch.action] || "Restart")} · ${done} of ${targets.length} completed · ${esc(batch.state)}</summary>
    <p>${esc(batch.actor)} · ${esc(new Date(batch.created*1000).toLocaleString())}</p>
    <div class="review-list">${targets.map(t=>`<div>${outcome(t)}</div>`).join("")}</div></details>
    ${running && targets.some(t=>t.phase==="queued") ? '<button class="secondary attention">Stop remaining</button>' : ""}`;
  if (root.dataset.id === batch.id && root.dataset.state === markup) return;
  root.dataset.id = batch.id;
  root.dataset.state = markup;
  root.innerHTML = markup;
  root.querySelector("details").open = !!expanded;
  const cancel = root.querySelector("button");
  if (cancel) cancel.onclick = async () => {
    cancel.disabled = true;
    try {
      await api("/admin/restarts/"+encodeURIComponent(batch.id)+"/cancel","POST");
      await refresh();
    } catch(e) { error(e); cancel.disabled = false; }
  };
}
