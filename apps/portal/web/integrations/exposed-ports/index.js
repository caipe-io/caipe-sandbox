import { openPortSharing } from "../../sharing-dialog.js";
import { icon } from "../../icons.js";
import "./panel.css";

const accessLabels = {private: "Only me", people: "Specific people", link: "Anyone with the link"};

export function portBadges(ports = [], attributes = "") {
  return ports.filter(({port, mode}) => Number.isInteger(port) && Object.hasOwn(accessLabels, mode)).map(({port, mode}) => {
    const label = `Port ${port} · ${mode === "private" ? "Owner only" : accessLabels[mode]}`;
    const content = `:${port}${mode === "private" ? "" : icon("people")}`;
    const badge = `class="machine-feature-badge preview-port-badge" title="${label}" aria-label="${label}"`;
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
  let editingRoute = null;
  let timer;

  root.innerHTML = `<section class="ports-panel">
    <header class="ports-toolbar">
      <span class="ports-privacy">${icon("lock")} New ports are private</span>
      <button type="button" class="secondary icon-button" data-refresh aria-label="Refresh port status" title="Refresh port status">${icon("refresh")}</button>
      <button type="button" data-add hidden>${icon("plus")} Add port</button>
    </header>
    <div data-list aria-label="Expose ports and apps"></div>
    <form class="ports-form" hidden>
      <label data-port-field>Application port<span class="select-field"><select name="port" required></select></span><input type="number" name="customPort" min="1" max="65535" step="1" placeholder="5173" hidden disabled></label>
      <details data-routing hidden><summary>Advanced settings</summary>
        <label>Ingress class<span class="select-field"><select name="ingressClass" aria-label="Ingress class"></select></span></label>
      </details>
      <div class="ports-actions"><button type="button" class="secondary" data-cancel>Cancel</button>
      <button type="submit">Expose port</button></div>
    </form>
    <p class="ports-feedback" role="status" aria-live="polite">Loading ports…</p>
  </section>`;
  const list = root.querySelector("[data-list]");
  const form = root.querySelector("form");
  const select = form.elements.port;
  const custom = form.elements.customPort;
  const portControl = () => state.any_port ? custom : select;
  const routing = form.querySelector("[data-routing]");
  const classSelect = form.elements.ingressClass;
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
      <button type="button" class="secondary button-compact" data-route hidden>Change class</button>
      <button type="button" class="secondary button-compact" data-share>Sharing</button>
      <button type="button" class="secondary button-compact icon-button danger" data-remove>${icon("trash")}</button></div>`;
    item.querySelector(".port-number strong").textContent = exposure.port;
    const badge = item.querySelector(".port-state");
    badge.textContent = exposure.status;
    badge.classList.toggle("configured", exposure.ready === true);
    item.querySelector("code").textContent = exposure.url || "HTTPS unavailable";
    const choices = state.ingress_classes || [];
    const offered = choices.find(choice => choice.name === exposure.ingress_class);
    const showClass = choices.length > 1 || (exposure.ingress_class && !offered);
    const classText = item.querySelector(".port-class");
    classText.hidden = !showClass;
    classText.textContent = offered?.label || exposure.ingress_class || "";
    const edit = item.querySelector("[data-route]");
    edit.hidden = !showClass || !state.can_edit || !choices.length;
    edit.setAttribute("aria-label", `Change Ingress class for port ${exposure.port}`);
    edit.onclick = () => showForm(exposure);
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
      const {uid, revision} = state;
      const sharing = openPortSharing(exposure, request.searchPeople, async settings => {
        await request.apply({uid, revision, native_revision:exposure.revision, configuration:{action:"share", port:exposure.port, sharing:settings}});
        await load();
        report(`Access updated for port ${exposure.port}.`);
      });
      sharing.addEventListener("close", () => {
        if (current()) list.querySelector(`[aria-label="Sharing for port ${exposure.port}"]`)?.focus();
      }, {once:true});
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
    add.disabled = !state.editable || (!state.any_port && !state.available.length) || row.state !== "Running" || working;
    select.parentElement.hidden = select.disabled = !!state.any_port;
    custom.hidden = custom.disabled = !state.any_port;
    custom.required = !!state.any_port;
    const previous = select.value;
    select.replaceChildren(...state.available.map(({port}) => new Option(String(port), String(port))));
    if (state.available.some(({port}) => String(port) === previous)) select.value = previous;
    if (editingRoute) portControl().disabled = true;
    if (add.disabled && !editingRoute) form.hidden = true;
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

  async function apply(action, exposure, fields = {}) {
    if (working) return;
    working = true;
    ++pendingRead;
    clearTimeout(timer);
    root.setAttribute("aria-busy", "true");
    for (const button of root.querySelectorAll("button")) button.disabled = true;
    let message;
    try {
      await request.apply({uid:state.uid, revision:state.revision, native_revision:exposure.revision, configuration:{action, port:exposure.port, ...fields}});
      message = action === "route" ? `Ingress class updated for port ${exposure.port}.` : action === "remove" ? `Port ${exposure.port} removed.` : `Port ${exposure.port} added.`;
      form.hidden = true;
      editingRoute = null;
    } catch (error) { message = error.message; }
    finally {
      working = false;
      if (current()) {
        root.removeAttribute("aria-busy");
        refresh.disabled = false;
        root.querySelectorAll("form button").forEach(button => { button.disabled = false; });
        await load();
        report(message);
        if (!form.hidden) (editingRoute ? classSelect : portControl()).focus();
        else if (!add.disabled) add.focus();
        else refresh.focus();
      }
    }
  }

  function showForm(exposure) {
    editingRoute = exposure;
    const choices = state.ingress_classes || [];
    classSelect.replaceChildren(...choices.map(choice => new Option(choice.label, choice.name)));
    const offered = choices.some(choice => choice.name === exposure?.ingress_class);
    if (offered) classSelect.value = exposure.ingress_class;
    routing.hidden = !exposure && choices.length < 2;
    routing.open = !!exposure;
    form.hidden = false;
    form.querySelector("[data-port-field]").hidden = !!exposure;
    portControl().disabled = !!exposure;
    form.querySelector('[type="submit"]').textContent = exposure ? `Save class for :${exposure.port}` : "Expose port";
    (exposure ? classSelect : portControl()).focus();
  }
  add.onclick = () => showForm(null);
  root.querySelector("[data-cancel]").onclick = () => {
    const trigger = editingRoute && list.querySelector(`[aria-label="Change Ingress class for port ${editingRoute.port}"]`);
    editingRoute = null;
    form.hidden = true;
    (trigger || add).focus();
  };
  refresh.onclick = () => load();
  form.onsubmit = event => {
    event.preventDefault();
    if (editingRoute) {
      if (classSelect.value === editingRoute.ingress_class) {
        root.querySelector("[data-cancel]").click();
      } else if (window.confirm(`Move port ${editingRoute.port} to ${classSelect.selectedOptions[0].text}? Network reachability and the app URL may change. The port’s sharing settings will stay the same.`)) {
        apply("route", editingRoute, {ingressClass:classSelect.value});
      }
      return;
    }
    const port = Number(portControl().value);
    const exposure = state.available.find(item => item.port === port) || (state.any_port && {port, revision:"none"});
    if (exposure) apply("add", exposure, classSelect.selectedIndex > 0 ? {ingressClass:classSelect.value} : {});
  };
  await load();
}

export default {id:"exposedPorts", openPanel, mountPanel:(ctx,request)=>openPanel(ctx.dialog,request,ctx.row,ctx)};
