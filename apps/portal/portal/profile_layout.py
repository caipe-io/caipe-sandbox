"""Compatibility for catalog and saved profile definitions."""

LEGACY_PROVIDERS = ("agentSandbox", "openShell")


def provider_keys():
    from .integrations import registered

    return tuple(provider.key for provider in registered())


def normalize_definition(value):
    """Project the catalog layout onto the existing profile and snapshot fields."""
    from .integrations import PROFILE_OPTIONS

    if not isinstance(value, dict):
        return value
    if "ui" in value:  # Deprecated input alias; remove in 1.0.
        if "admin" in value:
            raise ValueError("Declare only one of admin or ui")
        value = {**value, "admin": value["ui"]}
        del value["ui"]
    admin = value.get("admin")
    integrations = value.get("integrations")
    if (
        isinstance(admin, dict)
        and isinstance(integrations, dict)
        and "exposedPorts" in admin
        and "exposedPorts" in integrations
    ):
        raise ValueError("Declare exposedPorts only once")
    options = {item.key for item in PROFILE_OPTIONS}
    if options.intersection(value):
        raise ValueError("Declare optional integration keys only under integrations")
    if "integrations" not in value:
        if set(provider_keys()).difference(LEGACY_PROVIDERS).intersection(value):
            raise ValueError("Declare the sandbox provider under integrations")
        return value

    blocks = value["integrations"]
    if not isinstance(blocks, dict):
        raise ValueError("integrations must be a mapping")
    providers = provider_keys()
    unknown = blocks.keys() - options - set(providers)
    if unknown:
        raise ValueError(
            f"Unknown profile integration: {', '.join(sorted(map(str, unknown)))}"
        )
    if len(blocks.keys() & set(providers)) != 1:
        raise ValueError("integrations must contain exactly one sandbox provider")
    if any(key in value for key in providers):
        raise ValueError("Declare the sandbox provider only under integrations")
    if any(block is None for block in blocks.values()):
        raise ValueError("Each integration must declare its configuration")
    return {**{k: v for k, v in value.items() if k != "integrations"}, **blocks}


def profile_spec(snapshot, provider):
    definition = normalize_definition((snapshot or {}).get("definition", {}))
    return (definition.get(provider) or {}).get("spec")
