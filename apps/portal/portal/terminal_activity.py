"""Count attached browser terminals without retaining session or user details."""

import asyncio
import logging
from collections import Counter

HEARTBEAT_SECONDS = 5
FRESH_SECONDS = 4 * HEARTBEAT_SECONDS


class TerminalActivity:
    def __init__(self, store, settings):
        self.store = store
        self.settings = settings
        self.counts = Counter()
        self.stopping = asyncio.Event()

    def attach(self, sandbox_id):
        self.counts[sandbox_id] += 1

    def detach(self, sandbox_id):
        self.counts[sandbox_id] -= 1
        if not self.counts[sandbox_id]:
            del self.counts[sandbox_id]

    async def publish(self):
        if not self.settings.pod_uid or not self.settings.replica_selector:
            return
        while True:
            try:
                await asyncio.to_thread(
                    self.store.metadata.publish_terminal_counts,
                    self.settings.pod_uid,
                    dict(self.counts),
                    FRESH_SECONDS,
                )
            except Exception:
                logging.getLogger(__name__).warning("terminal_snapshot_write_unavailable")
            if self.stopping.is_set():
                return
            try:
                await asyncio.wait_for(self.stopping.wait(), HEARTBEAT_SECONDS)
            except TimeoutError:
                pass

    def summary(self):
        unavailable = dict(coverage="unavailable", total=None, observed_at=None)
        if not self.settings.replica_selector or not self.settings.pod_uid:
            return unavailable, {}
        try:
            pods = self.store.integrations.catalog.core.list_namespaced_pod(
                self.settings.portal_namespace,
                label_selector=self.settings.replica_selector,
                _request_timeout=3,
            )
            expected = {
                pod.metadata.uid for pod in pods.items
                if pod.status.phase not in {"Failed", "Succeeded"}
            }
        except Exception:
            logging.getLogger(__name__).warning("terminal_roster_unavailable")
            expected = set()
        verified_roster = self.settings.pod_uid in expected
        if not verified_roster:
            # Only this replica is known to be alive if discovery is unavailable.
            expected = {self.settings.pod_uid}
        try:
            snapshots = self.store.metadata.fresh_terminal_counts(FRESH_SECONDS)
            counts = Counter()
            observed = []
            for uid, timestamp, values in snapshots:
                if uid in expected:
                    counts.update(values)
                    observed.append(timestamp)
            if not observed:
                return unavailable, {}
            return dict(
                coverage="complete" if verified_roster and len(observed) == len(expected) else "partial",
                total=counts.total(),
                observed_at=min(observed),
            ), counts
        except Exception:
            logging.getLogger(__name__).warning("terminal_snapshot_read_unavailable")
            return unavailable, {}
