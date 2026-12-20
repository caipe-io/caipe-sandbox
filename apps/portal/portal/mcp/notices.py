"""Small, advisory summaries for the current authorized sandbox."""

from fastapi import HTTPException

from ..telemetry import event
from . import updates


def summarize(items):
    ordered = sorted((item for item in items if item), key=lambda item: item["priority"])
    result = {"notices": [{**item, "message": item["message"][:100]} for item in ordered[:3]]}
    if len(ordered) > 3:
        result["more"] = len(ordered) - 3
    return result


def metadata(store, record, actor, *, refresh=False, shell=False):
    """Refresh permissions after long waits without probing the guest or rendering a profile."""
    try:
        if refresh:
            record = store.mcp_record(record.id, actor, shell=shell)
        return summarize([updates.notice(store, record)])
    except HTTPException:
        return {"notices": []}
    except Exception:
        # A failed hint must never cause a command to be retried.
        event("mcp_notice_lookup", outcome="unavailable")
        return {"notices": []}
