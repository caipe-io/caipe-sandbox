"""Per-replica admission for app traffic on both ASGI listeners."""

import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import copy_context
from functools import partial

from fastapi import HTTPException


class Capacity:
    def __init__(self, platform):
        self.limit = platform.maxConcurrentRequests
        self.per_sandbox = platform.maxConcurrentRequestsPerSandbox
        self.active = Counter()
        self.pending = 0
        # A slow app must not occupy the workers needed for renewals or health.
        self.lookup = ThreadPoolExecutor(min(8, self.limit), "app-lookup")
        self.policy = ThreadPoolExecutor(self.limit, "app-policy")
        self.io = ThreadPoolExecutor(self.limit, "app-io")

    async def resolve(self, lookup, *args, **kwargs):
        if self.pending >= self.limit or self.active.total() >= self.limit:
            raise HTTPException(503, "App capacity reached")
        future = asyncio.get_running_loop().run_in_executor(
            self.lookup, copy_context().run, partial(lookup, *args, **kwargs)
        )
        self.pending += 1

        def finished(done):
            self.pending -= 1
            if not done.cancelled():
                done.exception()

        future.add_done_callback(finished)
        return await asyncio.wait_for(asyncio.shield(future), 5)

    @contextmanager
    def admit(self, sandbox_id):
        # Both listeners share one event loop. There is no await between checks.
        if self.active.total() >= self.limit:
            raise HTTPException(503, "App capacity reached")
        if self.active[sandbox_id] >= self.per_sandbox:
            raise HTTPException(429, "Sandbox app capacity reached")
        self.active[sandbox_id] += 1
        pending = set()

        async def run(pool, fn, *args, cleanup=None):
            future = asyncio.get_running_loop().run_in_executor(
                pool, copy_context().run, fn, *args
            )
            pending.add(future)
            future.add_done_callback(pending.discard)
            try:
                return await asyncio.shield(future)
            except asyncio.CancelledError:
                def finished(done):
                    if not done.cancelled() and done.exception() is None and cleanup:
                        cleanup(done.result())

                future.add_done_callback(finished)
                raise

        def release(_=None):
            self.active[sandbox_id] -= 1
            if not self.active[sandbox_id]:
                del self.active[sandbox_id]

        try:
            yield run
        finally:
            # Cancelling an asyncio waiter cannot stop an in-flight thread.
            if pending:
                asyncio.gather(*pending, return_exceptions=True).add_done_callback(release)
            else:
                release()
