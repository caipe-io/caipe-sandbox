"""Fixed HTTP probe run inside the authorized guest through the normal MCP executor."""

import shlex
from typing import Annotated

from pydantic import Field

AppPort = Annotated[int, Field(strict=True, ge=1, le=65535)]
AppPath = Annotated[str, Field(max_length=512, pattern=r"^/(?:[A-Za-z0-9._~-][A-Za-z0-9._~/-]*)?$")]
ExpectedText = Annotated[str, Field(min_length=1, max_length=128)]

# Probe arguments arrive as JSON on stdin. The app cannot choose a redirect destination.
PROBE = """import http.client
import json
import sys

args = json.load(sys.stdin)
conn = http.client.HTTPConnection("127.0.0.1", args["port"], timeout=5)
result = {}
try:
    conn.request("GET", args["path"], headers={"Accept-Encoding": "identity"})
    response = conn.getresponse()
    result["http_status"] = response.status
    healthy = 200 <= response.status < 300
    if args["expected_text"] is not None:
        result["text_matched"] = args["expected_text"].encode() in response.read(8192)
        healthy = healthy and result["text_matched"]
except (OSError, http.client.HTTPException) as exc:
    result["error"] = type(exc).__name__
    healthy = False
finally:
    conn.close()
print(json.dumps(result))
sys.exit(0 if healthy else 1)
"""
COMMAND = "exec python3 -c " + shlex.quote(PROBE)
