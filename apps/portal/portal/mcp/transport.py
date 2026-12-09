"""Short-lived provider exec requests. No caller token or arbitrary PID is forwarded."""

import json
import time
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ..execution import connect

GUEST = Path(__file__).with_name("guest.py").read_text()
RUNNER = Path(__file__).with_name("runner.py").read_text()
BOOT = "import json,sys; exec(compile(json.loads(sys.stdin.readline()),'<mcp-guest>','exec'))"


class Reply(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    state: Literal["running", "completed", "unknown"]
    exit_code: int | None = Field(default=None, ge=-255, le=255)
    stdout: str = Field(default="", max_length=65536)
    stderr: str = Field(default="", max_length=65536)
    next_cursor: int = Field(default=0, ge=0)
    truncated: bool = False
    has_more: bool = False
    output_available: bool = True
    invalid_cursor: bool = False


def request(target, action, key, body=None):
    stream = connect(
        target,
        ["python3", "-u", "-c", BOOT, action, key],
        stdin=True,
        tty=False,
        timeout=10,
    )
    try:
        stream.write_stdin(json.dumps(GUEST) + "\n" + json.dumps(body or {}) + "\n")
        out = ""
        deadline = time.monotonic() + 15
        while stream.is_open() and time.monotonic() < deadline:
            stream.update(timeout=0.15)
            out += stream.read_stdout(timeout=0)
            stream.read_stderr(timeout=0)
            if len(out) > 450000:
                raise ValueError("Invalid execution response size")
        out += stream.read_stdout(timeout=0)
        if stream.is_open() or stream.returncode != 0 or len(out) > 450000:
            raise OSError("Unconfirmed sandbox execution response")
        if action == "forget":
            return
        reply = Reply.model_validate_json(out)
        if (reply.state == "completed") != (reply.exit_code is not None):
            raise ValueError("Invalid execution outcome")
        return reply
    finally:
        stream.close()
