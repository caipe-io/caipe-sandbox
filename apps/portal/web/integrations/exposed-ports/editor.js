import { openSharing } from "../../sharing-dialog.js";
import { icon } from "../../icons.js";

export function openPortEditor(state, exposure, searchPeople, save, draftAppUrl) {
  const access = exposure?.sharing || {mode:"private", people:[]};
  const classes = state.ingress_classes || [];
  const dialog = openSharing({
    title: exposure ? `Edit port ${exposure.port}` : "Expose new port",
    searchPeople, mode:access.mode, members:new Map(access.people.map(email => [email, "view"])),
    save: async (mode, members) => {
      if (needsDraft() && !draft?.token) {
        await preview({saving:true});
        if (!draft?.token) throw new Error("Generate an app link before saving.");
      }
      await save({
        action:exposure ? (wantsName() || resetCustom() ? "edit" : "share") : "add", port:portNumber(),
        sharing:{mode, people:mode === "people" ? [...members.keys()] : []},
        ...(!exposure && classes.length ? {ingressClass:route.value} : {}),
        ...(needsDraft() ? {draft:draft.token} : {}),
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
  form.querySelector('[type="submit"]').textContent = "Save";
  const close = form.querySelector("[data-close-dialog]");
  close.setAttribute("aria-label", "Close port editor");
  close.title = "Close port editor";
  const link = form.querySelector("[data-link]");
  link.innerHTML = `<div class="port-editor-url"><label>App URL<input type="text" readonly></label><button type="button" class="secondary">${icon("copy")}Copy link</button></div><p role="status" class="hint port-copy-message"></p>`;
  const url = link.querySelector("input");
  const copy = link.querySelector("button");
  const feedback = link.querySelector("[role=status]");
  let draft, generation = 0;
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
  const resetCustom = () => state.custom_names && exposure?.custom_name && !toggle.checked && !revokingLink();
  const isNewPublic = () => audience.value === "link" && access.mode !== "link";
  const needsDraft = () => !toggle.checked && (resetCustom() ||
    isNewPublic() && !exposure?.custom_name && (choice()?.shared || state.custom_names));
  const regenerate = document.createElement("button");
  regenerate.type = "button";
  regenerate.className = "secondary button-compact";
  regenerate.textContent = "Generate another link";
  link.append(regenerate);
  regenerate.onclick = () => preview();

  async function preview({saving = false} = {}) {
    const version = ++generation;
    draft = null;
    regenerate.hidden = true;
    copy.disabled = false;
    name.parentElement.hidden = !toggle.checked;
    name.disabled = !toggle.checked;
    name.required = toggle.checked;
    if (toggle.checked) {
      const domain = choice()?.domain;
      url.value = domain && name.value && name.validity.valid ? `https://${name.value}.${domain}/` : "";
      link.hidden = !url.value;
      copy.disabled = !url.value;
      feedback.textContent = wantsName() ? (exposure
        ? "Saving permanently retires the current link." : "Becomes active when you save.")
        : exposure?.pending_url ? "Preparing replacement hostname." : "";
      return;
    }
    const validPort = port.value && port.validity.valid;
    if (needsDraft() && validPort) {
      link.hidden = false;
      url.value = "";
      copy.disabled = true;
      feedback.textContent = "Preparing link…";
      try {
        const candidate = await draftAppUrl(portNumber(), "", choice()?.name);
        if (version !== generation || !dialog.open) return;
        draft = candidate;
        url.value = draft.url;
        copy.disabled = false;
        feedback.textContent = resetCustom() ? "Saving permanently retires the current link." : "Becomes active when you save.";
      } catch (error) {
        if (version !== generation) return;
        feedback.textContent = saving ? "" : error.message;
        if (saving) throw error;
      }
      regenerate.hidden = false;
      return;
    }
    const address = exposure ? exposure.url : validPort && choice()?.url_template?.replace("{port}", String(portNumber()));
    link.hidden = !address || revokingLink() || (!exposure && audience.value !== "link");
    url.value = address || "";
    feedback.textContent = "";
  }
  copy.onclick = async () => {
    try { await navigator.clipboard.writeText(url.value); feedback.textContent = "Link copied."; }
    catch { url.focus(); url.select(); feedback.textContent = "Copy the selected URL."; }
  };
  let restoreCurrentName = false;
  toggle.addEventListener("change", () => {
    restoreCurrentName = false;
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
