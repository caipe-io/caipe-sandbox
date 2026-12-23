import { openSharing } from "../../sharing-dialog.js";
import { icon } from "../../icons.js";

export function openPortEditor(state, exposure, searchPeople, save, draftAppUrl) {
  const access = exposure?.sharing || {mode:"private", people:[]};
  const classes = state.ingress_classes || [];
  const dialog = openSharing({
    title: exposure ? `Edit port ${exposure.port}` : "Expose new port",
    searchPeople, mode:access.mode, members:new Map(access.people.map(email => [email, "view"])),
    onSaveError: error => {
      if ((wantsName() || needsDraft()) && [409, 422].includes(error.status)) {
        form.querySelector(".form-error").hidden = true;
        warn(error.message);
      }
    },
    save: async (mode, members) => {
      await save({
        action:exposure ? (wantsName() ? "edit" : "share") : "add", port:portNumber(),
        sharing:{mode, people:mode === "people" ? [...members.keys()] : []},
        ...(!exposure && classes.length ? {ingressClass:route.value} : {}),
        ...(needsDraft() ? {draft:generated.token} : {}),
        ...(wantsName() ? {customName:name.value} : {}),
      });
    },
  });
  dialog.classList.add("port-editor");
  const form = dialog.querySelector("form");
  form.querySelector("h2").insertAdjacentHTML("afterbegin", icon("network"));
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
    } else wrapper.append(control);
    fields.append(wrapper);
    return wrapper;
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
  const portError = document.createElement("small");
  portError.id = "port-number-error";
  portError.setAttribute("role", "alert");
  field("Application port", port).append(portError);
  if (exposure || classes.length > 1) field(classes.some(item => item.shared) ? "Route" : "Ingress class", route);
  const usedPorts = (state.exposures || []).map(item => item.port);
  if (exposure || (!state.any_port && usedPorts.length)) {
    const hint = document.createElement("small");
    hint.className = "port-routing-hint";
    if (exposure) {
      hint.innerHTML = icon("lock");
      hint.append("Remove and re-expose this port to change its route.");
    } else {
      hint.textContent = "Already exposed: " + usedPorts.join(", ");
    }
    fields.append(hint);
  }
  const portNumber = () => Number(port.value);
  const audience = form.elements.mode;
  audience.closest("label").before(fields);
  const submit = form.querySelector('[type="submit"]');
  submit.textContent = "Save";
  const close = form.querySelector("[data-close-dialog]");
  close.setAttribute("aria-label", "Close port editor");
  close.title = "Close port editor";
  const link = form.querySelector("[data-link]");
  link.hidden = false;
  link.innerHTML = `<div class="port-editor-url"><label>Link preview<input type="text" readonly aria-describedby="port-link-hint port-link-error"></label><button type="button" class="secondary">${icon("copy")}Copy link</button></div><p id="port-link-hint" class="hint"></p><p role="status" class="hint port-copy-message"></p><div class="port-validation"><p role="alert" id="port-link-error" hidden></p></div>`;
  const url = link.querySelector("input");
  const copy = link.querySelector("button");
  const feedback = link.querySelector("[role=status]");
  const hint = link.querySelector("#port-link-hint");
  hint.setAttribute("aria-live", "polite");
  const error = link.querySelector("#port-link-error");
  let generated, draftRequest, draftKey, generation = 0, validationTimer;
  const choice = () => classes.find(item => item.name === (exposure?.ingress_class || route.value));
  const naming = document.createElement("div");
  naming.className = "port-editor-name";
  naming.hidden = !state.custom_names;
  naming.innerHTML = '<label class="port-name-toggle"><input type="checkbox">Request custom domain</label><label>Custom subdomain<input type="text" maxlength="63" pattern="[a-z0-9]([a-z0-9\\-]*[a-z0-9])?" autocomplete="off" spellcheck="false" placeholder="my-app"></label>';
  link.before(naming);
  const [toggle, name] = naming.querySelectorAll("input");
  toggle.checked = Boolean(state.custom_names && exposure?.custom_name);
  name.value = exposure?.custom_name || "";
  const wantsName = () => toggle.checked && (!exposure || name.value !== exposure.custom_name);
  const revokingLink = () => access.mode === "link" && audience.value !== "link";
  const managed = () => choice()?.shared || state.custom_names;
  const needsDraft = () => !toggle.checked && managed() && (!exposure ||
    (audience.value === "link" && access.mode !== "link" && !exposure.custom_name));
  const regenerate = document.createElement("button");
  regenerate.type = "button";
  regenerate.className = "secondary button-compact";
  regenerate.textContent = "Generate another link";
  link.append(regenerate);
  regenerate.onclick = () => { draftRequest = null; preview(); };
  dialog.addEventListener("close", () => clearTimeout(validationTimer), {once:true});

  function warn(message) {
    error.textContent = message;
    error.hidden = false;
    copy.disabled = submit.disabled = true;
  }
  async function preview() {
    const version = ++generation;
    clearTimeout(validationTimer);
    const current = () => version === generation && dialog.open;
    generated = null;
    error.hidden = true;
    form.querySelector(".form-error").hidden = true;
    feedback.textContent = "";
    copy.disabled = true;
    submit.disabled = false;
    regenerate.hidden = true;
    name.parentElement.hidden = !toggle.checked;
    name.disabled = !toggle.checked;
    name.required = toggle.checked;
    const validPort = port.value && port.validity.valid;
    const domain = choice()?.domain;
    const retires = exposure && (wantsName() || (revokingLink() && managed()) || needsDraft());
    hint.textContent = retires ? "Saving permanently retires the current link." : !exposure
      ? "Becomes active when you save." : exposure.pending_url ? "Preparing replacement hostname." : "Current app link.";
    url.value = "";
    url.placeholder = "Enter an application port";
    if (toggle.checked && domain) {
      url.placeholder = `https://<name>.${domain}/`;
      if (name.value) url.value = `https://${name.value}.${domain}/`;
    }
    if (!validPort || (!exposure && usedPorts.includes(portNumber()))) {
      submit.disabled = true;
      portError.textContent = validPort ? "This port is already exposed."
        : port.validity.badInput || port.value ? "Enter a port from 1 to 65535."
        : "Enter the port your app listens on, for example 8080.";
      portError.hidden = false;
      port.setAttribute("aria-invalid", "true");
      port.setAttribute("aria-describedby", portError.id);
      return;
    }
    portError.hidden = true;
    port.removeAttribute("aria-invalid");
    port.removeAttribute("aria-describedby");
    if (toggle.checked) {
      if (!name.validity.valid || !domain) {
        warn(!domain ? "Custom domains are unavailable on this route." : !name.value
          ? "Enter a custom subdomain." : "Use lowercase letters, numbers, and hyphens. Start and end with a letter or number.");
        return;
      }
      if (!wantsName()) { copy.disabled = false; return; }
      submit.disabled = true;
      validationTimer = setTimeout(async () => {
        try {
          await draftAppUrl(portNumber(), name.value, choice()?.name);
          if (current()) copy.disabled = submit.disabled = false;
        } catch (failure) {
          if (current()) warn(failure.message);
        }
      }, 250);
      return;
    }
    if (needsDraft()) {
      const key = `${portNumber()}/${choice()?.name}`;
      regenerate.hidden = false;
      url.placeholder = "Preparing link…";
      submit.disabled = true;
      if (!draftRequest || key !== draftKey) {
        draftKey = key;
        draftRequest = draftAppUrl(portNumber(), "", choice()?.name);
      }
      try {
        const candidate = await draftRequest;
        if (!current()) return;
        generated = candidate;
        url.value = generated.url;
        if (exposure?.url && generated.url !== exposure.url) {
          hint.insertAdjacentHTML("afterbegin", "<strong>New link generated</strong> · ");
        }
        copy.disabled = submit.disabled = false;
      } catch (failure) {
        if (current()) { draftRequest = null; url.placeholder = "Generate another link"; warn(failure.message); }
      }
      return;
    }
    if (revokingLink() && managed()) {
      url.placeholder = "New private link assigned on Save";
      return;
    }
    url.value = exposure?.url || choice()?.url_template?.replace("{port}", String(portNumber())) || "";
    url.placeholder = "Link assigned on Save";
    copy.disabled = !url.value;
  }
  copy.onclick = async () => {
    try { await navigator.clipboard.writeText(url.value); feedback.textContent = "Link copied."; }
    catch { url.focus(); url.select(); feedback.textContent = "Copy the selected URL."; }
  };
  let restoreCurrentName = false;
  toggle.addEventListener("change", () => {
    restoreCurrentName = false;
    if (!toggle.checked) name.value = exposure?.custom_name || "";
    if (toggle.checked && revokingLink() && name.value === exposure.custom_name) name.value = "";
    preview();
    if (toggle.checked) name.focus();
  });
  name.addEventListener("input", preview);
  audience.addEventListener("change", () => {
    if (revokingLink() && toggle.checked && name.value === exposure.custom_name) {
      toggle.checked = false;
      restoreCurrentName = true;
    } else if (!revokingLink() && restoreCurrentName) {
      toggle.checked = true;
      restoreCurrentName = false;
    }
    preview();
  });
  port.addEventListener("input", preview);
  route.addEventListener("change", preview);
  preview();
  (exposure ? audience : port).focus();
  return dialog;
}
