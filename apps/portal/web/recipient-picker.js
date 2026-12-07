// Native email completion supports a single recipient and comma-separated recipients.
let nextList = 0;
export function attachRecipientPicker(input, search) {
  if (!search || input.list) return;
  const list = document.createElement("datalist");
  list.id = "recipient-suggestions-" + ++nextList;
  input.setAttribute("list", list.id);
  input.placeholder = "Search by name or enter an email";
  input.after(list);
  let timer;
  let request;
  function clear() {
    clearTimeout(timer);
    request?.abort();
    list.replaceChildren();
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
          const option = document.createElement("option");
          option.value = email;
          if (name) option.label = name;
          list.append(option);
        }
      } catch {
        // Manual email entry works when the directory is unavailable.
      }
    }, 250);
  });
  return clear;
}
