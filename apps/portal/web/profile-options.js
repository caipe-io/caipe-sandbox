// The portal renders the same server-described fields in create and edit forms.
function element(tag, text) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  return node;
}

function control(schema, value, disabled, changed) {
  if (schema.enum || schema.type === "boolean") {
    const choices = schema.enum || [true, false];
    const wrapper = element("span");
    wrapper.className = "select-field";
    const select = element("select");
    choices.forEach((v, index) =>
      select.add(
        new Option(
          typeof v === "boolean" ? (v ? "Yes" : "No") : String(v),
          String(index),
        ),
      ),
    );
    select.selectedIndex = choices.findIndex((v) => Object.is(v, value));
    select.disabled = disabled;
    select.onchange = changed;
    wrapper.append(select);
    return { node: wrapper, read: () => choices[select.selectedIndex] };
  }
  if (schema.type === "array") {
    const node = element("div"),
      list = element("div"),
      add = element("button", "Add item");
    function append(text) {
      const row = element("div");
      row.className = "option-list-item";
      const field = control(schema.items, text, disabled, changed);
      field.node.setAttribute("aria-label", schema.title || "List item");
      const remove = element("button", "Remove");
      remove.type = "button";
      remove.className = "secondary";
      remove.disabled = disabled;
      remove.onclick = () => {
        row.remove();
        changed();
      };
      row.append(field.node, remove);
      list.append(row);
    }
    value.forEach(append);
    add.type = "button";
    add.className = "secondary";
    add.disabled = disabled;
    add.onclick = () => {
      append("");
      list.lastElementChild.querySelector("input").focus();
      changed();
    };
    node.append(list, add);
    return {
      node,
      read: () => Array.from(list.querySelectorAll("input"), (i) => i.value),
    };
  }
  const input = element("input");
  if (schema.type === "number" || schema.type === "integer") {
    input.type = "number";
    input.required = true;
    input.step = schema.type === "integer" ? "1" : "any";
    if (schema.minimum != null) input.min = schema.minimum;
    if (schema.maximum != null) input.max = schema.maximum;
  } else {
    input.type = "text";
    if (schema.minLength != null) input.minLength = schema.minLength;
    if (schema.maxLength != null) input.maxLength = schema.maxLength;
  }
  input.value = value;
  input.disabled = disabled;
  input.oninput = changed;
  return {
    node: input,
    read: () => (input.type === "number" ? input.valueAsNumber : input.value),
  };
}

export function mountProfileOptions(
  root,
  fields = {},
  overrides = {},
  { create = false, editable = false } = {},
) {
  const changed = new Map();
  root.replaceChildren();
  for (const [path, { schema, inherited, phase }] of Object.entries(fields)) {
    const locked = !create && (!editable || phase === "creation");
    const box = element("fieldset"),
      title = element("legend", schema.title || path),
      status = element("small"),
      slot = element("div");
    const reset = element("button", "Use profile value");
    reset.type = "button";
    reset.className = "secondary";
    const mark = (override) => {
      status.textContent =
        (override ? "Overridden" : "Inherited") +
        (!create && phase === "creation" ? " · Set at creation" : "");
      reset.hidden = !override || locked;
    };
    function draw(value, override) {
      const item = control(schema, value, locked, () => {
        changed.set(path, item.read);
        mark(true);
        root.dispatchEvent(new Event("input", { bubbles: true }));
      });
      const focus = item.node.matches("input")
        ? item.node
        : item.node.querySelector("select");
      if (focus) focus.setAttribute("aria-label", title.textContent);
      mark(override);
      slot.replaceChildren(item.node);
    }
    reset.onclick = () => {
      changed.set(path, () => null);
      draw(inherited, false);
      root.dispatchEvent(new Event("input", { bubbles: true }));
    };
    const overridden = Object.hasOwn(overrides, path);
    draw(overridden ? overrides[path] : inherited, overridden);
    box.append(title, status, slot);
    if (schema.description) box.append(element("p", schema.description));
    box.append(reset);
    root.append(box);
  }
  return {
    read: () =>
      Object.fromEntries(
        [...changed]
          .map(([k, read]) => [k, read()])
          .filter(([, v]) => !create || v !== null),
      ),
  };
}
