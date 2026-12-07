"""Namespace placement and workload prerequisites for Agent Sandbox."""

import hashlib
import json
import re


def namespace_name(settings, owner, sandbox=None):
    if sandbox:
        digest = hashlib.sha256((owner + "/" + sandbox).encode()).hexdigest()[:32]
        return f"{settings.namespace_prefix}-sandbox-{digest}"
    slug = re.sub(r"[^a-z0-9]+", "-", owner.lower()).strip("-")[:32] or "user"
    digest = hashlib.sha256(owner.encode()).hexdigest()[:10]
    return f"{settings.namespace_prefix}-{slug}-{digest}"


def bootstrap(namespaces, name, metadata):
    settings = namespaces.settings
    policy = json.loads(settings.namespace_policy)
    sa = {
        "apiVersion": "v1",
        "kind": "ServiceAccount",
        "metadata": {**metadata, "name": settings.runner_service_account},
        "automountServiceAccountToken": False,
    }
    namespaces.ensure_object(
        sa,
        namespaces.core.create_namespaced_service_account,
        namespaces.core.read_namespaced_service_account,
        name,
    )
    egress = [
        {
            "to": [
                {
                    "namespaceSelector": {
                        "matchLabels": {"kubernetes.io/metadata.name": "kube-system"}
                    },
                    "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}},
                }
            ],
            "ports": [
                {"protocol": protocol, "port": 53} for protocol in ("UDP", "TCP")
            ],
        }
    ]
    if policy.get("publicHttpsEgress", True):
        egress.append(
            {
                "to": [
                    {
                        "ipBlock": {
                            "cidr": "0.0.0.0/0",
                            "except": [
                                "10.0.0.0/8",
                                "172.16.0.0/12",
                                "192.168.0.0/16",
                                "169.254.0.0/16",
                                "127.0.0.0/8",
                                "100.64.0.0/10",
                            ],
                        }
                    }
                ],
                "ports": [{"protocol": "TCP", "port": 443}],
            }
        )
    egress.extend(policy.get("extraEgress", []))
    network = {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {**metadata, "name": "sandbox-isolation"},
        "spec": {
            "podSelector": {},
            "policyTypes": ["Ingress", "Egress"],
            "ingress": [],
            "egress": egress,
        },
    }
    if policy.get("baselineNetworkPolicy", False):
        namespaces.ensure_network(network, name)
