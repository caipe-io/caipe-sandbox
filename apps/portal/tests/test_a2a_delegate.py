"""Exercise the stock AgentBridge adapter's token and request boundaries."""

import argparse
import http.client
import importlib.util
import io
from pathlib import Path
import subprocess
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest


SOURCE = Path(__file__).resolve().parents[3] / "scripts/a2a_delegate.py"
SPEC = importlib.util.spec_from_file_location("a2a_delegate", SOURCE)
adapter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(adapter)
BODY = b'{"jsonrpc": "2.0", "id": 7, "method": "SendMessage", "params": {"proof": "signed"}}'
RESPONSE = b'{"jsonrpc":"2.0","id":7,"result":{}}'


@pytest.mark.parametrize("value", [
    "http://sandbox.example.org/relay",
    "https://user@sandbox.example.org/relay",
    "https://sandbox.example.org/relay?token=value",
])
def test_relay_requires_https_and_a_credential_free_url(value):
    with pytest.raises(argparse.ArgumentTypeError):
        adapter.relay_url(value)


def test_device_flow_requests_only_the_a2a_scope_and_honors_slow_down(monkeypatch, capsys):
    issuer = adapter.relay_url("https://identity.example.org/realms/sandbox")
    delays = []
    requests = []
    responses = iter([
        {"issuer": issuer.geturl(), "device_authorization_endpoint": "https://identity.example.org/device",
         "token_endpoint": "https://identity.example.org/token"},
        {"verification_uri": "https://identity.example.org/approve", "user_code": "EXAMPLE",
         "device_code": "private-device-code", "expires_in": 90, "interval": 5},
        {"error": "authorization_pending"}, {"error": "slow_down"},
        {"access_token": "private-token", "token_type": "Bearer"},
    ])

    def request(url, form=None):
        requests.append((url.geturl(), form))
        return next(responses)

    prompts = []

    monkeypatch.setattr(adapter, "show_device_approval", lambda uri, code: prompts.append((uri, code)))
    monkeypatch.setattr(adapter, "oauth_json", request)
    monkeypatch.setattr(adapter, "time", SimpleNamespace(monotonic=lambda: sum(delays), sleep=delays.append))
    assert adapter.device_access_token(issuer, "sandbox-cli") == "private-token"
    assert delays == [5, 5, 10]
    assert requests[1] == ("https://identity.example.org/device", {"client_id": "sandbox-cli", "scope": "openid sandbox:a2a"})
    assert requests[2:] == [("https://identity.example.org/token", {
        "client_id": "sandbox-cli", "device_code": "private-device-code", "grant_type": adapter.DEVICE_GRANT,
    })] * 3
    assert prompts == [("https://identity.example.org/approve", "EXAMPLE")]
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


@pytest.mark.parametrize("is_terminal", [True, False])
def test_device_approval_requires_a_terminal(monkeypatch, capsys, is_terminal):
    terminal = 42
    opened, written, closed = [], [], []
    monkeypatch.setattr(adapter, "os", SimpleNamespace(
        name="posix", O_WRONLY=1, open=lambda path, flags: opened.append((path, flags)) or terminal,
        isatty=lambda fd: fd == terminal and is_terminal, write=lambda fd, data: written.append((fd, data)),
        close=closed.append,
    ))

    if is_terminal:
        adapter.show_device_approval("https://identity.example.org/approve", "EXAMPLE")
        assert written == [(terminal, b"Open https://identity.example.org/approve and enter EXAMPLE to authorize Sandbox A2A access.\n")]
    else:
        with pytest.raises(adapter.DeviceTerminalUnavailable):
            adapter.show_device_approval("https://identity.example.org/approve", "EXAMPLE")
        assert written == []
    assert opened == [("/dev/tty", 1)]
    assert closed == [terminal]
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


def test_device_flow_rejects_an_endpoint_on_a_different_origin(monkeypatch):
    issuer = adapter.relay_url("https://identity.example.org/realms/sandbox")

    def discovery(url, form=None):
        assert form is None
        return {"issuer": issuer.geturl(), "device_authorization_endpoint": "https://elsewhere.example.org/device"}

    monkeypatch.setattr(adapter, "oauth_json", discovery)
    with pytest.raises(ValueError, match="different origin"):
        adapter.device_access_token(issuer, "sandbox-cli")


def test_loopback_passes_signed_bytes_and_keeps_token_out_of_child(monkeypatch):
    original = http.client.HTTPConnection
    requests = []

    class Upstream:
        def __init__(self, host, port, timeout):
            assert (host, port, timeout) == ("sandbox.example.org", None, 10)

        def request(self, method, path, body, headers):
            requests.append((method, path, body, headers))

        def getresponse(self):
            response = io.BytesIO(RESPONSE)
            response.status = 200
            return response

        def close(self):
            pass

    def run(command, *, env, check):
        assert adapter.TOKEN_ENV not in env
        assert all("test-scope-token" not in arg for arg in command)
        locator = urlsplit(command[command.index("--a2a-url") + 1])
        assert locator.hostname == "127.0.0.1"

        def send(path, headers):
            connection = original(locator.hostname, locator.port, timeout=5)
            try:
                connection.request("POST", path, BODY, {"Content-Type": "application/json", **headers})
                response = connection.getresponse()
                return response.status, response.read()
            finally:
                connection.close()

        assert send("/other", {})[0] == 404
        assert send(locator.path, {"Origin": "https://example.org"})[0] == 404
        assert send(locator.path, {}) == (200, RESPONSE)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setenv(adapter.TOKEN_ENV, "test-scope-token")
    monkeypatch.setattr(adapter.http.client, "HTTPSConnection", Upstream)
    monkeypatch.setattr(adapter.subprocess, "run", run)
    url = adapter.relay_url("https://sandbox.example.org/relay/codex")
    assert adapter.delegate(url, "test-scope-token", "laptop", "did:key:example", "hello", 10) == 0
    assert requests == [("POST", "/relay/codex", BODY, {
        "Authorization": "Bearer test-scope-token",
        "Content-Type": "application/json",
        "Accept": "application/json",
    })]
