"""Exercise the A2A relay's token and sandbox boundaries."""

import json
import time
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from portal.a2a import A2APolicy, A2ARelay
from portal.sandboxes import Store


BASE = "/agent-sandbox-portal/api/a2a"
AUDIENCE = "http://localhost" + BASE
ISSUER = "https://identity.example.org/realms/dev"
OWNER = "owner@example.org"
SANDBOX = str(uuid4())
BODY = b'{"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {"proof": "unchanged"}}'
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PUBLIC = {**jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key(), as_dict=True), "kid": "test"}


def headers(**changes):
    claims = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": "owner-id",
        "email": OWNER,
        "email_verified": True,
        "iat": int(time.time()),
        "exp": int(time.time()) + 300,
        "scope": "sandbox:a2a",
        **changes,
    }
    token = jwt.encode(claims, KEY, algorithm="RS256", headers={"kid": "test"})
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


@pytest.fixture
def relay(monkeypatch):
    app = FastAPI()
    service = A2ARelay(A2APolicy(
        enabled=True, resource_url=AUDIENCE, issuer=ISSUER,
        jwks_url=ISSUER + "/certs", allowed_profiles=["engineering-ioa"],
        listeners={"codex": 37102},
    ))
    service.verifier.client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json={"keys": [PUBLIC]})
    ))
    app.state.drain = SimpleNamespace(require_accepting=lambda: None)
    store = Mock(spec=Store)
    app.state.store = store
    result = Mock(return_value=(200, b'{"jsonrpc":"2.0","id":1,"result":{}}'))
    monkeypatch.setattr("portal.a2a.forward", result)
    app.post(BASE + "/{sandbox_id}/{listener}")(service.delegate)
    return TestClient(app), store.a2a_execution, result


@pytest.mark.parametrize("token,status", [
    ({"Content-Type": "application/json"}, 401),
    (headers(aud="http://localhost/agent-sandbox-portal/api/mcp"), 401),
    (headers(scope="sandbox:mcp"), 403),
])
def test_refuses_missing_or_wrong_resource_token(relay, token, status):
    client, select, forward = relay
    assert client.post(f"{BASE}/{SANDBOX}/codex", content=BODY, headers=token).status_code == status
    select.assert_not_called()
    forward.assert_not_called()


def test_forwards_a_signed_request_without_rewriting_it(relay):
    client, select, forward = relay
    result = client.post(f"{BASE}/{SANDBOX}/codex", content=BODY, headers=headers())
    assert result.status_code == 200
    assert result.json()["id"] == 1
    select.assert_called_once_with(SANDBOX, OWNER, ["engineering-ioa"])
    forward.assert_called_once_with(select.return_value, 37102, BODY, 120)


def test_refuses_unauthorized_sandbox_and_stream_request(relay):
    client, select, forward = relay
    select.side_effect = HTTPException(404, "Sandbox not found")
    path = f"{BASE}/{SANDBOX}/codex"
    assert client.post(path, content=BODY, headers=headers(email="other@example.org")).status_code == 404
    select.reset_mock()
    streaming = json.loads(BODY)
    streaming["method"] = "SendStreamingMessage"
    assert client.post(path, json=streaming, headers=headers()).status_code == 400
    select.assert_not_called()
    forward.assert_not_called()


def test_store_requires_the_owner_and_an_approved_profile():
    store = Mock(spec=Store)
    store._record.return_value.profile_snapshot = {"id": "engineering"}
    with pytest.raises(HTTPException) as refused:
        Store.a2a_execution(store, SANDBOX, OWNER, ["engineering-ioa"])
    assert refused.value.status_code == 404
    store._record.assert_called_once_with(SANDBOX, owner=OWNER)
    store._observe.assert_not_called()
