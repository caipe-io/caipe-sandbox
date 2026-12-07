"""Native Kubernetes Agent Sandbox operations."""

from ...names import sandbox_name as sandbox_name
from . import profile
from .namespaces import bootstrap, namespace_name
from .service import Integration

__all__ = ["profile", "bootstrap", "Integration", "namespace_name", "sandbox_name"]

key = Integration.key
title = "Agent Sandbox"
profile_model = profile.AgentSandbox
reserved_prefixes = ()


def namespace_labels(settings):
    return {}


def managed(resource):
    return resource.get("metadata", {}).get("annotations", {}).get("sandbox.caipe.io/backend") == key
