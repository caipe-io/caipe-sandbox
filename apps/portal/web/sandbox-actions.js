import { esc } from "./escape.js";
import { icon } from "./icons.js";
import { failedCreation } from "./error-view.js";
import { namespaceSharingLabel } from "./sharing-dialog.js";
import { mcpAction } from "./mcp-view.js";

export function actionTrigger(s,admin) {
  return `<button type="button" class="secondary sandbox-actions" data-action="sandbox-menu" data-id="${esc(s.id)}"
    ${admin ? `data-namespace="${esc(s.namespace)}"` : ""}
    aria-label="${admin ? "More actions for "+esc(s.title) : "Sandbox actions"}" aria-controls="admin-row-actions" aria-expanded="false">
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
  const retry = s.operation && !cancel && (!s.operation.update_id ||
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
  let key, trigger, identity, markup;
  function anchor() {
    return [...document.querySelectorAll(".sandbox-actions")].find(el => el.dataset.id === trigger);
  }
  function position(button) {
    const rect = button.getBoundingClientRect();
    menu.style.left = Math.max(8,Math.min(rect.right-menu.offsetWidth,innerWidth-menu.offsetWidth-8))+"px";
    menu.style.top = (rect.bottom + 5 + menu.offsetHeight <= innerHeight ? rect.bottom + 5 :
      Math.max(8,rect.top-menu.offsetHeight-5)) + "px";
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
  return {sync,open(button) {
    const {namespace,id} = button.dataset;
    key = namespace ? namespace+"/"+id : id;
    const row = config.rows.get(key);
    if (!row) return;
    identity = row.uid;
    trigger = id;
    markup = contents(row,config.options(row));
    menu.innerHTML = markup;
    menu.showPopover();
    position(button);
    menu.querySelector("button:enabled")?.focus({preventScroll:true});
  }};
}
