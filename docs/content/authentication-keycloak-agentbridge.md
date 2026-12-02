---
title: AgentBridge Keycloak setup
description: Configure Keycloak to issue SHADI credentials and Sandbox A2A access tokens.
---

Keycloak can issue the two credentials used for AgentBridge delegation. A SHADI credential
binds a laptop signing identity to a trusted issuer for listener admission. An OAuth access
token authorizes that user to reach their sandbox through the [A2A relay](a2a.md). The laptop
and each sandbox listener create and keep their own signing keys.

The examples use the realm `https://identity.example.org/realms/sandbox` and the relay
resource `https://sandbox.example.org/agent-sandbox-portal/api/a2a`. Substitute your own
realm and the exact `a2a.resource_url` from your deployment.

## Enable SHADI credential issuance

This procedure uses Keycloak 26.8.2 and `shadictl` v0.3.0's device and credential-offer
flow. Keycloak marks OpenID4VCI as a preview feature.

1. Enable `oid4vc-vci`, `oid4vc-vci-rest-credential-offer` and `oid4vc-vci-preauth-code`
   at server startup alongside your existing Keycloak features. Expose the issuer metadata
   path `/.well-known/openid-credential-issuer/realms/sandbox` and the realm's protocol
   endpoints over HTTPS on the issuer origin. Both discovery documents must name the same
   realm issuer. Keep Admin Console and API access private.
2. In **Realm settings → General**, turn on **Verifiable Credentials**. Under **Keys → Providers**,
   add a `java-keystore` provider with algorithm `ES256` and use `sig`. Use a dedicated P-256
   key in a PKCS#12 keystore with its CA-issued leaf and any intermediate certificates.
   Supply the keystore and passwords through your deployment's secret management. Record the
   key ID shown in **Keys** so the credential scope can select it explicitly.
3. In **Client scopes**, create `sandbox-shadi` with protocol **OpenID for Verifiable Credentials**.
   Enable **Include in token scope** and **Include in OpenID Provider Metadata**. Apply the
   settings below. Add credential mappers for any claims the listener requires, such as a
   **User Attribute Mapper** from enterprise-managed `email` to the `email` credential claim.

   | Credential scope setting       | Example or required value                   |
   | ------------------------------ | ------------------------------------------- |
   | Credential Configuration ID    | `sandbox-shadi`                             |
   | Supported Format               | SD-JWT VC (`dc+sd-jwt`)                     |
   | Verifiable Credential Type     | `urn:example:sandbox:agentbridge`           |
   | Signing Key ID                 | The ID of the dedicated `ES256` signing key |
   | Cryptographic Binding Required | On                                          |
   | Cryptographic Binding Methods  | `jwk`                                       |
   | Binding Supported Proof Types  | `jwt`                                       |

4. Create the OIDC client `sandbox-shadictl`. Turn client authentication off and enable
   **OAuth 2.0 Device Authorization Grant** and **OpenID for Verifiable Credentials**.
   Leave standard flow, direct access grants, and service accounts disabled for this client.
   Attach `sandbox-shadi` as an optional scope on this client. `shadictl` requests
   `openid email` during device sign-in and names the credential configuration in the offer request.
   The ID token must include the same `email` supplied to `shadictl` and `email_verified: true`.
5. In **Users → [pilot user] → Verifiable credentials**, create the `sandbox-shadi` entitlement.
   Configure each AgentBridge listener to trust the issuer and its signing keys, and require
   the credential type and claims you configured above.

See the [Keycloak OpenID4VCI configuration reference](https://www.keycloak.org/docs/26.8.2/server_admin/#_oid4vci)
and the [SHADI device enrollment implementation](https://github.com/agntcy/shadi/blob/agntcy-shadi-cli-v0.3.0/crates/shadictl/src/credential_issue.rs).

## Authorize requests to the relay

1. Create a separate **OpenID Connect** client scope named `sandbox:a2a`. Enable **Include in token
   scope** and add an **Audience** mapper. Set **Included Custom Audience** to the exact
   `a2a.resource_url` and include it in the access token.
2. Create a dedicated public OIDC client for the laptop, for example `sandbox-a2a-cli`.
   Enable **OAuth 2.0 Device Authorization Grant** and disable standard flow, direct access
   grants, service accounts, and **Full scope allowed**. Attach `sandbox:a2a` as an
   **Optional** scope on this client. Configure user consent for the A2A permission.
   The helper requests `openid sandbox:a2a` through this device sign-in flow. The JWT access token
   must carry the realm issuer, `sub`, `iat`, `exp`, and the same canonical email that owns the
   sandbox. Map `email_verified` from the account's actual verification status if required by
   `a2a.identity`, and emit a string-array group claim when enforcing group admission.
3. Set `a2a.issuer` to the realm URL and `a2a.jwks_url` to the realm's `jwks_uri` from OIDC discovery.
   Match `a2a.algorithms` to the realm's access-token signing algorithm. Pass the issuer URL
   and this device client ID to the [laptop delegation helper](a2a.md#delegate-from-agentbridge).

## Verify enrollment and delegation

Fetch the issuer metadata and check `credential_configurations_supported.sandbox-shadi` for
`dc+sd-jwt`, `jwk` binding, and `EdDSA` among the algorithms for JWT holder proof. On the laptop,
use the name of an existing local SHADI signing identity:

```sh
shadictl credential issue \
  --idp https://identity.example.org/realms/sandbox \
  --client-id sandbox-shadictl \
  --configuration-id sandbox-shadi \
  --email "$PILOT_EMAIL" \
  --agent "$LAPTOP_AGENT_ID"
```

Open the device sign-in link printed by `shadictl` and complete sign-in as the entitled user.
Check `shadictl credential list` for the newly issued credential and verify that Keycloak denies
issuance for a test user without the entitlement. Use the same laptop signing identity for the
[A2A relay checks](a2a.md#verify), including the cross-owner and untrusted DID cases.
