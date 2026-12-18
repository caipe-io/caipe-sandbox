"""Pod-local shutdown signal shared by the portal and its exec preStop hook."""

import math
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from fastapi import HTTPException
from starlette.responses import PlainTextResponse


def duration_label(seconds):
    if seconds and seconds % 60 == 0:
        minutes = seconds // 60
        return f"{minutes} minute" + ("s" if minutes != 1 else "")
    return f"{seconds} second" + ("s" if seconds != 1 else "")


class Drain:
    def __init__(self, path):
        self.path = Path(path)
        self.idle = self.path.with_name(self.path.name + ".idle")
        self.active = 0

    def reset(self):
        self.idle.unlink(missing_ok=True)
        self.path.unlink(missing_ok=True)

    @contextmanager
    def track(self):
        # Admission and idle checks run on the same ASGI event loop.
        self.active += 1
        try:
            yield
        finally:
            self.active -= 1

    def confirm_idle(self):
        if self.active:
            return False
        try:
            # Only a link to this shutdown's immutable marker can release the hook.
            os.link(self.path, self.idle)
        except OSError:
            return False
        return True

    def wait(self, propagation, sessions):
        start = time.monotonic()
        limit = start + propagation + sessions
        self.begin(propagation + sessions)
        while (now := time.monotonic()) < limit:
            if now >= start + propagation:
                try:
                    if os.path.samefile(self.path, self.idle):
                        return
                except OSError:
                    pass
            time.sleep(min(limit - now, 0.25))

    def remaining(self):
        try:
            deadline = float(self.path.read_text())
            if not math.isfinite(deadline):
                return 0
            return max(0, deadline - time.monotonic())
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            return 0

    def require_accepting(self):
        if self.remaining() is not None:
            raise HTTPException(
                503,
                "Portal is restarting; retry when it is ready",
                headers={"Retry-After": "2"},
            )

    def begin(self, seconds):
        if not 0 <= seconds <= 660:
            raise ValueError("Drain duration must be between 0 and 660 seconds")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", dir=self.path.parent, delete=False
        ) as temporary:
            temporary.write(str(time.monotonic() + seconds))
        try:
            try:
                os.link(temporary.name, self.path)
            except FileExistsError:
                pass
        finally:
            os.unlink(temporary.name)


class TrackRequests:
    """Track terminals from attach to close, MCP streams and management writes."""

    def __init__(self, app, *, drain, prefix):
        self.app, self.drain = app, drain
        self.mcp = prefix + "/api/mcp"

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            if scope["path"].rstrip("/") == self.mcp:
                if self.drain.remaining() is not None:
                    return await PlainTextResponse(
                        "Portal is restarting", status_code=503, headers={"Retry-After": "2"}
                    )(scope, receive, send)
            elif scope["method"] in {"GET", "HEAD", "OPTIONS"}:
                return await self.app(scope, receive, send)
        elif scope["type"] != "websocket":
            return await self.app(scope, receive, send)
        with self.drain.track():
            return await self.app(scope, receive, send)


def main():
    drain = Drain(os.environ.get("PORTAL_DRAIN_FILE", "/tmp/portal-drain"))
    propagation = int(os.environ.get("PORTAL_DRAIN_PROPAGATION_SECONDS", "10"))
    sessions = int(os.environ.get("PORTAL_DRAIN_SECONDS", "180"))
    if not 0 <= propagation <= 60 or not 0 <= sessions <= 600:
        raise ValueError("Invalid portal drain budget")
    drain.wait(propagation, sessions)


if __name__ == "__main__":
    main()
