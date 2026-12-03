---
title: A2A relay
---

The portal can relay a signed A2A JSON-RPC `SendMessage` request to a named
listener inside a running sandbox. The relay uses the existing verified
sandbox execution target for both runtime backends. The configured listener
port is reached over loopback from inside the sandbox.

## Configure the relay

If Keycloak is your issuer, follow the [AgentBridge Keycloak setup](authentication-keycloak-agentbridge.md).

Set the issuer, JWKS endpoint and resource audience for access tokens, then
enable the relay for specific sandbox profiles and listener ports. For example:

```yaml
a2a:
  enabled: true
  resource_url: https://sandbox.example.org/agent-sandbox-portal/api/a2a
  issuer: https://identity.example.org/realms/sandbox
  jwks_url: https://identity.example.org/realms/sandbox/protocol/openid-connect/certs
  allowed_profiles: [engineering-a2a]
  listeners:
    claude-code: 37101
    codex: 37102
```

Use the `sandbox:a2a` scope and the exact `resource_url` as the token audience.
Each request is authorized against the immutable sandbox ID and the sandbox's
owner. The profile must appear in `allowed_profiles`, and the target must be
running. Use an image with Python 3 and listeners bound to the configured
loopback ports. Configure the listener's own DID verification and admission
policy inside the sandbox.

The endpoint accepts `POST <resource_url>/<sandbox-id>/<listener>` with
`Content-Type: application/json` and a bearer access token. The relay sends the
request bytes intact and keeps the bearer token at the portal boundary. The
listener returns the JSON-RPC response over the same connection. This endpoint
covers unary delegation. Streaming subscriptions use a separate transport.

## Start AgentBridge listeners inside the sandbox

Sign in to Claude Code and Codex inside the sandbox. Configure the listeners'
SHADI signing identities inside that sandbox and use a credential admission
policy that trusts the issuer and checks the caller's expected claims.

AgentBridge v0.4.0 requires `shadictl` to enforce network isolation for A2A
listeners. Linux guests need Landlock TCP controls. Start each listener on its
configured loopback port and allow the model API connections required by its
tool through both SHADI and the sandbox's network policy. For example, with
those model connections configured in the SHADI policy:

```sh
shadictl --policy "$SHADI_NETWORK_POLICY" --net-block --net-allow 127.0.0.1:37101 -- \
  agentbridge register --tool claude-code --name sandbox-claude \
  --a2a-binding jsonrpc --a2a-listen 127.0.0.1:37101 \
  --admission-policy "$SHADI_ADMISSION_POLICY"
```

For Codex, use `--tool codex --name sandbox-codex` and allow and listen on
port `37102`. Share each listener's public DID with the user for delegation.

## Delegate from AgentBridge

Run `scripts/a2a_delegate.py` from a checkout in an interactive terminal. With
an approved OAuth device client, give the helper the issuer URL and client ID,
then enter the terminal's approval code in your browser. The helper uses the
resulting A2A access token for this invocation. Use the listener's destination
DID and the name of your enrolled laptop signing identity.

```sh
python3 scripts/a2a_delegate.py \
  --relay-url "$SANDBOX_A2A_RELAY_URL" \
  --issuer "$SANDBOX_A2A_ISSUER" \
  --client-id "$SANDBOX_A2A_CLIENT_ID" \
  --agent-id "$LAPTOP_AGENT_ID" \
  --to "$SANDBOX_LISTENER_DID" \
  'Reply with a short message confirming the sandbox is reachable.'
```

If you already have a current relay access token, supply it in
`CAIPE_A2A_ACCESS_TOKEN` and omit `--issuer` and `--client-id`.

The helper starts a temporary loopback endpoint for the AgentBridge process
and attaches the token to requests sent to the configured HTTPS relay. The
token stays in the helper. AgentBridge signs the request with its existing
local key. The helper closes the loopback endpoint when delegation exits.

## Verify

Send a signed `SendMessage` request with a valid token as the selected sandbox
owner and check the matching JSON-RPC response. Repeat with a token for the MCP
audience and expect HTTP 401. Repeat with a valid A2A token from another user
and expect HTTP 404. Send an untrusted DID through the authorized route and
check the listener's admission response.
