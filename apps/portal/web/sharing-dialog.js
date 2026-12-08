import { icon } from "./icons.js";
import { attachRecipientPicker } from "./recipient-picker.js";

export const namespaceSharingLabel = "Share sandbox";

export function namespaceSharingBadge(row, attributes) {
  if (!row.namespace_shared) return "";
  const style = 'class="machine-feature-badge sandbox-shared-badge"';
  const label = `${icon("people")}Sandbox shared`;
  if (!row.can_share) return `<span ${style} title="This namespace has collaborators">${label}</span>`;
  return `<button type="button" ${style} data-action="sharing" ${attributes} aria-haspopup="dialog" title="Manage namespace sharing">${label}</button>`;
}

export function openNamespaceSharing(sandbox, siblings, url, searchPeople, save) {
  const members = new Map(Object.entries(sandbox.sharing || {}));
  return openSharing({
    title: namespaceSharingLabel, namespace: sandbox.namespace, sandboxes: siblings.map(row => row.title),
    url, searchPeople, members, mode: members.size ? "people" : "private",
    save: (mode, people) => save(mode === "people" ? Object.fromEntries(people) : {}),
  });
}

export function openPortSharing(exposure, searchPeople, save) {
  const {mode, people} = exposure.sharing || {mode:"private", people:[]};
  return openSharing({
    title: `Sharing for :${exposure.port}`, url: exposure.url, searchPeople, mode,
    members: new Map(people.map(email => [email, "view"])),
    save: (audience, members) => save({mode:audience, people:audience === "people" ? [...members.keys()] : []}),
  });
}

function openSharing({title, namespace, sandboxes, url, searchPeople, mode, members, save}) {
  const dialog = document.getElementById("sharing-template").content.firstElementChild.cloneNode(true);
  const find = selector => dialog.querySelector(selector);
  const form = find("form");
  const {mode:audience, email, access} = form.elements;
  const list = find(".sharing-members");
  const error = find("[role=alert]");
  const close = find("[data-close-dialog]");
  const isNamespace = namespace !== undefined;
  const hadCollaborators = members.size > 0;
  let saving = false;

  find("h2").textContent = title;
  find("[data-icon=close]").innerHTML = icon("close");
  find("[data-audience]").textContent = isNamespace ? "Who can access this namespace?" : "Who can open this app?";
  find("[data-role]").hidden = !isNamespace;
  if (isNamespace) {
    audience.querySelector('[value="link"]').remove();
    audience.options[0].textContent = "No collaborators";
    find("aside").hidden = false;
    find("[data-namespace]").textContent = namespace;
    find("[data-sandboxes]").textContent = sandboxes.join(" · ");
  }
  audience.value = mode;
  if (url) {
    const link = find("a");
    link.href = url;
    link.textContent = url;
  } else find("[data-link]").hidden = true;

  const clearPicker = attachRecipientPicker(email, searchPeople);
  function showAudience() {
    clearPicker?.();
    error.hidden = true;
    const named = audience.value === "people";
    find("[data-people]").hidden = !named;
    email.disabled = !named;
    if (isNamespace) {
      find("[data-description]").textContent = named ? "Collaborators must sign in to the portal."
        : hadCollaborators ? "Saving removes all collaborator grants in this namespace." : "No one has been added as a collaborator.";
    } else {
      const descriptions = {
        private: "Only you can open this app.",
        people: "Recipients must sign in. This grants access to this app only.",
        link: "Anyone who can reach this URL can use the app without signing in.",
      };
      find("[data-description]").textContent = descriptions[audience.value];
    }
  }

  function renderPeople() {
    list.replaceChildren();
    for (const [address, role] of members) {
      const row = document.createElement("li");
      const name = document.createElement("span");
      name.className = "recipient-address";
      name.textContent = address;
      row.append(name);
      if (isNamespace) {
        const field = access.closest(".select-field").cloneNode(true);
        const roles = field.querySelector("select");
        roles.removeAttribute("name");
        roles.setAttribute("aria-label", `Access for ${address}`);
        roles.value = role;
        roles.onchange = () => members.set(address, roles.value);
        row.append(field);
      }
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "secondary button-compact";
      remove.textContent = "Remove";
      remove.setAttribute("aria-label", `Remove ${address}`);
      remove.onclick = () => { members.delete(address); renderPeople(); email.focus(); };
      row.append(remove);
      list.append(row);
    }
  }

  function addPerson() {
    email.required = true;
    const valid = email.reportValidity();
    email.required = false;
    if (!valid) return false;
    for (const value of email.value.split(",")) {
      const address = value.trim().toLowerCase();
      if (!members.has(address)) members.set(address, access.value);
    }
    email.value = "";
    clearPicker?.();
    error.hidden = true;
    renderPeople();
    email.focus();
    return true;
  }

  audience.onchange = showAudience;
  find("[data-add-person]").onclick = addPerson;
  close.onclick = find("[data-cancel]").onclick = () => dialog.close();
  dialog.oncancel = event => { if (saving) event.preventDefault(); };
  form.onsubmit = async event => {
    event.preventDefault();
    if (saving) return;
    if (audience.value === "people" && (email.value || !members.size) && !addPerson()) return;
    saving = true;
    const controls = [...form.querySelectorAll("button, input, select")].filter(control => !control.disabled);
    controls.forEach(control => { control.disabled = true; });
    error.hidden = true;
    try {
      await save(audience.value, members);
      dialog.close();
    } catch (err) {
      error.textContent = err.message;
      error.hidden = false;
    } finally {
      saving = false;
      controls.forEach(control => { control.disabled = false; });
    }
  };
  dialog.addEventListener("close", () => { clearPicker?.(); dialog.remove(); }, {once:true});
  document.body.append(dialog);
  renderPeople();
  showAudience();
  dialog.showModal();
  audience.focus();
  return dialog;
}
