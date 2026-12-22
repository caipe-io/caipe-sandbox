"""Preflight TLS changes in the editable layer before persisting policy intent."""

import re
from ipaddress import ip_address

from fastapi import HTTPException

SKIP = "NETWORK_TLS_MODE_SKIP"
LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)


def dns_selector(host):
    """Validate wildcard placement, then check a representative DNS name."""
    if "*" in host:
        first, *rest = host.split(".")
        if len(rest) < 2 or ("**" in first and first != "**"):
            return False
        if any("*" in label and label != "*" for label in rest):
            return False
        host = host.replace("**", "x").replace("*", "x")
    try:
        ip_address(host)
    except ValueError:
        return 0 < len(host) <= 253 and all(LABEL.fullmatch(s) for s in host.split("."))
    return False


def matches(pattern, host):
    """Match OpenShell's single-label * and cross-label ** without backtracking."""
    if not pattern:
        return True
    if "*" not in pattern:
        return pattern == host
    positions = {0}
    for token in re.findall(r"\*\*|.", pattern):
        if token in ("*", "**"):
            for i in range(min(positions), len(host)):
                if i in positions and (token == "**" or host[i] != "."):
                    positions.add(i + 1)
        else:
            positions = {i + 1 for i in positions if i < len(host) and host[i] == token}
            if not positions:
                return False
    return len(host) in positions


def endpoints(policy):
    for name, rule in policy.get("network_policies", {}).items():
        for endpoint in rule.get("endpoints", []):
            yield name, endpoint


def validate_tls(policy, base):
    normal = {}
    passthrough = []
    for name, endpoint in endpoints(policy):
        host = endpoint.get("host", "").lower()
        ports = endpoint.get("ports") or [endpoint.get("port", 0)]
        tls = endpoint.get("tls")
        if not tls:
            for port in ports:
                normal.setdefault(port, set()).add(host)
            continue
        if tls != SKIP:
            raise HTTPException(
                422, "Use NETWORK_TLS_MODE_SKIP or omit tls for automatic TLS."
            )
        # Existing platform rules may use a broader selector than the editor permits.
        existing = base.get("network_policies", {}).get(name, {}).get("endpoints", [])
        if not dns_selector(host) or not all(1 <= port <= 65535 for port in ports):
            if endpoint in existing:
                if "*" in host:
                    passthrough.append((host, ports))
                continue
            raise HTTPException(
                422,
                "TLS passthrough requires a DNS hostname or wildcard such as "
                "*.example.com or **.example.com and a valid port. IP addresses are not supported.",
            )
        if endpoint.get("protocol") not in (None, "tcp") or any(
            endpoint.get(key)
            for key in ("access", "enforcement", "rules", "deny_rules")
        ):
            raise HTTPException(
                422,
                f"TLS passthrough for {host} requires a TCP destination "
                "without request inspection. Check the protocol and request rules.",
            )
        passthrough.append((host, ports))

    for host, ports in passthrough:
        for port in ports:
            for pattern in normal.get(port, ()):
                # OpenShell also checks intersecting globs and attached provider rules.
                if not (matches(pattern, host) or matches(host, pattern)):
                    continue
                raise HTTPException(
                    422,
                    f"TLS passthrough for {host}:{port} conflicts with "
                    f"{pattern or 'a host-independent rule'} on port {port}. "
                    "Use the same TLS mode or narrow the overlapping rule.",
                )
