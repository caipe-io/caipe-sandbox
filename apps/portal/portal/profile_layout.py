"""Compatibility for catalog and saved profile definitions."""

def provider_keys():
    from .integrations import registered

    return ("agentSandbox", *(provider.key for provider in registered()))


def normalize_definition(value):
    """Project the catalog layout onto the existing profile and snapshot fields."""
    if not isinstance(value, dict) or "integrations" not in value:
        return value

    integrations = value["integrations"]
    if not isinstance(integrations, dict) or len(integrations) != 1:
        raise ValueError("integrations must contain exactly one sandbox provider")
    key, configuration = next(iter(integrations.items()))
    providers = provider_keys()
    if key not in providers:
        raise ValueError(
            "Unknown profile integration; choose " + " or ".join(providers)
        )
    if any(provider in value for provider in providers):
        raise ValueError("Declare the sandbox provider only under integrations")
    return {
        **{name: field for name, field in value.items() if name != "integrations"},
        key: configuration,
    }


def profile_spec(snapshot, provider):
    definition = normalize_definition((snapshot or {}).get("definition", {}))
    return (definition.get(provider) or {}).get("spec")
