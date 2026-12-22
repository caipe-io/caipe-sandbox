"""Merge profile-managed network changes into the owner's saved OpenShell policy."""

from copy import deepcopy

from . import policy


def _merge_rule(name, old, new, saved):
    if saved == old or saved == new:
        return new
    conflict = ValueError(
        f"Your edits overlap the profile changes to network rule '{name}'. "
        "Review that rule in Network & Security before updating."
    )
    if None in (old, new, saved):
        raise conflict

    # Endpoints inherit the rule's binary and other selectors. Never change their scope.
    def selectors(rule):
        return {k: v for k, v in rule.items() if k != "endpoints"}

    if selectors(old) != selectors(new) or selectors(old) != selectors(saved):
        raise conflict

    def by_host(rule):
        hosts = {}
        for endpoint in rule.get("endpoints", []):
            hosts.setdefault(endpoint.get("host", "").lower(), []).append(endpoint)
        return hosts

    before, after, local = map(by_host, (old, new, saved))
    changed = {host for host in before.keys() | after.keys() if before.get(host) != after.get(host)}
    for host in changed:
        if local.get(host) not in (before.get(host), after.get(host)):
            raise conflict
    if not changed:
        return saved
    endpoints = [
        ep for ep in saved.get("endpoints", []) if ep.get("host", "").lower() not in changed
    ] + [ep for ep in new.get("endpoints", []) if ep.get("host", "").lower() in changed]
    return {**selectors(saved), "endpoints": endpoints}


def merge(current, target, saved):
    before, after, result = [policy.data(policy.parsed(p)) for p in (current, target, saved)]
    for key in policy.LIVE:
        old, new = before.get(key, {}), after.get(key, {})
        if old == new:
            continue
        if key != "network_policies":
            if result.get(key, {}) not in (old, new):
                raise ValueError("Review conflicting network middleware edits in Network & Security.")
            result[key] = new
            continue
        rules = result.setdefault(key, {})
        for name in sorted(old.keys() | new.keys()):
            if old.get(name) == new.get(name):
                continue
            rule = _merge_rule(name, old.get(name), new.get(name), rules.get(name))
            if rule is None:
                rules.pop(name, None)
            else:
                rules[name] = rule
    return result


def describe(current, target, manifest):
    candidate = deepcopy(current)
    for key in policy.LIVE:
        if key in target["policy"]:
            candidate["policy"][key] = target["policy"][key]
        else:
            candidate["policy"].pop(key, None)
    if candidate != target:
        labels = {
            "command": "startup command", "environment": "environment variables",
            "template": "sandbox image or runtime", "policy": "security settings",
        }
        changed = [key for key in sorted(candidate.keys() | target.keys()) if candidate.get(key) != target.get(key)]
        if candidate != current and changed == ["template"]:
            raise ValueError(
                "This update combines network and runtime changes. "
                "Ask your administrator to publish them separately."
            )
        fields = ", ".join(dict.fromkeys(labels.get(k, "startup settings") for k in changed))
        raise ValueError(
            f"This update changes your sandbox’s {fields}. A restart alone won’t apply these changes. "
            "You can keep working here. Ask your administrator how to get the new settings."
        )
    return policy.descriptor["id"], {
        "policy": merge(current["policy"], target["policy"], manifest["spec"]["policy"])
    }
