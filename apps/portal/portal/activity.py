"""Best-effort operational counters. Request handlers never wait for storage."""

import asyncio
import logging
import time
from uuid import uuid4

BUCKET = 300
WINDOW = 86400
MAX_KEYS = 10000


class Activity:
    def __init__(self, metadata):
        self.metadata = metadata
        self.writer = str(uuid4())
        self.rows = {}
        self.dirty = set()
        self.stopping = asyncio.Event()
        self.incomplete_until = 0

    def record(self, sandbox_id, channel, *, actor=None, exposure="", error=False):
        now = time.time()
        bucket = int(now // BUCKET) * BUCKET
        key = (str(sandbox_id), channel, exposure, bucket)
        if key not in self.rows and len(self.rows) >= MAX_KEYS:
            self.incomplete_until = now + WINDOW
            return
        row = self.rows.setdefault(
            key,
            dict(
                sandbox_id=str(sandbox_id),
                channel=channel,
                exposure=exposure,
                bucket=bucket,
                writer=self.writer,
                total=0,
                errors=0,
            ),
        )
        row.update(observed=int(now * 1000), actor=actor)
        row["total"] += 1
        row["errors"] += int(error)
        self.dirty.add(key)

    async def flush(self):
        if not self.dirty:
            return
        keys, self.dirty = self.dirty, set()
        rows = [self.rows[key].copy() for key in sorted(keys)]
        try:
            await asyncio.to_thread(self.metadata.save_activity, rows)
        except Exception:
            self.dirty.update(keys)
            self.incomplete_until = time.time() + WINDOW
            logging.getLogger(__name__).warning("activity_publish_failed")
        expired = time.time() - BUCKET
        for key in list(self.rows):
            if key[-1] < expired and key not in self.dirty:
                del self.rows[key]

    async def publish(self):
        while not self.stopping.is_set():
            try:
                await asyncio.wait_for(self.stopping.wait(), 5)
            except TimeoutError:
                pass
            await self.flush()

    def summaries(self, records):
        return self.metadata.activity_summaries(
            [str(record.id) for record in records], int(time.time())
        )
