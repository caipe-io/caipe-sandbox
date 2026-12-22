import { jsonDiffBlock } from "./json-view.js";

function changedFields(before, after, path = []) {
  if (before === after) return [];
  if (!before || !after || typeof before !== "object" || typeof after !== "object") return [path];
  if (Array.isArray(before) !== Array.isArray(after)) return [path];
  // A list insertion or deletion shifts indexes. Count that as one list edit.
  if (Array.isArray(before) && before.length !== after.length) return [path];
  return [...new Set([...Object.keys(before), ...Object.keys(after)])]
    .flatMap(key => changedFields(before[key], after[key], [...path, key]));
}

export function updateSummary(changes) {
  const fields = changes.latest ? changedFields(changes.current, changes.latest) : [];
  const items = [];
  let image = !!changes.image_update;
  let other = 0;
  for (const path of fields) {
    if (path[0] === "integrations" && path.at(-1) === "image") image = true;
    else if (changes.live_update === "openshell" && path[0] === "integrations"
        && path[1] === "openShell" && path[3] === "policy") continue;
    else other++;
  }
  if (image) items.push("Container image update");
  if (changes.live_update === "openshell") items.push("Network access rules changed");
  if (changes.defaults_changed) items.push("Default resources updated · Your current allocation stays the same");
  if (changes.policy_changed) items.push("Admin limits or editable fields changed");
  if (other) items.push(`${other} ${items.length ? "other " : ""}${other === 1 ? "field" : "fields"} changed`);
  if (!items.length) items.push(changes.latest ? "Profile revision changed" : "Profile changes require review");
  return items;
}

export function updateBlocker(data, row) {
  const changes = data.profile_changes;
  const reason = changes.image_update ? changes.update_blocked : changes.blocked;
  if (reason) return reason;
  if (row?.operation) return "Wait for the current operation to finish.";
  if (!data.can_edit_profile) return "Only the sandbox owner can apply this update.";
  if (row?.disabled) return "Sandbox access is disabled.";
  if (data.configuration_drift || data.observation_error || !changes.latest)
    return "Check the sandbox configuration and refresh before updating.";
  if (!row?.portal_id || !["Running", "Suspended"].includes(row.state)
      || data.requested_mode !== row.state.toLowerCase() || !row.uid || row.uid !== data.uid
      || (changes.image_update && !changes.workspace_home))
    return "Refresh the sandbox and wait for a stable power state.";
  return "";
}

const hour = 3600000;
const day = new Intl.DateTimeFormat(undefined, {weekday:"short", month:"short", day:"numeric"});
const time = new Intl.DateTimeFormat(undefined, {hour:"numeric", minute:"2-digit", timeZoneName:"longOffset"});
const local = at => day.format(at) + " · " + time.format(at);

export function scheduleLabel(schedule) {
  if (!schedule) return "";
  if (schedule.status === "review_required") return "Update needs review";
  const type = schedule.restart ? "restart" : "update";
  if (schedule.status === "pending") return schedule.restart ? "Restart pending" : "Update pending";
  return "Scheduled " + type + " for " + local(Date.parse(schedule.scheduled_for));
}

export function restartReminder(schedule, now = Date.now()) {
  if (!schedule?.restart || schedule.status === "review_required") return "";
  const minutes = Math.ceil((Date.parse(schedule.scheduled_for) - now) / 60000);
  if (minutes > 60) return "";
  if (minutes <= 0) return "Restart pending";
  return "Your VM will restart in " + minutes + (minutes === 1 ? " minute" : " minutes");
}

// Step through actual instants so repeated local times have distinct UTC offsets.
export function timeSlots(now, hours) {
  const step = hour / 4;
  const slots = new Map();
  for (let at = Math.ceil((now + 60000) / step) * step; at <= now + hours * hour; at += step) {
    const key = day.format(at);
    if (!slots.has(key)) slots.set(key, []);
    slots.get(key).push(at);
  }
  return slots;
}

function schedulePicker(el, limits, restart) {
  const days = timeSlots(Date.now(), limits.max_hours_in_advance);
  const date = el("day"), slot = el("time");
  el("window").textContent = "Choose a start within the next " + limits.max_hours_in_advance + " hours.";
  el("confirmation").textContent = restart
    ? "I approve this scheduled restart."
    : "I approve this scheduled update.";
  date.replaceChildren(...Array.from(days.keys(), d => new Option(d,d)));
  slot.onchange = () => {
    const start = Number(slot.value);
    el("start").textContent = local(start);
    el("zone").textContent = time.resolvedOptions().timeZone + " · " + new Date(start).toISOString().slice(0,16).replace("T"," ") + " UTC";
    el("end").textContent = local(start + limits.max_delay_hours * hour);
    el("consent").checked = false;
    el("submit").disabled = true;
  };
  date.onchange = () => {
    slot.replaceChildren(...days.get(date.value).map(at => new Option(time.format(at), String(at))));
    slot.onchange();
  };
  date.onchange();
  el("consent").onchange = () => { el("submit").disabled = !el("consent").checked; };
}

export function reviewUpdate(dialog, data, row, apply) {
  for (const control of dialog.querySelectorAll("button, input, select")) control.disabled = false;
  const changes = data.profile_changes;
  const image = changes.image_update;
  const blocker = updateBlocker(data, row);
  const el = key => dialog.querySelector(`[data-update-${key}]`);
  el("name").textContent = row.title;
  el("summary").replaceChildren(...updateSummary(changes).map(text => {
    const li = document.createElement("li");
    li.textContent = text;
    return li;
  }));
  const running = data.requested_mode === "running";
  el("impact").hidden = !changes.updated || !!blocker;
  el("impact").classList.toggle("update-impact", !!image);
  el("workspace").hidden = !image;
  el("home").textContent = changes.workspace_home || "";
  if (image) {
    el("power").textContent = running
      ? "Your sandbox will restart to use the new image. Terminals will disconnect. Startup tasks may run again, and you may need to restart your apps."
      : "Your sandbox will stay suspended after the update. Startup tasks may run briefly and repeat when you resume.";
  } else {
    el("power").textContent = running
      ? "Your sandbox will keep running. No restart is required."
      : "Your sandbox will remain suspended after the update.";
  }
  el("details").open = false;
  el("details").hidden = !changes.latest;
  el("diff").innerHTML = changes.latest ? jsonDiffBlock(changes.current, changes.latest, {
    beforeLabel: "Current sandbox", afterLabel: `Latest ${changes.latest.title || data.profile?.title || ""} profile`,
    compact: true, emptyMessage: "No changes to profile-managed configuration.",
  }) : "";
  const message = el("message"), submit = el("submit");
  const saved = data.scheduled_update;
  const schedule = el("schedule"), remove = el("remove");
  let pending = false;
  function show(picking) {
    dialog.querySelector("h2").textContent = picking ? (saved ? "Reschedule update" : "Schedule update") : "Sandbox update";
    el("current").hidden = !saved;
    el("current").textContent = saved ? scheduleLabel(saved) + " · Latest start " + local(Date.parse(saved.latest_start)) : "";
    el("summary-panel").hidden = picking || !changes.updated;
    el("details").hidden = picking || !changes.latest;
    el("picker").hidden = el("back").hidden = !picking;
    el("dismiss").hidden = picking;
    el("dismiss").textContent = saved ? "Close" : "Cancel";
    message.textContent = blocker;
    message.hidden = !blocker;
    schedule.hidden = picking || !data.schedule_limits || !data.can_edit_profile || !changes.updated;
    schedule.textContent = saved ? "Reschedule" : "Schedule";
    schedule.disabled = !!blocker;
    schedule.className = saved ? "" : "secondary";
    remove.hidden = picking || !saved || !data.can_edit_profile;
    submit.hidden = !picking && !!saved;
    submit.disabled = !!blocker;
    submit.textContent = picking ? "Confirm schedule" : "Update now";
    if (picking) schedulePicker(el, data.schedule_limits, image && running);
    dialog.scrollTop = 0;
  }
  show(false);
  dialog.oncancel = event => { if (pending) event.preventDefault(); };
  schedule.onclick = () => show(true);
  el("back").onclick = () => show(false);
  remove.onclick = () => send("cancel");
  submit.onclick = () => send(el("picker").hidden ? "now" : "schedule");
  async function send(action) {
    if (pending || (action !== "cancel" && blocker)) return;
    if (action === "schedule" && !el("consent").checked) return;
    pending = true;
    const enabled = dialog.querySelectorAll("button:enabled, select:enabled, input:enabled");
    enabled.forEach(control => control.disabled = true);
    try {
      await apply(action, action === "schedule" ? new Date(Number(el("time").value)).toISOString() : null);
      dialog.close();
    } catch (error) {
      message.hidden = false;
      message.textContent = error.message + " Close and review the latest configuration before retrying.";
    } finally {
      pending = false;
      enabled.forEach(control => control.disabled = false);
      for (const control of [remove, schedule, submit, el("back"), el("consent")]) control.disabled = true;
    }
  }
  dialog.showModal();
}
