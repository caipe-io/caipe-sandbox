import { attachRecipientPicker } from "../../recipient-picker.js";
import { icon } from "../../icons.js";
import "./panel.css";

const accessLabels = {private: "Only me", people: "Specific people", link: "Anyone with the link"};

export function portBadges(ports = []) {
  return ports.filter(({port, mode}) => Number.isInteger(port) && Object.hasOwn(accessLabels, mode)).map(({port, mode}) => {
    const label = `Port ${port} · ${mode === "private" ? "Owner only" : accessLabels[mode]}`;
    return `<span class="preview-port-badge" title="${label}" aria-label="${label}">:${port}${mode === "private" ? "" : icon("people")}</span>`;
  }).join("");
}

function launchForm(page, grant) {
  const form = page.document.createElement("form");
  form.method = "POST";
  form.action = grant.action;
  const ticket = page.document.createElement("input");
  ticket.type = "hidden";
  ticket.name = "ticket";
  ticket.value = grant.ticket;
  form.append(ticket);
  page.document.body.append(form);
  form.submit();
}

export async function openPanel(dialog, request, row) {
  const root = dialog.querySelector("[data-integration-content]");
  const close = dialog.querySelector("[data-integration-close]");
  const session = Symbol();
  dialog.panelSession = session;
  const current = () => dialog.open && dialog.panelSession === session;
  let state;
  let working = false;
  let pendingRead = 0;
  let timer;

  root.innerHTML = `<section class="ports-panel">
    <header class="ports-toolbar">
      <span class="ports-privacy">${icon("lock")} New ports are private</span>
      <button type="button" class="secondary icon-button" data-refresh aria-label="Refresh port status" title="Refresh port status">${icon("refresh")}</button>
      <button type="button" data-add hidden>${icon("plus")} Add port</button>
    </header>
    <div data-list aria-label="Exposed ports"></div>
    <form class="ports-form" hidden>
      <label>Application port<select name="port" required></select></label>
      <div class="ports-actions"><button type="button" class="secondary" data-cancel>Cancel</button>
      <button type="submit">Expose port</button></div>
    </form>
    <form class="port-sharing-form" hidden>
      <strong data-share-title></strong>
      <label>Who can open this app?<select name="mode">
        <option value="private">Only me</option><option value="people">Specific people</option>
        <option value="link">Anyone with the link</option></select></label>
      <label data-recipients hidden>Email addresses (comma-separated)
        <input type="email" multiple name="people" autocomplete="off"></label>
      <p data-public-note hidden>Anyone who can reach this URL can use the app without signing in.</p>
      <div class="ports-actions"><button type="button" class="secondary" data-close-share>Cancel</button>
      <button type="submit">Save access</button></div>
    </form>
    <p class="ports-feedback" role="status" aria-live="polite">Loading ports…</p>
  </section>`;
  const list = root.querySelector("[data-list]");
  const form = root.querySelector("form");
  const select = form.elements.port;
  const sharingForm = root.querySelector(".port-sharing-form");
  const mode = sharingForm.elements.mode;
  const people = sharingForm.elements.people;
  const clearRecipients = attachRecipientPicker(people, request.searchPeople);
  if (clearRecipients) dialog.addEventListener("close", clearRecipients, {once:true});
  let editing;
  function showMode() {
    clearRecipients?.();
    people.required = mode.value === "people";
    people.disabled = !people.required;
    sharingForm.querySelector("[data-recipients]").hidden = !people.required;
    sharingForm.querySelector("[data-public-note]").hidden = mode.value !== "link";
  }
  mode.onchange = showMode;
  sharingForm.querySelector("[data-close-share]").onclick = () => { sharingForm.hidden = true; };
  sharingForm.onsubmit = event => {
    event.preventDefault();
    const recipients = people.disabled ? [] : people.value.split(",").map(value => value.trim());
    apply("share", editing, {sharing:{mode:mode.value, people:recipients}});
  };
  const add = root.querySelector("[data-add]");
  const refresh = root.querySelector("[data-refresh]");
  const feedback = root.querySelector("[role=status]");
  const report = message => { if (current()) feedback.textContent = message; };
  close.onclick = () => dialog.close();
  dialog.oncancel = null;
  dialog.addEventListener("close", () => clearTimeout(timer), {once:true});
  dialog.showModal();

  function rowFor(exposure) {
    const item = document.createElement("li");
    item.innerHTML = `<div class="port-number">${icon("server")}<strong></strong></div>
      <div class="port-destination"><span class="port-state"></span><code></code><small data-access></small></div>
      <div class="ports-actions"><button type="button" class="secondary" data-open>Open app ${icon("external")}</button>
      <button type="button" class="secondary icon-button" data-copy title="Copy link">${icon("copy")}</button>
      <button type="button" class="secondary" data-share>Sharing</button>
      <button type="button" class="secondary icon-button danger" data-remove>${icon("trash")}</button></div>`;
    item.querySelector("strong").textContent = exposure.port;
    const badge = item.querySelector(".port-state");
    badge.textContent = exposure.status;
    badge.classList.toggle("configured", exposure.ready === true);
    item.querySelector("code").textContent = exposure.url || "HTTPS unavailable";
    const open = item.querySelector("[data-open]");
    open.hidden = !request.launch;
    open.disabled = !exposure.url || row.state !== "Running" || exposure.ready !== true;
    open.onclick = async () => {
      if (!state.can_edit) { window.open(exposure.url, "_blank", "noopener"); return; }
      const page = window.open("about:blank", "_blank");
      if (!page) return report("Allow a new tab to open the preview.");
      page.opener = null;
      try { launchForm(page, await request.launch(exposure.port)); }
      catch (error) { page.close(); report(error.message); }
    };
    const access = exposure.sharing || {mode:"private", people:[]};
    item.querySelector("[data-access]").textContent = accessLabels[access.mode];
    const copy = item.querySelector("[data-copy]");
    copy.setAttribute("aria-label", `Copy link for port ${exposure.port}`);
    copy.disabled = !exposure.url;
    copy.onclick = async () => {
      try { await navigator.clipboard.writeText(exposure.url); report("Link copied."); }
      catch { report("Select and copy the URL shown on this row."); }
    };
    const share = item.querySelector("[data-share]");
    share.hidden = !state.can_edit;
    share.setAttribute("aria-label", `Sharing for port ${exposure.port}`);
    share.onclick = () => {
      editing = exposure;
      form.hidden = true;
      sharingForm.querySelector("[data-share-title]").textContent = `Sharing for :${exposure.port}`;
      mode.value = access.mode;
      people.value = (access.people || []).join(", ");
      showMode();
      sharingForm.hidden = false;
      mode.focus();
    };
    const remove = item.querySelector("[data-remove]");
    remove.hidden = !state.can_edit;
    remove.disabled = !state.editable || working;
    remove.title = `Remove port ${exposure.port}`;
    remove.setAttribute("aria-label", remove.title);
    remove.onclick = () => apply("remove", exposure);
    return item;
  }

  function display() {
    add.hidden = !state.can_edit;
    add.disabled = !state.editable || !state.available.length || row.state !== "Running" || working;
    const previous = select.value;
    select.replaceChildren(...state.available.map(({port}) => new Option(String(port), String(port))));
    if (state.available.some(({port}) => String(port) === previous)) select.value = previous;
    if (add.disabled) form.hidden = true;
    if (state.exposures.length) {
      const items = document.createElement("ul");
      items.className = "ports-list";
      items.append(...state.exposures.map(rowFor));
      list.replaceChildren(items);
    } else {
      list.innerHTML = `<div class="ports-empty">${icon("network")}<strong>No ports exposed</strong>
        <span>Add a port to open a running HTTP app over HTTPS.</span></div>`;
    }
    feedback.textContent = state.reason || (row.state !== "Running" ? "Start the sandbox to open or expose a port." : "");
  }

  async function load(pollUntil = Date.now() + 45000) {
    const version = ++pendingRead;
    clearTimeout(timer);
    try {
      const data = await request.read();
      if (!current() || version !== pendingRead) return;
      state = data;
      display();
      if (Date.now() < pollUntil && data.exposures.some(exposure => exposure.url && exposure.ready === false)) {
        timer = setTimeout(() => { if (current() && !working) load(pollUntil); }, 2500);
      }
    } catch (error) { report(error.message); }
  }

  async function apply(action, exposure, changes = {}) {
    if (working) return;
    working = true;
    ++pendingRead;
    clearTimeout(timer);
    root.setAttribute("aria-busy", "true");
    for (const button of root.querySelectorAll("button")) button.disabled = true;
    let message;
    try {
      await request.apply({uid:state.uid, revision:state.revision, native_revision:exposure.revision, configuration:{action, port:exposure.port, ...changes}});
      message = action === "share" ? `Access updated for port ${exposure.port}.` : action === "remove" ? `Port ${exposure.port} removed.` : `Port ${exposure.port} added.`;
      form.hidden = true;
      sharingForm.hidden = true;
    } catch (error) { message = error.message; }
    finally {
      working = false;
      if (current()) {
        root.removeAttribute("aria-busy");
        refresh.disabled = false;
        root.querySelectorAll("form button").forEach(button => { button.disabled = false; });
        await load();
        report(message);
        if (!form.hidden) select.focus();
        else if (!add.disabled) add.focus();
        else refresh.focus();
      }
    }
  }

  add.onclick = () => { sharingForm.hidden = true; form.hidden = false; select.focus(); };
  root.querySelector("[data-cancel]").onclick = () => { form.hidden = true; add.focus(); };
  refresh.onclick = () => load();
  form.onsubmit = event => {
    event.preventDefault();
    const exposure = state.available.find(item => item.port === Number(select.value));
    if (exposure) apply("add", exposure);
  };
  await load();
}

export default {id:"exposedPorts", openPanel};
