export function filterSandboxes(rows, query = "", linkPorts = false) {
  const search = query.trim().toLowerCase();
  return rows.filter(sandbox => {
    return (!linkPorts || linkPortCount([sandbox]) > 0) && [sandbox.title, sandbox.id, sandbox.native_id, sandbox.namespace, sandbox.owner, sandbox.profile?.id, sandbox.profile?.title, sandbox.profile?.revision]
      .some(value => String(value || "").toLowerCase().includes(search));
  });
}

export function linkPortCount(rows) {
  return rows.reduce((total, row) => total + (row.exposed_ports || []).filter(port => port.mode === "link").length, 0);
}
