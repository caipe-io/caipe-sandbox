"""Run AgentBridge delegation through an authenticated CAIPE Sandbox relay."""

import argparse
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import secrets
import subprocess
import sys
from threading import Thread
import time
from urllib.parse import SplitResult, urlencode, urlsplit


TOKEN_ENV = "CAIPE_A2A_ACCESS_TOKEN"
REQUEST_LIMIT = 256 * 1024
RESPONSE_LIMIT = 2 * 1024 * 1024
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"


class DeviceTerminalUnavailable(RuntimeError):
    pass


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


def issuer_endpoint(issuer: SplitResult, value: str) -> SplitResult:
    endpoint = relay_url(value)
    if (endpoint.hostname, endpoint.port or 443) != (issuer.hostname, issuer.port or 443):
        raise ValueError("The identity provider advertised an endpoint on a different origin")
    return endpoint


def oauth_json(url: SplitResult, form: dict[str, str] | None = None) -> dict:
    connection = http.client.HTTPSConnection(url.hostname, url.port, timeout=15)
    try:
        headers = {"Accept": "application/json"}
        if form is None:
            connection.request("GET", url.path, headers=headers)
        else:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            connection.request("POST", url.path, urlencode(form), headers)
        response = connection.getresponse()
        if 300 <= response.status < 400:
            raise ValueError("The identity provider returned a redirect")
        body = response.read(65537)
        if len(body) > 65536:
            raise ValueError("The identity provider response exceeded its limit")
        result = json.loads(body)
        if not isinstance(result, dict) or (response.status >= 400 and not result.get("error")):
            raise ValueError("The identity provider returned an invalid response")
        return result
    finally:
        connection.close()


def show_device_approval(verification_uri: str, user_code: str) -> None:
    terminal_path = "CONOUT$" if os.name == "nt" else "/dev/tty"
    try:
        terminal = os.open(terminal_path, os.O_WRONLY)
        try:
            if not os.isatty(terminal):
                raise DeviceTerminalUnavailable
            prompt = f"Open {verification_uri} and enter {user_code} to authorize Sandbox A2A access.\n"
            os.write(terminal, prompt.encode("utf-8"))
        finally:
            os.close(terminal)
    except OSError as exc:
        raise DeviceTerminalUnavailable from exc


def device_access_token(issuer: SplitResult, client_id: str) -> str:
    issuer_url = issuer.geturl().rstrip("/")
    metadata = oauth_json(relay_url(issuer_url + "/.well-known/openid-configuration"))
    if metadata.get("issuer") != issuer_url:
        raise ValueError("The discovery document does not match the requested issuer")
    device_url = issuer_endpoint(issuer, metadata["device_authorization_endpoint"])
    token_url = issuer_endpoint(issuer, metadata["token_endpoint"])
    device = oauth_json(device_url, {"client_id": client_id, "scope": "openid sandbox:a2a"})
    verification_uri = issuer_endpoint(issuer, device["verification_uri"]).geturl()
    user_code = device["user_code"]
    if not isinstance(user_code, str) or not user_code.isprintable() or not user_code.isascii():
        raise ValueError("The identity provider returned an invalid device user code")
    deadline = time.monotonic() + min(int(device["expires_in"]), 900)
    interval = max(1, int(device.get("interval", 5)))
    show_device_approval(verification_uri, user_code)
    while time.monotonic() + interval < deadline:
        time.sleep(interval)
        token = oauth_json(token_url, {
            "grant_type": DEVICE_GRANT, "device_code": device["device_code"], "client_id": client_id,
        })
        error = token.get("error")
        if error == "authorization_pending":
            continue
        if error == "slow_down":
            interval += 5
            continue
        if error or str(token.get("token_type", "")).lower() != "bearer":
            raise ValueError("The identity provider did not grant Sandbox A2A access")
        return token["access_token"]
    raise ValueError("The device authorization expired before it was approved")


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
    parser.add_argument("--issuer", type=relay_url, help="HTTPS OIDC issuer for browser device approval")
    parser.add_argument("--client-id", help="OAuth device client registered for the Sandbox A2A scope")
    parser.add_argument("--agent-id", required=True, help="The local SHADI signing identity")
    parser.add_argument("--to", required=True, help="The sandbox listener DID")
    parser.add_argument("prompt")
    args = parser.parse_args()
    if not args.to.startswith("did:key:"):
        parser.error("--to must be the sandbox listener's did:key")
    token = os.environ.get(TOKEN_ENV, "")
    if bool(args.issuer) != bool(args.client_id) or (token and args.issuer):
        parser.error(f"Provide --issuer and --client-id together, or use {TOKEN_ENV}")
    if args.issuer:
        try:
            token = device_access_token(args.issuer, args.client_id)
        except DeviceTerminalUnavailable:
            parser.exit(1, f"Run device approval in an interactive terminal or provide {TOKEN_ENV}.\n")
        except (ValueError, KeyError, TypeError, argparse.ArgumentTypeError, OSError, http.client.HTTPException):
            parser.exit(1, "Could not get a Sandbox A2A access token from the configured issuer\n")
    if not isinstance(token, str) or not token or len(token) > 16384 or not token.isascii() or any(character.isspace() for character in token):
        parser.error(f"Provide --issuer and --client-id or set {TOKEN_ENV} to a current CAIPE A2A access token")
    try:
        return delegate(args.relay_url, token, args.agent_id, args.to, args.prompt, timeout=310)
    except FileNotFoundError:
        parser.exit(127, "agentbridge is required on PATH\n")


if __name__ == "__main__":
    sys.exit(main())
