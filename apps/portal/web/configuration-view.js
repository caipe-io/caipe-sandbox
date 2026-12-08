import { jsonBlock, jsonDiffBlock, jsonTree } from "./json-view.js";
import { icon } from "./icons.js";
import { dateTime } from "./timestamps.js";

const esc = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (character) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        character
      ],
  );

export function sandboxConfiguration(data, sandbox) {
  const changes = data.profile_changes || {};
  const identity = (label, value) =>
    `<div><dt>${label}</dt><dd>${esc(value ?? "—")}</dd></div>`;
  const count =
    Object.keys(changes.overrides || {}).length +
    (changes.resource_override_count || 0);
  const fields = Object.entries(changes.fields || {});
  return `${
    sandbox
      ? `<dl class="configuration-identity">${identity("Name", sandbox.title)}${identity("ID", sandbox.id)}${identity("Owner", sandbox.owner)}${identity("Namespace", sandbox.namespace)}</dl>
    <details><summary>More details</summary><dl class="configuration-details">${identity("Namespace owner", sandbox.namespace_owner)}${identity("Created", dateTime(sandbox.created_at))}${identity("Updated", dateTime(sandbox.updated_at))}${identity("CPU limit (cores)", sandbox.allocation?.cpu_limit_millicores / 1000 || undefined)}${identity("Memory limit (GiB)", sandbox.allocation?.memory_limit_mib / 1024 || undefined)}${identity("Storage (GiB)", sandbox.allocation?.workspace_gib)}${identity("Profile revision", data.creation?.revision)}</dl></details>`
      : ""
  }
    <div class="configuration-profile"><strong>Profile · ${esc(data.profile?.title || "Unavailable")}</strong><p class="hint">Profiles are recommended and enforced configuration set by your admin</p></div>
    <p>${changes.updated ? "Profile update available" : changes.latest_revision ? "Profile up to date" : "Latest profile unavailable"} · ${count} override${count === 1 ? "" : "s"}</p>
    ${changes.updated && changes.policy_changed ? '<p class="hint">The latest profile changes administrator limits or editable fields.</p>' : ""}
    ${changes.updated ? `<button data-adopt-profile ${data.can_edit_profile && sandbox?.state === "Suspended" && !changes.blocked ? "" : "disabled"}>Sync</button><button type="button" class="secondary" data-cancel-adopt hidden>Cancel</button><p class="policy-notice" data-confirm-adopt hidden>Confirm sync? Please check the diff below. Valid overrides and the current resource allocation will be kept.</p><p class="hint">${esc(changes.blocked || (sandbox?.state !== "Suspended" ? "Please turn off microVM to sync" : ""))}</p>` : ""}
    <div class="configuration-heading"><h3>Profile options</h3>${sandbox ? '<button type="button" class="secondary" data-edit-panels>Edit</button>' : ""}</div>
    <dl class="configuration-details">${fields.map(([key, field]) => identity(field.schema.title || key, `${JSON.stringify(Object.hasOwn(changes.overrides, key) ? changes.overrides[key] : field.inherited)} · ${Object.hasOwn(changes.overrides, key) ? "Overridden" : "Inherited"}`)).join("")}</dl>
    ${data.capabilities?.resize === false ? '<p class="hint">Resources are set at creation. This backend does not support resizing existing micro VMs.</p>' : ""}
    <p class="hint" data-configuration-result role="status" hidden></p>
    <div class="configuration-heading"><h3>Current sandbox configuration</h3></div>
    <div class="configuration-actions"><label><input type="checkbox" data-compare-profile ${changes.latest ? "" : "disabled"}> Compare with profile</label><label><input type="checkbox" data-compact checked> Compact</label></div>
    ${data.configuration_drift && data.can_sync ? '<button type="button" data-sync-configuration class="secondary">Reapply saved configuration</button>' : ""}
    ${data.configuration_drift && data.native_configuration ? `<details class="sandbox-failure" open><summary>Provider settings differ from this configuration</summary><p>The saved configuration is unchanged. Review these differences before making further changes.</p>${jsonDiffBlock({ spec: data.native_configuration.spec, labels: data.native_configuration.metadata?.labels, annotations: data.native_configuration.metadata?.annotations }, { spec: data.desired.spec, labels: data.desired.metadata?.labels, annotations: data.desired.metadata?.annotations }, { beforeLabel: "Actual configuration", afterLabel: "Saved configuration" })}</details>` : ""}
    ${data.observation_error ? `<p class="hint" role="status">${esc(data.observation_error)}. Showing the saved configuration.</p>` : ""}
    <div data-effective-configuration>${jsonTree(data.desired)}</div>`;
}

export function paintConfiguration(root, data) {
  const compare = root.querySelector("[data-compare-profile]").checked;
  const compact = root.querySelector("[data-compact]").checked;
  const changes = data.profile_changes;
  root.querySelector("[data-effective-configuration]").innerHTML =
    compare && changes?.latest
      ? jsonDiffBlock(changes.current, changes.latest, {
          beforeLabel: "Current sandbox configuration",
          afterLabel: `Latest ${data.profile?.title || ""} profile`,
          compact,
        })
      : compact
        ? jsonTree(data.desired)
        : jsonBlock(data.desired);
}

export function profileDetails(profile) {
  const resources =
    profile.definition?.admin?.resources || profile.definition?.ui?.resources;
  const editable = resources
    ? `<h3>Editable resources</h3><p class="hint">Defaults and ranges are defined in admin.resources. ${profile.capabilities?.resize === false ? "CPU and memory: at creation." : "CPU and memory: at creation or while suspended."} ${profile.capabilities?.storage_source === "platform" ? "Disk size is set by the platform." : "Disk: at creation only."} The API validates profile bounds and platform controls.</p>`
    : "";
  return `<p>${esc(profile.description)}</p><dl class="profile-metadata"><dt>Profile ID</dt><dd><code>${esc(profile.id)}</code></dd><dt>Revision</dt><dd><code>${esc(profile.revision)}</code></dd></dl>${editable}${jsonBlock(profile.definition)}`;
}
