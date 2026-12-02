"""Run AgentBridge delegation through an authenticated CAIPE Sandbox relay."""

import argparse
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import secrets
import subprocess
import sys
from threading import Thread
from urllib.parse import SplitResult, urlsplit


TOKEN_ENV = "CAIPE_A2A_ACCESS_TOKEN"
REQUEST_LIMIT = 256 * 1024
RESPONSE_LIMIT = 2 * 1024 * 1024


def relay_url(value: str) -> SplitResult:
    url = urlsplit(value)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
        or not url.path
        or not url.path.startswith("/")
        or any(character.isspace() for character in value)
    ):
        raise argparse.ArgumentTypeError("Provide the HTTPS sandbox relay URL without credentials, query, or fragment")
    try:
        if url.port == 0:
            raise ValueError()
    except ValueError:
        raise argparse.ArgumentTypeError("Invalid sandbox relay port") from None
    return url


def post(url: SplitResult, token: str, body: bytes, timeout: int) -> tuple[int, bytes]:
    connection = http.client.HTTPSConnection(url.hostname, url.port, timeout=timeout)
    try:
        connection.request("POST", url.path, body, {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        })
        response = connection.getresponse()
        if 300 <= response.status < 400:
            raise http.client.HTTPException("The configured relay returned a redirect")
        data = response.read(RESPONSE_LIMIT + 1)
        if len(data) > RESPONSE_LIMIT:
            raise http.client.HTTPException("The relay response exceeded its limit")
        return response.status, data
    finally:
        connection.close()


def delegate(url: SplitResult, token: str, agent_id: str, peer_did: str, prompt: str, timeout: int) -> int:
    path = "/" + secrets.token_urlsafe(24)

    class LocalRelay(BaseHTTPRequestHandler):
        def log_message(self, _format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            if self.path != path or self.headers.get("Origin") is not None:
                self.send_error(404)
                return
            if self.headers.get("Content-Type", "").partition(";")[0].strip().lower() != "application/json":
                self.send_error(415)
                return
            length = self.headers.get("Content-Length", "")
            if not length.isascii() or not length.isdecimal() or len(length) > 7:
                self.send_error(400)
                return
            size = int(length)
            if size > REQUEST_LIMIT:
                self.send_error(413)
                return
            self.connection.settimeout(10)
            try:
                body = self.rfile.read(size)
                if len(body) != size:
                    self.send_error(400)
                    return
                status, result = post(url, token, body, timeout)
            except (OSError, http.client.HTTPException):
                self.send_error(502, "CAIPE Sandbox relay is unavailable")
                return
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(result)))
            self.end_headers()
            self.wfile.write(result)

    with ThreadingHTTPServer(("127.0.0.1", 0), LocalRelay) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        environment = {key: value for key, value in os.environ.items() if key != TOKEN_ENV}
        try:
            return subprocess.run([
                "agentbridge", "delegate", "--agent-id", agent_id, "--to", peer_did,
                "--a2a-binding", "jsonrpc", "--a2a-url",
                f"http://127.0.0.1:{server.server_port}{path}", "--", prompt,
            ], env=environment, check=False).returncode
        finally:
            server.shutdown()
            worker.join()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--relay-url", required=True, type=relay_url)
    parser.add_argument("--agent-id", required=True, help="The local SHADI signing identity")
    parser.add_argument("--to", required=True, help="The sandbox listener DID")
    parser.add_argument("prompt")
    args = parser.parse_args()
    token = os.environ.get(TOKEN_ENV, "")
    if not token or len(token) > 16384 or not token.isascii() or any(character.isspace() for character in token):
        parser.error(f"Set {TOKEN_ENV} to a current CAIPE A2A access token")
    if not args.to.startswith("did:key:"):
        parser.error("--to must be the sandbox listener's did:key")
    try:
        return delegate(args.relay_url, token, args.agent_id, args.to, args.prompt, timeout=310)
    except FileNotFoundError:
        parser.exit(127, "agentbridge is required on PATH\n")


if __name__ == "__main__":
    sys.exit(main())
