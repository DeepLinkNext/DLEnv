"""Reference views consumed by slime's native training and evaluation datasets."""
import json
import os
from pathlib import Path

from ...training_data import PreparedTrainingInput


def project(source, destination, *, partition):
    if partition not in {"train", "validation"}:
        raise ValueError("INVALID_TRAINING_PARTITION")
    rows = PreparedTrainingInput(source)
    with Path(destination).open("x", encoding="utf-8") as stream:
        os.chmod(destination, 0o600)
        for index in range(len(rows)):
            rows[index]
            reference = {"partition": partition, "row": index,
                         "digest": rows.digests[str(Path(source).resolve())]}
            stream.write(json.dumps({"text": "", "metadata": {"uenv_input": reference}}) + "\n")
    return len(rows)


def read_sample(partitions, sample, *, evaluation=False):
    reference = sample.metadata.get("uenv_input")
    if not isinstance(reference, dict) or set(reference) != {"partition", "row", "digest"}:
        raise ValueError("INVALID_UENV_SAMPLE_REFERENCE")
    partition = "validation" if evaluation else "train"
    if reference["partition"] != partition:
        raise ValueError("TRAINING_PARTITION_MISMATCH")
    rows = partitions[partition]
    index = reference["row"]
    if type(index) is not int or not 0 <= index < len(rows):
        raise ValueError("INVALID_UENV_SAMPLE_REFERENCE")
    if reference["digest"] != rows.digests[rows.records[index][0]]:
        raise ValueError("UENV_PREPARED_INPUT_CHANGED")
    return rows[index]
