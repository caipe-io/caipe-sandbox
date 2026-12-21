import { openPortEditor } from "./editor.js";
import { icon } from "../../icons.js";
import "./panel.css";

const accessLabels = {private: "Only me", people: "Specific people", link: "Anyone with the link"};

export function portBadges(ports = [], attributes = "") {
  return ports.filter(({port, mode}) => Number.isInteger(port) && Object.hasOwn(accessLabels, mode)).map(({port, mode}) => {
    const label = `Port ${port} · ${mode === "private" ? "Owner only" : accessLabels[mode]}`;
    const content = `:${port}${mode === "private" ? "" : icon("people")}`;
    const badge = `class="machine-feature-badge preview-port-badge" data-sharing="${mode}" title="${label}" aria-label="${label}"`;
    if (!attributes) return `<span ${badge}>${content}</span>`;
    return `<button type="button" ${badge} aria-haspopup="dialog" data-action="integration-panel" data-panel="exposedPorts" ${attributes}>${content}</button>`;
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

export async function openPanel(dialog, request, row, host=null) {
  const root = host?.root || dialog.querySelector("[data-integration-content]");
  const close = dialog.querySelector("[data-integration-close]");
  const session = host ? dialog.panelSession : Symbol();
  dialog.panelSession = session;
  const current = () => dialog.open && dialog.panelSession === session;
  let state;
  let working = false;
  let pendingRead = 0;
  let pendingRemoval;
  let timer;

  root.innerHTML = `<section class="ports-panel">
    <header class="ports-toolbar">
      <span class="ports-privacy">${icon("lock")} Private by default</span>
      <button type="button" class="secondary icon-button" data-refresh aria-label="Refresh port status" title="Refresh port status">${icon("refresh")}</button>
      <button type="button" data-add hidden>${icon("plus")} Expose new port</button>
    </header>
    <div data-list aria-label="Expose ports and apps"></div>
    <p class="ports-feedback" role="status" aria-live="polite">Loading ports…</p>
  </section>`;
  const list = root.querySelector("[data-list]");
  const add = root.querySelector("[data-add]");
  const refresh = root.querySelector("[data-refresh]");
  const feedback = root.querySelector("[role=status]");
  const report = message => { if (current()) feedback.textContent = message; };
  if (!host) close.onclick = () => dialog.close();
  if (!host) dialog.oncancel = null;
  dialog.addEventListener("close", () => clearTimeout(timer), {once:true});
  if (!host) dialog.showModal();

  function rowFor(exposure) {
    const item = document.createElement("li");
    item.innerHTML = `<div class="port-number">${icon("server")}<strong></strong></div>
      <div class="port-destination"><span class="port-state"></span><code></code><span class="port-class" hidden></span><small>Sharing with: <strong data-access></strong></small></div>
      <div class="ports-actions"><button type="button" class="secondary button-compact" data-open>Open app ${icon("external")}</button>
      <button type="button" class="secondary button-compact icon-button" data-copy title="Copy link">${icon("copy")}</button>
      <button type="button" class="secondary button-compact" data-edit>Edit</button>
      <button type="button" class="secondary button-compact icon-button danger" data-remove>${icon("trash")}</button></div>`;
    item.querySelector(".port-number strong").textContent = exposure.port;
    const badge = item.querySelector(".port-state");
    badge.textContent = exposure.status;
    badge.classList.toggle("configured", exposure.ready === true);
    item.querySelector("code").textContent = exposure.url || "HTTPS unavailable";
    const classes = state.ingress_classes || [];
    const selected = classes.find(choice => choice.name === exposure.ingress_class);
    const classText = item.querySelector(".port-class");
    classText.hidden = classes.length < 2 && (!exposure.ingress_class || !!selected);
    classText.textContent = selected?.label || exposure.ingress_class || "";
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
    const edit = item.querySelector("[data-edit]");
    edit.hidden = !state.can_edit;
    edit.setAttribute("aria-label", `Edit port ${exposure.port}`);
    edit.onclick = () => editor(exposure);
    const remove = item.querySelector("[data-remove]");
    remove.hidden = !state.can_edit;
    remove.disabled = !state.editable || working;
    remove.title = `Remove port ${exposure.port}`;
    remove.setAttribute("aria-label", remove.title);
    remove.onclick = () => {
      pendingRemoval = exposure;
      display();
      list.querySelector("[data-cancel-remove]").focus();
    };
    if (pendingRemoval?.port === exposure.port) {
      const confirm = document.createElement("div");
      confirm.className = "ports-confirm ports-actions";
      confirm.innerHTML = '<span></span><button type="button" class="secondary button-compact" data-cancel-remove>Cancel</button><button type="button" class="secondary button-compact danger" data-confirm-remove>Remove</button>';
      confirm.firstChild.textContent = `Remove exposure for port ${exposure.port}?`;
      const [cancel, accept] = confirm.querySelectorAll("button");
      cancel.onclick = () => { pendingRemoval = null; confirm.remove(); remove.focus(); };
      accept.onclick = () => { pendingRemoval = null; removePort(exposure); };
      item.append(confirm);
    }
    return item;
  }

  function display() {
    const focused = document.activeElement;
    const restoreFocus = focused?.closest(".ports-confirm") && list.contains(focused);
    if (pendingRemoval && (!state.can_edit || !state.editable || !state.exposures.some(
      item => item.port === pendingRemoval.port && item.revision === pendingRemoval.revision
    ))) pendingRemoval = null;
    add.hidden = !state.can_edit;
    add.disabled = !state.editable || (!state.any_port && !state.available.length) || row.state !== "Running" || working;
    if (state.exposures.length) {
      const items = document.createElement("ul");
      items.className = "ports-list";
      items.append(...state.exposures.map(rowFor));
      list.replaceChildren(items);
      if (pendingRemoval && restoreFocus) {
        const selector = focused.hasAttribute("data-confirm-remove") ? "[data-confirm-remove]" : "[data-cancel-remove]";
        list.querySelector(selector).focus();
      }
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

  function editor(exposure) {
    const draft = state;
    const modal = openPortEditor(draft, exposure, request.searchPeople, async configuration => {
      const port = configuration.port;
      const nativeRevision = exposure?.revision || draft.available.find(item => item.port === port)?.revision || "none";
      await request.apply({uid:draft.uid, revision:draft.revision, native_revision:nativeRevision, configuration});
      await load();
      report(exposure ? `Access updated for port ${port}.` : `Port ${port} added.`);
    }, request.draftAppUrl);
    modal.addEventListener("close", () => {
      if (current()) (list.querySelector(`[aria-label="Edit port ${exposure?.port}"]`) || add).focus();
    }, {once:true});
  }

  async function removePort(exposure) {
    if (working) return;
    working = true;
    ++pendingRead;
    clearTimeout(timer);
    root.setAttribute("aria-busy", "true");
    for (const button of root.querySelectorAll("button")) button.disabled = true;
    let message;
    try {
      await request.apply({uid:state.uid, revision:state.revision, native_revision:exposure.revision, configuration:{action:"remove", port:exposure.port}});
      message = `Port ${exposure.port} removed.`;
    } catch (error) { message = error.message; }
    finally {
      working = false;
      if (current()) {
        root.removeAttribute("aria-busy");
        refresh.disabled = false;
        await load();
        report(message);
        if (!add.disabled) add.focus();
        else refresh.focus();
      }
    }
  }

  add.onclick = () => editor(null);
  refresh.onclick = () => load();
  await load();
}

export default {id:"exposedPorts", openPanel, mountPanel:(ctx,request)=>openPanel(ctx.dialog,request,ctx.row,ctx)};
