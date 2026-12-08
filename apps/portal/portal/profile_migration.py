"""Convert a Helm values file to the integrations profile layout."""

import argparse
import sys
from pathlib import Path

import yaml
from yaml.events import ScalarEvent
from yaml.nodes import MappingNode, ScalarNode, SequenceNode

from .profile_layout import LEGACY_PROVIDERS, normalize_definition, provider_keys

YAML_MAP = "tag:yaml.org,2002:map"
YAML_STRING = "tag:yaml.org,2002:str"


class ValuesLoader(yaml.SafeLoader):
    def compose_scalar_node(self, anchor):
        tag = self.peek_event().tag
        node = super().compose_scalar_node(anchor)
        node.explicit_tag = tag
        return node


# Only the shape is validated here. Helm owns interpretation of native values.
ValuesLoader.add_constructor("tag:yaml.org,2002:timestamp", ValuesLoader.construct_scalar)


class ValuesDumper(yaml.SafeDumper):
    def serialize_node(self, node, parent, index):
        tag = getattr(node, "explicit_tag", None)
        if not tag or tag == "!" or node in self.serialized_nodes:
            return super().serialize_node(node, parent, index)

        # PyYAML may consider a tag implicit even when Helm would assign another type.
        self.serialized_nodes[node] = True
        self.emit(
            ScalarEvent(self.anchors[node], tag, (False, False), node.value, style=node.style)
        )


def _provider_key(definition, providers):
    if not isinstance(definition, dict):
        raise ValueError("Expected a profile mapping")
    normalized = normalize_definition(definition)
    declared = [key for key in providers if normalized.get(key) is not None]
    if len(declared) != 1:
        raise ValueError("Choose exactly one of " + " or ".join(providers))
    provider = declared[0]
    block = normalized[provider]
    if not isinstance(block, dict):
        raise ValueError(f"{provider} must be a mapping")
    if provider in LEGACY_PROVIDERS and (
        set(block) != {"spec"} or not isinstance(block["spec"], dict)
    ):
        raise ValueError(f"{provider} must contain a spec mapping")
    return provider


def convert_values(source: str) -> tuple[str, int]:
    values = yaml.load(source, Loader=ValuesLoader)
    if values is None:
        return source, 0
    if not isinstance(values, dict):
        raise ValueError("Expected a mapping of Helm values")
    if "profiles" not in values:
        return source, 0
    if not isinstance(values["profiles"], list):
        raise ValueError("profiles must be a list")

    # Keep YAML scalar spelling and quoting across the conversion. Helm and
    # PyYAML resolve some plain scalars differently.
    document = yaml.compose(source, Loader=ValuesLoader)
    catalogs = [(key, node) for key, node in document.value if key.value == "profiles"]
    if len(catalogs) != 1 or not isinstance(catalogs[0][1], SequenceNode):
        raise ValueError("Declare the profiles list explicitly once in the values file")
    catalog_key, catalog = catalogs[0]
    providers = provider_keys()
    profiles = []
    converted = 0
    for index, node in enumerate(catalog.value):
        location = f"profiles[{index}]"
        definition = values["profiles"][index]
        try:
            provider = _provider_key(definition, providers)
        except ValueError as exc:
            raise ValueError(f"{location}: {exc}") from None

        fields = {}
        for key, entry in node.value:
            if key.value in fields:
                raise ValueError(f"{location} contains a duplicate field")
            fields[key.value] = (key, entry)
        if "ui" in fields:
            node = MappingNode(node.tag, [(ScalarNode(YAML_STRING, "admin"), entry) if key.value == "ui" else (key, entry) for key, entry in node.value], flow_style=node.flow_style)
        if "integrations" in definition:
            ports = definition["integrations"].get("exposedPorts")
            if ports is not None:
                integrations = fields.get("integrations")
                if not integrations or not isinstance(integrations[1], MappingNode):
                    raise ValueError(
                        f"{location}: expand merged integrations before conversion"
                    )
                items = integrations[1].value
                entry = next((v for k, v in items if k.value == "exposedPorts"), None)
                if entry is None:
                    raise ValueError(
                        f"{location}: expand merged exposedPorts before conversion"
                    )
                block = MappingNode(
                    YAML_MAP, [(k, v) for k, v in items if k.value != "exposedPorts"]
                )
                new_fields = [
                    (k, block if k.value == "integrations" else v)
                    for k, v in node.value
                ]
                admin_node = next(
                    (v for k, v in new_fields if k.value == "admin"), None
                )
                if admin_node is not None and not isinstance(admin_node, MappingNode):
                    raise ValueError(f"{location}: admin must be a mapping")
                admin_items = list(admin_node.value) if admin_node else []
                admin_items.append((ScalarNode(YAML_STRING, "exposedPorts"), entry))
                new_fields = [(k, v) for k, v in new_fields if k.value != "admin"]
                new_fields.append(
                    (
                        ScalarNode(YAML_STRING, "admin"),
                        MappingNode(YAML_MAP, admin_items),
                    )
                )
                node = MappingNode(node.tag, new_fields, flow_style=node.flow_style)
            converted += int("ui" in fields or ports is not None)
            profiles.append(node)
            continue
        if provider not in fields:
            raise ValueError(
                f"{location} must declare {provider} explicitly before conversion"
            )

        integrations = MappingNode(YAML_MAP, [fields[provider]])
        entries = [
            (ScalarNode(YAML_STRING, "integrations"), integrations)
            if key.value == provider
            else (key, entry)
            for key, entry in node.value
            if key.value == provider or key.value not in providers
        ]
        profiles.append(MappingNode(node.tag, entries, flow_style=node.flow_style))
        converted += 1

    if not converted:
        return source, 0
    replacement = SequenceNode(catalog.tag, profiles, flow_style=catalog.flow_style)
    document.value = [
        (key, replacement if key is catalog_key else node)
        for key, node in document.value
    ]
    output = yaml.serialize(document, Dumper=ValuesDumper)
    for index, definition in enumerate(yaml.load(output, Loader=ValuesLoader)["profiles"]):
        try:
            normalize_definition(definition)
        except ValueError as exc:
            raise ValueError(
                f"profiles[{index}]: expand YAML merges that supply provider keys"
            ) from exc
    return output, converted


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("values", type=Path, help="Helm values YAML file")
    parser.add_argument(
        "--dry-run", action="store_true", help="Report how many profiles would change"
    )
    args = parser.parse_args()
    try:
        source = args.values.read_bytes().decode("utf-8")
        output, count = convert_values(source)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        parser.exit(1, f"{args.values}: invalid YAML{where}\n")
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{args.values}: {exc}\n")

    if args.dry_run:
        print(f"Would convert {count} profile{'s' if count != 1 else ''}.")
    else:
        sys.stdout.write(output)


if __name__ == "__main__":
    main()
