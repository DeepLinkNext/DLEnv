"""Synthetic immutable publications for tests that do not exercise the Hub builder."""
from copy import deepcopy
from uenv.sdk.data_preparation import sample_entry, _digest
from uenv.sdk.schema_registry import canonical_bytes


def release_for(component, samples):
    component = {"digest": "sha256:" + "0" * 64, **component}
    samples = list(samples)
    index = {"samples": [sample_entry(s) for s in samples]}

    def reference(value):
        return {"uri": "fixture.json", "digest": _digest(value),
                "size_bytes": len(canonical_bytes(value)), "media_type": "application/json"}

    return {"manifest": {"release_format": "dataset.v1",
            "dataset": deepcopy(samples[0]["task"]["dataset"]),
            "dataset_package": deepcopy(component), "files": [reference(samples)],
            "schemas": [], "artifacts": [], "execution_index": reference(index)},
            "execution_index": index}


def install_samples(client, component, samples):
    from uenv.sdk.data_preparation import validate_dataset_releases
    client._dataset_releases = validate_dataset_releases([release_for(component, samples)])
