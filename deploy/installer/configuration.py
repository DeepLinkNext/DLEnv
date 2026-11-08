"""Pure policy for updates to an existing node configuration."""
import json


def validate_additive_process_profile(before, after):
    from copy import deepcopy
    from pathlib import PurePosixPath
    import posixpath
    if set(before)!=set(after) or 'worker' not in before:
        raise ValueError('ADDITIVE_PROFILE_ROLES_CHANGED')
    old=before['worker']['runtime'];new=after['worker']['runtime']
    additions=set(new['process_profiles'])-set(old['process_profiles'])
    if len(additions)!=1 or not set(old['process_profiles'])<=set(new['process_profiles']):
        raise ValueError('EXACTLY_ONE_NEW_PROCESS_PROFILE_REQUIRED')
    name=next(iter(additions));profile=new['process_profiles'][name]
    if set(profile)!={'rootfs','bubblewrap','cgroup_parent'}:
        raise ValueError('PROCESS_PROFILE_FIELDS_CHANGED')
    path=PurePosixPath(profile['rootfs'])
    if not path.is_absolute() or '..' in path.parts or any(posixpath.normpath('/'+profile['rootfs'].lstrip('/'))==posixpath.normpath('/'+v['rootfs'].lstrip('/')) for v in old['process_profiles'].values()):
        raise ValueError('INDEPENDENT_ABSOLUTE_PROFILE_ROOTFS_REQUIRED')
    if not any(all(profile[k]==v[k] for k in ('bubblewrap','cgroup_parent')) for v in old['process_profiles'].values()):
        raise ValueError('PROCESS_PROFILE_EXECUTOR_CHANGED')
    left=before['worker']['components']['datasets'];right=after['worker']['components']['datasets']
    if len(left)!=len(right):raise ValueError('DATASET_SELECTION_COVERAGE_CHANGED')
    changed=[i for i,(a,b) in enumerate(zip(left,right)) if a!=b]
    if len(changed)!=1:raise ValueError('EXACTLY_ONE_DATASET_PROFILE_BINDING_REQUIRED')
    i=changed[0];a=deepcopy(left[i]);b=deepcopy(right[i])
    if b.pop('process_profiles',None)!=[name]:raise ValueError('UNIQUE_NEW_PROFILE_BINDING_REQUIRED')
    a.pop('process_profiles',None)
    if json.dumps(a,sort_keys=True)!=json.dumps(b,sort_keys=True):raise ValueError('DATASET_IDENTITY_CHANGED')
    normalized=deepcopy(after);normalized['worker']['runtime']['process_profiles'].pop(name)
    normalized['worker']['components']['datasets'][i]=deepcopy(left[i])
    if json.dumps(normalized,sort_keys=True)!=json.dumps(before,sort_keys=True):raise ValueError('UNRELATED_CONFIGURATION_CHANGED')
    return name


def configuration_changes(before, after, *, additive_process_profile=False):
    """Ordinary updates do not migrate storage, identities, endpoints or runtimes."""
    from copy import deepcopy
    if additive_process_profile:
        validate_additive_process_profile(before, after)
        return ["worker"]
    if set(before) != set(after):
        raise ValueError("Changing installed service roles requires migration")
    mutable = {
        "server": [("queue_capacity",), ("instance_interaction_queue_capacity",)],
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


def migrate_worker_configuration(config):
    """One-time generation migration; runtime has one preparation path."""
    from copy import deepcopy
    value = deepcopy(config)
    preparation = value.get("runtime", {}).get("preparation", {})
    if "mode" in preparation:
        if preparation["mode"] not in {"eager", "on_demand"}:
            raise ValueError("INVALID_LEGACY_PREPARATION_MODE")
        del preparation["mode"]
    return value
