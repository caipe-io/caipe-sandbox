"""Exercise the stock AgentBridge adapter's token and request boundaries."""

import argparse
import http.client
import importlib.util
import io
from pathlib import Path
import subprocess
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
