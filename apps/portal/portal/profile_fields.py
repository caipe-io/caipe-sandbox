"""Profile-declared owner inputs. Paths are RFC 6901 pointers into the profile."""

from copy import deepcopy
import re

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError


KEYWORDS = {
    "type",
    "title",
    "description",
    "enum",
    "minimum",
    "maximum",
    "minLength",
    "maxLength",
    "minItems",
    "maxItems",
    "uniqueItems",
    "items",
}
TYPES = {"string", "integer", "number", "boolean", "array"}


def pointer_parts(path):
    if not path.startswith("/") or re.search(r"~(?![01])", path):
        raise ValueError(f"Invalid JSON Pointer: {path}")
    return tuple(
        part.replace("~1", "/").replace("~0", "~") for part in path[1:].split("/")
    )


def target(document, parts):
    node = document
    for part in parts:
        key = part
        if isinstance(node, list) and re.fullmatch(r"0|[1-9][0-9]{0,5}", part):
            key = int(part)
            if key >= len(node):
                raise ValueError("Array index outside profile")
        elif not isinstance(node, dict) or part not in node:
            raise ValueError("Editable field must exist in the profile")
        parent, node = node, node[key]
    return parent, key


def validate_schema(schema):
    if (
        schema.keys() - KEYWORDS
        or not isinstance(schema.get("type"), str)
        or schema["type"] not in TYPES
    ):
        raise ValueError("Unsupported editable field schema")
    if schema["type"] == "array" and "enum" in schema:
        raise ValueError("Array-valued dropdowns are unsupported")
    if "enum" in schema and (
        not isinstance(schema["enum"], list)
        or any(isinstance(v, (dict, list)) for v in schema["enum"])
    ):
        raise ValueError("Dropdowns require scalar choices")
    if "enum" in schema:
        scalar = Draft202012Validator({"type": schema["type"]})
        if not schema["enum"] or not all(
            scalar.is_valid(value) for value in schema["enum"]
        ):
            raise ValueError("Dropdown choices must match the declared type")
    if schema["type"] == "array":
        items = schema.get("items")
        if (
            not isinstance(items, dict)
            or items.get("type") != "string"
            or items.keys() - {"type", "minLength", "maxLength"}
        ):
            raise ValueError("Only arrays of strings are supported")
    elif "items" in schema:
        raise ValueError("items requires an array")
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise ValueError("Invalid editable field schema") from exc


def descriptors(profile):
    from .integrations import PROFILE_OPTIONS, profile_backend

    fields = profile.admin.custom_editable_fields if profile.admin else {}
    if not fields:
        return {}
    provider = profile_backend(profile)
    owners = {item.key: item for item in (provider, *PROFILE_OPTIONS)}
    result = {}
    document = profile_document(profile)
    for path, schema in fields.items():
        parts = pointer_parts(path)
        if parts == ("terminal", "command"):
            phase = "suspended"
        elif len(parts) > 2 and parts[0] == "integrations" and parts[1] in owners:
            supports = getattr(owners[parts[1]], "supports_creation_field", None)
            phase = "creation" if supports and supports(parts[2:]) else None
        else:
            phase = None
        if phase not in {"creation", "suspended"}:
            raise ValueError(f"Unsupported editable field: {path}")
        parent, key = target(document, parts)
        validate_schema(schema)
        if not Draft202012Validator(schema).is_valid(parent[key]):
            raise ValueError(f"Profile value does not satisfy schema: {path}")
        result[path] = {"schema": schema, "inherited": parent[key], "phase": phase}
    return result


def profile_document(profile, *, include_admin=False):
    from .integrations import profile_models

    definition = profile.model_dump(exclude_none=True, exclude={"admin"})
    definition["integrations"] = {
        key: definition.pop(key)
        for key in profile_models()
        if key in definition and key != "exposedPorts"
    }
    legacy_ports = definition.pop("exposedPorts", None)
    if include_admin:
        admin = (
            profile.admin.model_dump(exclude_none=True, exclude_defaults=True)
            if profile.admin
            else {}
        )
        if legacy_ports is not None:
            admin["exposedPorts"] = legacy_ports
        if admin:
            definition["admin"] = admin
    return definition


def sync_policy(profile):
    admin = profile.admin
    resources = admin.resources if admin else None
    ports = (admin.exposedPorts if admin else None) or profile.exposedPorts
    return (
        resources.bounds() if resources else None,
        ports,
        admin.custom_editable_fields if admin else {},
    )


def sync_overrides(current, latest, old_paths, new_fields, overrides):
    """Keep the live value of each editable option when adopting new defaults."""
    from .profiles import encoded

    retained = {}
    for path in set(old_paths) | new_fields.keys():
        parts = pointer_parts(path)
        try:
            parent, key = target(current, parts)
            value = parent[key]
            parent, key = target(latest, parts)
            default = parent[key]
        except ValueError:
            raise ValueError(
                f"Cannot preserve editable field {path} across these profiles"
            ) from None
        differs = encoded(value) != encoded(default)
        if path not in new_fields:
            if differs:
                raise ValueError(
                    f"The latest profile locks {path} to a different value"
                )
        elif differs or path in overrides:
            retained[path] = value
    return retained


def comparison_document(document, excluded):
    paths = {pointer_parts(path) for path in excluded}

    def visible(node, prefix):
        if isinstance(node, dict):
            return {
                k: visible(v, (*prefix, k))
                for k, v in node.items()
                if (*prefix, k) not in paths
            }
        if isinstance(node, list):
            return [
                visible(v, (*prefix, str(i)))
                for i, v in enumerate(node)
                if (*prefix, str(i)) not in paths
            ]
        return node

    return visible(document, ()) if paths else document


def resolve_fields(profile, values):
    fields = descriptors(profile)
    if values.keys() - fields.keys():
        raise ValueError("Unknown profile override")
    document = profile_document(profile)
    for path, value in values.items():
        if not Draft202012Validator(fields[path]["schema"]).is_valid(value):
            raise ValueError(f"Invalid value for {path}")
        parent, key = target(document, pointer_parts(path))
        parent[key] = deepcopy(value)
    if profile.admin:
        document["admin"] = profile.admin.model_dump(exclude_none=True)
    if profile.exposedPorts:
        document["integrations"]["exposedPorts"] = profile.exposedPorts.model_dump(
            exclude_none=True
        )
    return type(profile).model_validate(document)
