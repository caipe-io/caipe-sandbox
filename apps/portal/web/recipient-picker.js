let nextList = 0;

export function attachRecipientPicker(input, search) {
  if (!search || input.hasAttribute("aria-controls")) return;
  const wrapper = document.createElement("span");
  wrapper.className = "recipient-picker";
  const list = document.createElement("span");
  list.className = "recipient-options";
  list.id = "recipient-suggestions-" + ++nextList;
  list.setAttribute("role", "listbox");
  list.setAttribute("aria-label", "Matching CAIPE users");
  input.before(wrapper);
  wrapper.append(input, list);
  input.setAttribute("role", "combobox");
  input.setAttribute("aria-autocomplete", "list");
  input.setAttribute("aria-controls", list.id);
  input.autocomplete = "off";
  input.placeholder = "Search by name or enter an email";

  let timer, request;
  let active;
  function clear() {
    clearTimeout(timer);
    request?.abort();
    active = -1;
    list.hidden = true;
    list.replaceChildren();
    input.setAttribute("aria-expanded", "false");
    input.removeAttribute("aria-activedescendant");
  }
  clear();

  function select(option) {
    const emails = input.multiple ? input.value.split(",").slice(0, -1) : [];
    input.value = [...emails.map(email => email.trim()), option.dataset.email].join(", ");
    clear();
    input.focus();
    input.dispatchEvent(new Event("change", {bubbles:true}));
  }

  input.addEventListener("input", () => {
    clear();
    const parts = input.multiple ? input.value.split(",") : [input.value];
    const query = parts.pop().trim();
    if (query.length < 2) return;
    const selected = new Set(parts.map(email => email.trim().toLowerCase()));
    const current = request = new AbortController();
    timer = setTimeout(async () => {
      try {
        const people = await search(query, current.signal);
        if (current.signal.aborted || !input.isConnected || input.disabled) return;
        for (const {email, name} of people) {
          if (selected.has(email.toLowerCase())) continue;
          selected.add(email.toLowerCase());
          const option = document.createElement("span");
          option.setAttribute("role", "option");
          option.setAttribute("aria-selected", "false");
          option.id = list.id + "-" + list.childElementCount;
          option.dataset.email = email;
          option.textContent = name ? name + " · " + email : email;
          option.onmousedown = e => e.preventDefault();
          option.onclick = e => { e.preventDefault(); select(option); };
          list.append(option);
        }
        list.hidden = !list.childElementCount;
        input.setAttribute("aria-expanded", String(!list.hidden));
      } catch {
        // Manual email entry works when the directory is unavailable.
      }
    }, 250);
  });
  input.addEventListener("blur", clear);
  input.addEventListener("keydown", event => {
    if (list.hidden) return;
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      clear();
    } else if (event.key === "Enter" && active >= 0) {
      event.preventDefault();
      select(list.children[active]);
    } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      const last = list.childElementCount - 1;
      active = event.key === "ArrowDown" ? Math.min(last, active + 1) : active <= 0 ? last : active - 1;
      for (const option of list.children) option.setAttribute("aria-selected", String(option === list.children[active]));
      const option = list.children[active];
      input.setAttribute("aria-activedescendant", option.id);
      option.scrollIntoView({block:"nearest"});
    }
  });
  return clear;
}
