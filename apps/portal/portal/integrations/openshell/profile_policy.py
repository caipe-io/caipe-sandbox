"""Merge profile-managed changes into the owner's saved OpenShell policy."""

from pathlib import PurePosixPath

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
    for key in ("filesystem", "landlock"):
        old, new = before.get(key), after.get(key)
        if old == new:
            continue
        if key == "filesystem":
            # A previous live network edit may have persisted supervisor-added paths.
            if not policy.different(before, {**before, key: result.get(key, {})}):
                result[key] = old
        if result.get(key) not in (old, new):
            raise ValueError(
                "Your file access settings and the profile both changed. "
                "Ask your administrator to review them before updating."
            )
        if new is None:
            result.pop(key, None)
        else:
            result[key] = new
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


def verify_access(saved, proposed, home):
    """Do not switch user or take away access to the retained workspace."""
    if saved.get("process") != proposed.get("process"):
        raise ValueError("Your administrator needs to check file ownership before changing the sandbox user.")
    if saved.get("filesystem") == proposed.get("filesystem"):
        return
    policy.validate_filesystem(policy.parsed(proposed).filesystem)
    filesystem = proposed.get("filesystem", {})
    paths = {str(PurePosixPath(home)), *(str(p) for p in PurePosixPath(home).parents)}
    if (not paths.intersection(filesystem.get("read_write", []))
            or paths.intersection(filesystem.get("read_only", []))):
        raise ValueError("The new file permissions could prevent saving work. Ask your administrator to check workspace access.")
