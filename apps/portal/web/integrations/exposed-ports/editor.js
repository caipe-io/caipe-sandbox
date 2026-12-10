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
        action:exposure ? "share" : "add", port:portNumber(),
        sharing:{mode, people:mode === "people" ? [...members.keys()] : []},
        ...(!exposure && classes.length ? {ingressClass:route.value} : {}),
        ...(needsDraft() ? {draft:draft.token} : {}),
        ...(!exposure && state.custom_names && name.value && mode !== "link" ? {customName:name.value} : {}),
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
      hint.append("Remove and re-expose this port to change its routing.");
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
  const advanced = document.createElement("details");
  advanced.className = "port-editor-advanced";
  advanced.innerHTML = '<summary>Advanced</summary><label>Custom subdomain<input aria-label="Custom subdomain" maxlength="63" placeholder="Optional"></label><small>Turning off link sharing permanently retires this name.</small>';
  link.before(advanced);
  const name = advanced.querySelector("input");
  const isNewPublic = () => audience.value === "link" && access.mode !== "link";
  const needsDraft = () => isNewPublic() && !exposure?.custom_name && (choice()?.shared || state.custom_names);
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
    advanced.hidden = !state.custom_names || !!exposure && (!isNewPublic() || !!exposure.custom_name);
    const validPort = port.value && port.validity.valid;
    if (needsDraft() && validPort) {
      link.hidden = false;
      url.value = "";
      copy.disabled = true;
      feedback.textContent = "Preparing link…";
      try {
        const candidate = await draftAppUrl(portNumber(), name.value, choice()?.name);
        if (version !== generation || !dialog.open) return;
        draft = candidate;
        url.value = draft.url;
        copy.disabled = false;
        feedback.textContent = "Becomes active when you save.";
      } catch (error) {
        if (version !== generation) return;
        feedback.textContent = saving ? "" : error.message;
        if (saving) throw error;
      }
      regenerate.hidden = !!name.value;
      return;
    }
    const address = exposure ? exposure.url : validPort && choice()?.url_template?.replace("{port}", String(portNumber()));
    link.hidden = audience.value !== "link" || !address;
    url.value = address || "";
    feedback.textContent = "";
  }
  copy.onclick = async () => {
    try { await navigator.clipboard.writeText(url.value); feedback.textContent = "Link copied."; }
    catch { url.focus(); url.select(); feedback.textContent = "Copy the selected URL."; }
  };
  name.addEventListener("input", () => {
    ++generation;
    draft = null;
    url.value = "";
    copy.disabled = true;
    feedback.textContent = "";
  });
  name.addEventListener("change", preview);
  audience.addEventListener("change", preview);
  port.addEventListener("input", preview);
  route.addEventListener("change", preview);
  preview();
  (exposure ? audience : port).focus();
  return dialog;
}
