---
title: Emergency access lockdown
---

Before GA, rehearse on a disposable deployment. Record each ingress class, portal and MCP host, app host pattern, alternate gateway, GitOps application, autoscaler, and the on-call owner who can deny requests and terminate existing connections at each edge. Keep these deployment-specific details in the private incident runbook.

| Incident scope | Operator action | Evidence of containment |
| --- | --- | --- |
| One app | Deny the exact host on every serving edge. Remove its port in **All sandboxes → Actions → Expose ports and apps**. Terminate existing upgraded connections using the edge procedure. | A previously open WebSocket stops exchanging messages. Both fresh and authenticated requests fail. A sibling port stays available. |
| All inbound access | Deny portal, MCP and app traffic at every public and internal edge. Set portal replicas to zero in the owning deployment configuration and coordinate autoscaling and GitOps reconciliation. | Zero portal pods and ready Service endpoints. Established terminal and app sockets stop exchanging data, and new portal, MCP and preview requests fail from each affected network. |
| Workload activity or outbound traffic | Coordinate provider suspension, verified egress isolation and credential revocation with workload and network owners. Preserve workspace volumes and audit evidence. | Independent observers confirm the workload has stopped or the destination no longer receives traffic. |

Use the verified cluster context and namespace. Record the original replica count, desired-state revision and edge configuration before making changes. Watch pods through their termination grace period. A requested scale-down or a login redirect alone cannot confirm closure. Portal shutdown also stops revocation workers. Background commands may keep running in sandboxes until their own deadline.

## Restore access

Keep the edge deny active while restoring the previous replica count. Check portal readiness, schema compatibility and reconciliation. Test that revoked ports remain inaccessible, then use a scoped canary to check an authorized private port and an anonymous port on each intended class. Reopen traffic in stages and monitor errors, terminal counts, link sharing and audit delivery.

Record the operator, UTC times, routes, change IDs and probe results. Before release, time one single-app takedown and a full closure and restoration, including connections established before the incident.
