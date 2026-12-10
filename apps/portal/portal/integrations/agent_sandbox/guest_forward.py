"""Forward binary application traffic to a Kata guest over Kubernetes exec."""

import socket
import threading
from contextlib import suppress

from websocket import WebSocketException, WebSocketTimeoutException

# stdin and stdout are binary pipes. The first request byte arrives after UID verification.
GUEST = """
import os, select, socket, sys
first = os.read(0, 1)
if first:
    with socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=5) as app:
        app.settimeout(10)
        app.sendall(first)
        while True:
            readable, _, _ = select.select([0, app], [], [])
            if 0 in readable:
                chunk = os.read(0, 32768)
                if not chunk:
                    break
                app.sendall(chunk)
            if app in readable:
                chunk = app.recv(32768)
                if not chunk:
                    break
                sys.stdout.buffer.write(chunk)
                sys.stdout.buffer.flush()
"""


def params(port):
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Invalid application port")
    return [
        ("container", "host"),
        ("command", ["python3", "-I", "-S", "-c", GUEST, str(port)]),
        ("stdin", "true"),
        ("stdout", "true"),
        ("stderr", "true"),
        ("tty", "false"),
    ]


def bridge(ws):
    ws.settimeout(10)
    app, relay = socket.socketpair()

    def upload():
        try:
            while chunk := relay.recv(32768):
                ws.send_binary(b"\x00" + chunk)
        except (OSError, WebSocketException):
            pass
        finally:
            ws.abort()

    def download():
        try:
            while True:
                try:
                    frame = ws.recv()
                except WebSocketTimeoutException:
                    continue
                if not frame or not isinstance(frame, bytes) or frame[:1] == b"\x03":
                    break
                if frame[:1] == b"\x01":
                    relay.sendall(frame[1:])
        except (OSError, WebSocketException):
            pass
        finally:
            with suppress(OSError):
                relay.shutdown(socket.SHUT_RDWR)
            relay.close()
            ws.abort()
            sender.join(timeout=1)
            ws.shutdown()

    sender = threading.Thread(target=upload, name="kata-app-stdin", daemon=True)
    sender.start()
    threading.Thread(target=download, name="kata-app-stdout", daemon=True).start()
    return app
