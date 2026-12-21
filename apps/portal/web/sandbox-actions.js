import { canRestart, canUpdateRestart } from "./restarts.js";
import { esc } from "./escape.js";
import { icon } from "./icons.js";
import { failedCreation } from "./error-view.js";
import { namespaceSharingLabel } from "./sharing-dialog.js";
import { mcpAction } from "./mcp-view.js";

export function actionTrigger(s,admin) {
  return `<button type="button" class="secondary sandbox-actions" data-action="sandbox-menu" data-id="${esc(s.id)}"
    ${admin ? `data-namespace="${esc(s.namespace)}"` : ""}
    aria-label="${admin ? "More actions for "+esc(s.title) : "Sandbox actions"}" popovertarget="admin-row-actions" aria-controls="admin-row-actions" aria-expanded="false">
    Actions${icon("chevron")}</button>`;
}

function contents(s,{admin,canMcp,mcp,integrations,busy}) {
  const namespace = admin ? `data-namespace="${esc(s.namespace)}"` : "";
  const attrs = `data-id="${esc(s.id)}" ${namespace}`;
  const item = (name,label,glyph,disabled=false,extra="") =>
    `<button class="secondary ${extra}" type="button" data-action="${admin && name !== "activity" ? "admin-" : ""}${name}"
    ${attrs} ${disabled || busy ? "disabled" : ""}>${icon(glyph)}${esc(label)}</button>`;
  const running = s.state === "Running";
  const shell = admin || s.can_shell;
  const start = s.state === "Suspended" || s.capabilities?.start;
  const blocked = s.disabled && !admin;
  const cancel = failedCreation(s) && s.operation.creation_rejected;
  const retry = s.operation && !cancel && (s.operation.kind !== "restart" || s.operation.state === "needs_attention") && (!s.operation.update_id ||
    (s.operation.state === "needs_attention" && (admin || s.operation.retryable)));
  const common = [
    shell && item("terminal","Open terminal","terminal",!running || s.disabled),
    s.can_view_activity && item("activity","Activity & traffic","activity"),
    item("configuration","View/Edit configuration","file"),
    integrations(s,attrs), mcpAction(s,mcp,canMcp,namespace),
    shell && item("workspace","Startup & services","code",!running || blocked),
  ];
  const manage = admin ? [
    item("control","Controls & message","settings"),
    s.owner && item("user","User restrictions","shield"),
    item("namespace-lock",s.namespace_locked ? "Unlock namespace" : "Lock namespace",s.namespace_locked ? "unlock" : "lock")
  ] : [
    s.can_share && item("sharing",namespaceSharingLabel,"share",blocked),
    s.can_manage && item("resources","Edit CPU / memory","settings",
      blocked || !s.allocation || s.state!=="Suspended" || s.operation || s.capabilities?.resize === false),
    s.profile_options && item("profile-options","Edit other options","settings",blocked || !s.can_manage),
  ];
  const lifecycle = admin || s.can_manage ? [
    retry && item("retry",s.operation.update_id ? "Retry update" : "Retry operation","refresh",blocked),
    !cancel && item("update-restart","Update & Restart","refresh",!canUpdateRestart(s),"attention"),
    !cancel && item("restart","Restart","refresh",!canRestart(s),"attention"),
    !cancel && item(start ? "resume" : "suspend",s.capabilities?.start ? "Start" : start ? "Resume" : "Suspend","power",
      s.operation || blocked || (start ? s.disabled : !["Running","Error"].includes(s.state) || s.capabilities?.suspend === false),
      start ? "" : "attention"),
    admin && item("restriction",s.admin_control?.disabled ? "Re-enable" : "Disable","shield",!!s.operation,s.admin_control?.disabled ? "" : "attention"),
    item("delete",failedCreation(s) ? "Cancel creation" : "Delete sandbox","trash",s.state==="Deleting" || blocked,"remove-sandbox"),
  ] : [];
  return `<strong>${esc(s.title)}</strong>` + [common,manage,lifecycle]
    .map(group => group.filter(Boolean).join("")).filter(Boolean).join("<hr>");
}

export function actionsMenu(menu,config) {
  let key, identity, markup;
  const rowKey = ({dataset:{namespace,id}}) => namespace ? namespace+"/"+id : id;
  function anchor() {
    return [...document.querySelectorAll(".sandbox-actions")].find(el => rowKey(el) === key);
  }
  function position(button) {
    const rect = button.getBoundingClientRect();
    if (rect.top >= innerHeight || rect.bottom <= 0) return menu.hidePopover();
    const margin = 8, gap = 6;
    menu.style.maxHeight = "";
    const width = menu.offsetWidth, height = menu.offsetHeight;
    const above = rect.top-gap-margin, below = innerHeight-rect.bottom-gap-margin;
    let left = Math.max(margin,Math.min(rect.right-width,innerWidth-width-margin));
    let top;
    // Keep the trigger clickable even in a short embedded viewport.
    if (height > Math.max(above,below) && (rect.left >= width+gap+margin || innerWidth-rect.right >= width+gap+margin)) {
      left = rect.left >= width+gap+margin ? rect.left-width-gap : rect.right+gap;
      top = Math.max(margin,Math.min(rect.top,innerHeight-height-margin));
    } else {
      menu.style.maxHeight = Math.max(0,above,below)+"px";
      top = below >= height || below >= above ? rect.bottom+gap : rect.top-menu.offsetHeight-gap;
    }
    menu.style.left = left+"px";
    menu.style.top = top+"px";
  }
  menu.addEventListener("keydown",event => {
    if (event.key === "Escape") {
      event.preventDefault();
      menu.hidePopover();
      anchor()?.focus();
    }
  });
  menu.ontoggle = () => anchor()?.setAttribute("aria-expanded",String(menu.matches(":popover-open")));
  function sync() {
    if (!menu.matches(":popover-open")) return;
    const button = anchor();
    const row = config.rows.get(key);
    if (!button || !row || row.uid !== identity) return menu.hidePopover();
    const updated = contents(row,config.options(row));
    if (markup !== updated) return menu.hidePopover();
    button.setAttribute("aria-expanded","true");
    position(button);
  }
  window.addEventListener("resize",sync);
  document.addEventListener("scroll",event => {
    if (!menu.contains(event.target)) sync();
  },true);
  return {sync,open(button) {
    const next = rowKey(button);
    if (menu.matches(":popover-open")) {
      anchor()?.setAttribute("aria-expanded","false");
      menu.hidePopover();
      if (key === next) return button.focus({preventScroll:true});
    }
    key = next;
    const row = config.rows.get(key);
    if (!row) return;
    identity = row.uid;
    markup = contents(row,config.options(row));
    menu.innerHTML = markup;
    menu.showPopover();
    button.setAttribute("aria-expanded","true");
    menu.scrollTop = 0;
    position(button);
    menu.querySelector("button:enabled")?.focus({preventScroll:true});
  }};
}
