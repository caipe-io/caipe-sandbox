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
    else other++;
  }
  if (image) items.push("Container image update");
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
  if (changes.image_update) {
    if (!row?.portal_id || !changes.workspace_home || !["Running", "Suspended"].includes(row.state)
        || data.requested_mode !== row.state.toLowerCase() || row.uid !== data.uid)
      return "Refresh the sandbox and wait for a stable power state.";
  } else if (row?.state !== "Suspended") return "Please turn off microVM to sync";
  return "";
}

export function reviewUpdate(dialog, data, row, apply) {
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
  el("impact").hidden = !image;
  if (image) {
    el("power").textContent = data.requested_mode === "running"
      ? "Your sandbox will restart. Terminals disconnect, startup tasks can run twice and exposed apps may need a manual restart."
      : "Your sandbox will stay suspended after the update. Startup tasks may run briefly and repeat when you resume.";
    el("home").textContent = changes.workspace_home;
  }
  el("details").open = false;
  el("details").hidden = !changes.latest;
  el("diff").innerHTML = changes.latest ? jsonDiffBlock(changes.current, changes.latest, {
    beforeLabel: "Current sandbox", afterLabel: `Latest ${changes.latest.title || data.profile?.title || ""} profile`,
    compact: true, emptyMessage: "No changes to profile-managed configuration.",
  }) : "";
  const message = el("message");
  message.textContent = blocker;
  message.hidden = !blocker;
  const submit = el("submit");
  submit.disabled = !!blocker;
  submit.textContent = "Update now";
  let pending = false;
  dialog.oncancel = event => { if (pending) event.preventDefault(); };
  submit.onclick = async () => {
    if (pending || blocker) return;
    pending = true;
    submit.disabled = true;
    submit.textContent = "Requesting…";
    const close = dialog.querySelectorAll("[data-close-dialog]");
    close.forEach(button => button.disabled = true);
    try {
      await apply();
      dialog.close();
    } catch (error) {
      message.hidden = false;
      message.textContent = error.message + " Close and review the latest configuration before retrying.";
    } finally {
      pending = false;
      submit.textContent = "Update now";
      close.forEach(button => button.disabled = false);
    }
  };
  dialog.showModal();
}
