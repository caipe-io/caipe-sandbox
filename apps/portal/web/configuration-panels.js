import { icon } from "./icons.js";

export function panelsForPlacement(panels, placement) {
  return panels.filter(item => !item.placements || item.placements.includes(placement));
}

// A panel is mounted once per editor session. Both entry points use this host.
export function openPanels(dialog, row, panels, initial, grouped = false) {
  panels = panelsForPlacement(panels, grouped ? "configuration" : "overflow");
  const panel = panels.find((entry) => entry.id === initial);
  if (!panel) throw new Error("This configuration panel is unavailable");
  const session = Symbol();
  const content = dialog.querySelector("[data-integration-content]");
  const nav = dialog.querySelector("[data-panel-nav]");
  const select = nav.querySelector("select");
  const mounted = new Map();
  dialog.panelSession = session;
  const current = () => dialog.open && dialog.panelSession === session;
  content.replaceChildren();
  select.replaceChildren(
    ...panels.map((item) => new Option(item.title, item.id)),
  );
  nav.hidden = !grouped;
  const close = () => {
    if (
      [...mounted.values()].every(
        (item) => item.controller?.canClose?.() !== false,
      )
    )
      dialog.close();
  };
  dialog.querySelector("[data-integration-close]").onclick = close;
  dialog.oncancel = (e) => {
    e.preventDefault();
    close();
  };
  dialog.addEventListener(
    "close",
    () => {
      for (const item of mounted.values()) item.controller?.dispose?.();
      nav.hidden = true;
    },
    { once: true },
  );
  async function activate(entry) {
    select.value = entry.id;
    dialog.querySelector("[data-integration-title]").textContent = grouped
      ? "Edit configuration"
      : entry.title;
    dialog.querySelector("[data-integration-logo]").innerHTML = icon(
      entry.icon,
    );
    for (const [id, item] of mounted) item.root.hidden = id !== entry.id;
    if (mounted.has(entry.id)) return;
    const root = document.createElement("section");
    root.setAttribute("aria-label", entry.title);
    content.append(root);
    const item = { root };
    mounted.set(entry.id, item);
    try {
      item.controller = await entry.mount({
        root,
        dialog,
        current,
        row,
        placement: grouped ? "configuration" : "overflow",
      });
      if (!current()) item.controller?.dispose?.();
    } catch (err) {
      if (current()) {
        root.replaceChildren();
        root.textContent = err.message;
        root.setAttribute("role", "alert");
      }
    }
  }
  select.onchange = () =>
    activate(panels.find((item) => item.id === select.value));
  dialog.showModal();
  return activate(panel);
}
