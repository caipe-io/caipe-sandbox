import { integrationStateLabel } from "./integration-badges.js";

function escape(value) {
  return String(value).replace(/[&<>"']/g, c => ({"&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"}[c]));
}

export function integrationSummary({providers, profiles, sandboxes, mcp}) {
  const entries = new Map();
  function entry(id, title, configuration) {
    if (!entries.has(id)) entries.set(id, {title, configuration, count:0, states:new Map(), issues:[]});
    return entries.get(id);
  }

  const byProvider = new Map();
  for (const provider of providers) {
    const offered = profiles.filter(profile => profile.provider === provider.key);
    const configuration = offered.length ? offered.map(profile => profile.title).join(", ") : "No offered profiles";
    const summary = entry("provider/" + provider.key, provider.title, configuration);
    byProvider.set(provider.key, {summary, badgeId:provider.badge_id});
  }
  const panelProfiles = new Map();
  for (const profile of profiles) {
    for (const panel of profile.integrations || []) {
      if (panel.id === byProvider.get(profile.provider)?.badgeId) continue;
      if (!panelProfiles.has(panel.id)) panelProfiles.set(panel.id, {title:panel.title, profiles:[]});
      panelProfiles.get(panel.id).profiles.push(profile.title);
    }
  }
  for (const [id, panel] of panelProfiles) {
    entry("integration/" + id, panel.title, panel.profiles.join(", "));
  }

  const access = entry("access/mcp", "MCP", mcp?.enabled ? "Enabled on this deployment" : "Disabled on this deployment");

  for (const sandbox of sandboxes) {
    const reports = new Map();
    const provider = byProvider.get(sandbox.provider);
    if (provider) {
      // A provider badge carries admission evidence. Otherwise report the VM lifecycle.
      reports.set(provider.summary, provider.badgeId ? "Status unavailable" : "VM " + sandbox.state.toLowerCase());
    }
    if (!provider && sandbox.provider) {
      reports.set(entry("provider/" + sandbox.provider, sandbox.provider, "Provider unavailable"), "Status unavailable");
    }
    const badges = sandbox.integrations || [];
    for (const badge of badges) {
      const summary = provider?.badgeId === badge.id
        ? provider.summary : entry("integration/" + badge.id, badge.title, badge.layer);
      reports.set(summary, integrationStateLabel(badge.state));
    }
    for (const panel of sandbox.control_panels || []) {
      if (panel.id === provider?.badgeId || badges.some(badge => badge.id === panel.id)) continue;
      const summary = entry("integration/" + panel.id, panel.title, "Sandbox control");
      reports.set(summary, "Panel available");
    }
    if (sandbox.mcp?.enabled) reports.set(access, "Sandbox opted in");

    for (const [summary, state] of reports) {
      summary.count++;
      summary.states.set(state, (summary.states.get(state) || 0) + 1);
      if (["Needs attention", "Status unavailable", "VM error", "VM unknown"].includes(state)) {
        summary.issues.push({id:sandbox.portal_id || sandbox.id, title:sandbox.title, state});
      }
    }
  }
  return [...entries.values()];
}

function reportedStatus({states, issues}) {
  const counts = [...states].map(([label, total]) =>
    `<span>${escape(label)} <b>${total}</b></span>`
  ).join("");
  const summary = `<div class="integration-counts">${counts || "No observations"}</div>`;
  if (!issues.length) return summary;

  const affected = issues.map(issue => `<li>
    <button type="button" class="secondary" data-find-sandbox="${escape(issue.id)}">${escape(issue.title)}</button>
    ${escape(issue.state)}</li>`).join("");
  return `${summary}<details><summary>Inspect affected sandboxes (${issues.length})</summary><ul>${affected}</ul></details>`;
}

export function adminIntegrations(data, refreshed) {
  const rows = integrationSummary(data).map(row => `<tr>
    <th scope="row">${escape(row.title)}</th>
    <td>${escape(row.configuration)}</td><td>${row.count}</td>
    <td>${reportedStatus(row)}</td>
  </tr>`).join("");
  return `<p class="hint">All sandboxes · Inventory as of ${escape(refreshed)}. Configured and opted-in states describe settings.</p>
    <div class="integration-summary"><table><thead><tr>
      <th>Integration</th><th>Profile or configuration</th><th>Sandboxes</th><th>Reported status</th>
    </tr></thead><tbody>${rows}</tbody></table></div>`;
}
