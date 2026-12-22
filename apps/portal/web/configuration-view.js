import { jsonBlock, jsonDiffBlock, jsonTree } from "./json-view.js";
import { scheduleLabel } from "./sandbox-update.js";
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
  const detail = (label, value, abbreviated = false) =>
    `<div><dt>${label}</dt><dd${abbreviated ? ` title="${esc(value ?? "—")}"` : ""}>${esc(value ?? "—")}</dd></div>`;
  const count = Object.keys(changes.overrides || {}).length + (changes.resource_override_count || 0);
  const status = scheduleLabel(data.scheduled_update) || (changes.updated ? "Sandbox update available" : changes.latest_revision ? "Profile up to date" : "Latest profile unavailable");
  const syncReason = changes.requires_replacement ? changes.update_blocked : changes.blocked;
  const identifiers = sandbox ? Object.entries({
    Name: sandbox.title, ID: sandbox.id, Owner: sandbox.owner, Namespace: sandbox.namespace,
  }) : [];
  const resizeNote = data.capabilities?.resize === false
    ? '<p class="hint">Resources are set at creation. This provider does not support resizing an existing microVM.</p>' : "";
  return `${sandbox ? `<section class="config-summary">
    <dl class="configuration-identity">${identifiers.map(([key, value]) => detail(key, value, true)).join("")}</dl>
    <details class="config-disclosure"><summary>More details</summary><dl class="configuration-details">
    ${identifiers.map(([key, value]) => detail(key, value)).join("")}
    ${detail("Namespace owner", sandbox.namespace_owner)}${detail("Created", dateTime(sandbox.created_at))}${detail("Updated", dateTime(sandbox.updated_at))}
    ${detail("CPU limit (cores)", sandbox.allocation?.cpu_limit_millicores / 1000 || undefined)}${detail("Memory limit (GiB)", sandbox.allocation?.memory_limit_mib / 1024 || undefined)}${detail("Storage (GiB)", sandbox.allocation?.workspace_gib)}${detail("Profile revision", data.creation?.revision)}
    </dl>${resizeNote}</details></section>` : resizeNote}
    <section class="config-profile-summary" aria-label="Profile">
      <div class="config-profile-row"><div class="config-profile-name"><span>Profile</span><strong>${esc(data.profile?.title || "Unavailable")}</strong></div>
        <div class="config-profile-state">
        ${changes.updated || data.scheduled_update ? `<button class="secondary button-compact config-status" data-review-update data-updated="true">${status}</button>` : `<span class="config-status">${status}</span>`}
        ${count ? `<span>${count} override${count === 1 ? "" : "s"}</span>` : ""}
        </div></div>
      <p class="hint">Profiles are recommended and enforced configuration set by your admin.</p>
      ${changes.updated && syncReason ? `<p class="config-sync-reason">${esc(syncReason)}</p>` : ""}
      ${changes.updated && changes.policy_changed ? '<p class="hint">The latest profile changes administrator limits or editable fields.</p>' : ""}
    </section>
    ${data.image_verification ? `<p class="hint">Image check · ${esc(data.image_verification === "pending" && data.requested_mode === "suspended" ? "Verification pending until resume" : data.image_verification)}</p>` : ""}
    <p class="hint" data-configuration-result role="status" hidden></p>
    <div class="configuration-heading"><h3>Current sandbox configuration</h3>
      <div class="configuration-actions"><label><input type="checkbox" data-compare-profile ${changes.latest ? "" : "disabled"}>Compare with profile</label><label><input type="checkbox" data-compact checked>Compact</label></div>
    </div>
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
          afterLabel: `Latest ${changes.latest.title || data.profile?.title || ""} profile`,
          compact,
          emptyMessage: "No changes to profile-managed configuration.",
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
