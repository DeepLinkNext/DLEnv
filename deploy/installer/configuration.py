"""Pure policy for updates to an existing node configuration."""
import json


def configuration_changes(before, after):
    """Ordinary updates do not migrate storage, identities, endpoints or runtimes."""
    from copy import deepcopy
    if set(before) != set(after):
        raise ValueError("Changing installed service roles requires migration")
    mutable = {
        "server": [("queue_capacity",)],
        "worker": [("components",), ("capacity",), ("capabilities",), ("resource_capacity",),
                   ("runtime", "model_credentials_file"), ("runtime", "preparation")],
        "hub": [("rate_limit",), ("cors",), ("database", "max_connections")],
    }
    changed = []
    for role in before:
        if json.dumps(before[role], sort_keys=True) == json.dumps(after[role], sort_keys=True):
            continue
        left, right = deepcopy(before[role]), deepcopy(after[role])
        for keys in mutable[role]:
            for config in (left, right):
                parent = config
                for key in keys[:-1]:
                    parent = parent.get(key, {})
                parent.pop(keys[-1], None)
        if json.dumps(left, sort_keys=True) != json.dumps(right, sort_keys=True):
            raise ValueError(f"{role}: storage, addresses, TLS, identity and execution runtime changes require migration")
        changed.append(role)
    return changed
