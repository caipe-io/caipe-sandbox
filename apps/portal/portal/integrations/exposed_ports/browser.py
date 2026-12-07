"""Return an authenticated browser to an exact preview host via POST."""

import secrets
from html import escape
from urllib.parse import urlsplit

from fastapi.responses import HTMLResponse


def handoff_page(grant):
    nonce = secrets.token_urlsafe(24)
    action = grant["action"]
    return HTMLResponse(
        '<!doctype html><html lang="en"><meta charset="utf-8"><title>Open application</title>'
        f'<form method="post" target="_top" action="{escape(action, quote=True)}">'
        f'<input type="hidden" name="ticket" value="{escape(grant["ticket"], quote=True)}">'
        "<button>Continue to application</button></form>"
        f'<script nonce="{nonce}">document.forms[0].submit()</script></html>',
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "strict-origin",
            "Content-Security-Policy": (
                f"default-src 'none'; script-src 'nonce-{nonce}'; frame-ancestors 'self'; "
                f"form-action https://{urlsplit(action).netloc}; base-uri 'none'"
            ),
        },
    )
