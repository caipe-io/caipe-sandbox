import { openSharing } from "../../sharing-dialog.js";
import { icon } from "../../icons.js";

export function openPortEditor(state, exposure, searchPeople, save) {
  const access = exposure?.sharing || {mode:"private", people:[]};
  const classes = state.ingress_classes || [];
  const dialog = openSharing({
    title: exposure ? `Edit port ${exposure.port}` : "Expose new port",
    searchPeople, mode:access.mode, members:new Map(access.people.map(email => [email, "view"])),
    save: (mode, members) => save({
      action:exposure ? "share" : "add", port:portNumber(),
      sharing:{mode, people:mode === "people" ? [...members.keys()] : []},
      ...(!exposure && classes.length ? {ingressClass:route.value} : {}),
    }),
  });
  const form = dialog.querySelector("form");
  const fields = document.createElement("div");
  fields.className = "port-editor-fields";
  function field(label, control) {
    const wrapper = document.createElement("label");
    wrapper.textContent = label;
    control.setAttribute("aria-label", label);
    if (control.tagName === "SELECT") {
      const span = document.createElement("span");
      span.className = "select-field";
      span.append(control);
      wrapper.append(span);
    } else if (control.readOnly) {
      const lockedField = document.createElement("span");
      lockedField.className = "port-editor-locked";
      lockedField.title = control.title;
      lockedField.innerHTML = icon("lock");
      lockedField.prepend(control);
      wrapper.append(lockedField);
    } else wrapper.append(control);
    fields.append(wrapper);
  }
  function locked(value) {
    const input = document.createElement("input");
    input.value = value;
    input.readOnly = true;
    input.title = "Please delete and recreate to change.";
    input.setAttribute("aria-description", input.title);
    return input;
  }

  let port, route;
  if (exposure) {
    port = locked(exposure.port);
    const choice = classes.find(item => item.name === exposure.ingress_class);
    route = locked(choice?.label || exposure.ingress_class || "Default");
  } else {
    port = document.createElement(state.any_port ? "input" : "select");
    if (state.any_port) Object.assign(port, {type:"number", min:"1", max:"65535", step:"1", placeholder:"8080"});
    else port.replaceChildren(...state.available.map(({port}) => new Option(port, port)));
    port.required = true;
    route = document.createElement("select");
    route.replaceChildren(...classes.map(choice => new Option(choice.label, choice.name)));
  }
  field("Application port", port);
  if (exposure || classes.length > 1) field("Ingress class", route);
  const portNumber = () => Number(port.value);
  const audience = form.elements.mode;
  audience.closest("label").before(fields);
  form.querySelector('[type="submit"]').textContent = "Save";
  const close = form.querySelector("[data-close-dialog]");
  close.setAttribute("aria-label", "Close port editor");
  close.title = "Close port editor";
  const link = form.querySelector("[data-link]");
  link.innerHTML = `<div class="port-editor-url"><label>App URL<textarea rows="2" readonly></textarea></label><button type="button" class="secondary">${icon("copy")}Copy link</button></div><p role="status" class="hint port-copy-message"></p>`;
  const url = link.querySelector("textarea");
  const copy = link.querySelector("button");
  const feedback = link.querySelector("[role=status]");
  function preview() {
    const choice = classes.find(choice => choice.name === route.value);
    const validPort = port.value && port.validity.valid;
    const address = exposure ? exposure.url : validPort && choice?.url_template?.replace("{port}", String(portNumber()));
    link.hidden = audience.value !== "link" || !address;
    url.value = address || "";
    if (audience.value === "link" && access.mode !== "link") {
      form.querySelector("[data-description]").textContent =
        "Save to allow anyone who can reach this URL to open the app without signing in.";
    }
    feedback.textContent = "";
  }
  copy.onclick = async () => {
    try { await navigator.clipboard.writeText(url.value); feedback.textContent = "Link copied."; }
    catch { url.focus(); url.select(); feedback.textContent = "Copy the selected URL."; }
  };
  audience.addEventListener("change", preview);
  port.addEventListener("input", preview);
  route.addEventListener("change", preview);
  preview();
  (exposure ? audience : port).focus();
  return dialog;
}
