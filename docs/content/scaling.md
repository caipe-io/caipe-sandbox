---
title: Capacity and scaling
description: Scale portal replicas, bound resource use, and test terminal capacity and recovery.
---

Scale the portal and the workload fleet separately. More portal replicas add API
and terminal-forwarding capacity; they do not create more workload nodes, increase
a gateway's limits or make a single SQLite file suitable for multiple replicas.

## Portal replicas

| Concern               | SQLite                   | External PostgreSQL                                                              |
| --------------------- | ------------------------ | -------------------------------------------------------------------------------- |
| Portal replicas       | Exactly one.             | Multiple replicas share the same database.                                       |
| Application processes | One worker per Pod.      | One worker per Pod; add Pods to scale.                                           |
| Upgrade strategy      | Recreate.                | Recreate for schema changes; RollingUpdate only when the schema already matches. |
| Session configuration | One auth/session Secret. | The same auth/session Secret and identity policy across replicas.                |

Use the [PostgreSQL example values](https://github.com/caipe-io/caipe-sandbox/blob/main/apps/portal/examples/postgresql.values.yaml)
as a starting point for two replicas. Initialize/migrate the database with Recreate
before selecting RollingUpdate. Set topology-spread label selectors to your actual
Helm release name; the chart's Pod label is `app.kubernetes.io/name: <release>`.

The chart enables a PodDisruptionBudget only with multiple replicas. It helps
bound voluntary evictions, not node failure or a Deployment's own rollout;
see [Kubernetes disruption behavior](https://kubernetes.io/docs/concepts/workloads/pods/disruptions/).
Topology spread also needs enough eligible nodes. Neither setting proves high
availability of the external database or native gateway.

## Terminals and shutdown

A WebSocket stays on the portal replica that accepted it. Session streams are not
stored in SQL or handed live to another replica. Each process has:

- Async tasks for each terminal's input, output and access revalidation.
- A dedicated bounded pool for blocking terminal I/O, configured by
  `settings.terminalIoWorkers` (default **32**).
- Separate management work through Python's default executor, plus a bounded SQL
  connection pool. Management worker/pool sizing is not a second group of Pods.

The terminal worker count is not a shell-count limit: threads service blocking
calls across sessions. Measure queueing and throughput before increasing it;
more threads also consume memory and backend resources. The SQL store's default
pool is five connections per process with no overflow; additional replicas need
database connection headroom, including during migrations and rollouts.

During an orderly shutdown, readiness fails, new work is rejected and connected
terminals receive a warning/countdown. Browser notifications require user
permission. The chart defaults are:

| Value                           | Default | Purpose                                         |
| ------------------------------- | ------- | ----------------------------------------------- |
| `shutdown.propagationSeconds`   | 10      | Allow routing/readiness changes to propagate.   |
| `shutdown.drainSeconds`         | 180     | Maximum extra time for active sessions.         |
| `shutdown.serverGraceSeconds`   | 30      | Application shutdown allowance.                 |
| `terminationGracePeriodSeconds` | 240     | Must exceed the sum of the three budgets above. |

After the routing delay, the shutdown hook exits as soon as the terminating
replica confirms it is idle. It counts connecting and active terminals, MCP
requests, management writes and proxied HTTP and WebSocket traffic. Probes,
other replicas and detached sandbox jobs do not extend the wait. If the
portal cannot confirm idle, the hook waits the full budget. The outgoing
image determines shutdown behavior, so measure this on the following rollout.

The browser retries ordinary shell connections with bounded backoff. Reconnection
opens a **new shell**, without replaying commands or restoring process memory;
helpers are not automatically rerun. A node crash or forced Pod deletion may skip
the warning/drain window. A healthy second replica helps users reconnect but
does not preserve the lost stream. See [Database and persistence](metadata.md)
for the separate workload and database state boundaries.

## Limits and workload capacity

```yaml
settings:
  maxSandboxesPerUser: 5
```

This example limits each creator to five non-deleted allocations across all
namespaces/backends, including suspended and unresolved creations. The repository
default is **0**, which disables this count limit. Sharing does not transfer
ownership or move an allocation to another engineer's quota.

Also set profile/UI resource ranges, the platform `resourcePolicy`, namespace
quotas and cluster capacity budgets. Count limits do not impose an organization
spend ceiling or reclaim idle workloads. There is no general automatic idle
suspension or warm pool in the portal. Kata and ordinary containers have different
node requirements and overhead; persistent volumes still cost capacity while
compute is suspended.

## Measure before opening a larger cohort

A shell count is not an engineer count. Measure concurrent connections, terminal
throughput, queue delay, management latency, memory, native gateway behavior and
recovery under the actual ingress and cluster settings before setting capacity.
A local echo-transport benchmark cannot prove Kata/OpenShell workload capacity.
The local forwarding harness is `apps/portal/tests/test_capacity.py`. It uses two
portal processes and a disposable PostgreSQL test database with a fake transport:

```sh
cd apps/portal
uv sync --locked --extra test --no-install-project --no-build
# Set PORTAL_TEST_DATABASE_URL to a disposable PostgreSQL database first.
PORTAL_CAPACITY_BENCHMARK=1 PORTAL_CAPACITY_SHELLS=50,100,200 \
  uv run --locked --no-sync python -m pytest -q tests/test_capacity.py
```

The harness creates test state; never point it at a deployed portal database.
JSON-line results default to `/tmp/portal-capacity.jsonl`; set
`PORTAL_CAPACITY_REPORT` to choose another path. It measures forwarding and
management behavior, not real workload isolation or native-provider limits.

For deployment acceptance, stage a small number of disposable workloads through
the actual ingress and selected backend. Increase load only while latency, errors,
CPU/memory and gateway/database pressure stay within your chosen thresholds.
Include one controlled portal replacement, policy changes, lifecycle operations
and cleanup under load. Record the tested image/chart/runtime versions and
concurrency; do not turn a local benchmark result into a universal engineer limit.

## Restart or update sandboxes

Open **Actions** on your own sandbox or on a managed row in Admin. A row
action always applies only to that row. Administrators can also select up to
50 sandboxes across pages and open **Actions** in the selection bar.

| Action | Running | Suspended |
| --- | --- | --- |
| Restart | Restart with the saved profile and image | Skip |
| Update & Restart | Apply the reviewed update and restart once | Apply the update and finish suspended |
| Suspend | Stop and verify suspension | Skip |
| Resume | Skip | Start the saved configuration |

**Update & Restart** requires an available, supported update. Review the
summary and expand **Compact diff** for a single sandbox. Compatible settings
still restart a running sandbox when you choose this action. Use **Update now**
or schedule the update to apply compatible settings while it stays running.
If a profile requires OpenShell to replace the workload, it reuses the workspace.
Save work there first. Other files may be lost and startup tasks may repeat.

Review active terminals, exposed ports and owner schedules before confirming.
A stop disconnects terminals. Configure apps under **Startup & services** to
bring them back automatically. Restart keeps pending updates separate. If
an owner schedule falls due during a restart, or the final power mode changes,
the owner must review it again. An explicit update takes over a matching
schedule. Resolve conflicting schedules before updating.

The first selected eligible running sandbox acts as the canary for updates.
The controller verifies the workspace and processes one sandbox at a time.
Close the tab safely after confirmation. Reopen Admin to see progress.
**Stop remaining** releases queued entries and lets an in-flight action finish.
After a failure, resolve the reported problem and review the remaining
selection again. A restart recovery retry never requests another stop.

## Active terminals in Admin Status

The administrator inventory shows the number of attached browser terminals for each
sandbox and a fleet total across all portal pods. Searching or filtering the table
keeps the fleet total visible. Two tabs with active terminal connections count as
two terminals. A failed connection contributes zero. MCP executions have their
own lifecycle and are excluded.

Each portal pod publishes its counts every five seconds, including while draining.
The portal compares reports with pods in its deployment and ignores reports older
than 20 seconds. The observation time is the oldest contributing report. A
partial result shows the observed minimum. A VM with no observed terminals has
an unknown count until all replicas have reported. If there are no usable reports,
the view shows that counts are unavailable.

The Helm chart supplies the pod UID, release-specific selector, and permission to
list pods in the portal namespace. Upgrade to metadata revision
`0013_terminal_activity` with the schema-change procedure above. Snapshots contain
only the pod UID, timestamp, sandbox IDs, and counts.

## Activity and traffic

Open **Actions → Activity & traffic** on your own sandbox or in the administrator
inventory. Administrators can also click an activity value in the table.
Sharing a namespace, a terminal or a port does not grant access to these metrics.

- **Last interaction** shows the most recent successful browser terminal connection
  or sandbox-specific MCP tool call and its authenticated principal. A call to list
  sandboxes, an access denial and a visit to an app do not count as interactions.
- **Last 24 hours** counts terminal opens, successful MCP calls and completed
  HTTP responses from current app exposures. A page load can request several
  assets. App 5xx counts responses from the app. WebSocket traffic, edge
  failures and proxy errors are excluded. Changing a port's attachment revision
  (including editing its sharing) starts a separate traffic count.
- **Active terminals** uses the live reports described above. An open terminal
  can outlast the 24-hour window. Check coverage before a maintenance action.

Each portal process batches counts in memory for five seconds and publishes
absolute totals per replica and five-minute interval. Replaying a write does
not add duplicate counts. The rolling totals exclude buckets older than 24 hours.
A later publish removes expired buckets and activity for deleted sandboxes.
The latest terminal and MCP actor and time are retained separately while a
sandbox exists. There is no request body, raw URL, token, client address,
command or terminal output in the activity table.

Treat the totals as estimates. Counts can lag, miss a partial interval or lose
unflushed events when a replica exits abruptly. A replica reports incomplete
coverage after a local publish failure or buffer limit. Other replicas cannot
detect all gaps. Use audit events for investigations. Avoid using inactivity
alone to decide whether to restart a sandbox.
