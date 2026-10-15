"""Explicit repairs for the pinned DSCodeBench source; never applied during scoring."""
from copy import deepcopy
import hashlib

_CLUSTER_DOMAIN_SUFFIX = """

from sklearn import preprocessing as _pre, cluster as _cluster

def _validate_cluster_input_and_advance_rng(args):
    input_data, channel, clustering = args
    data = _pre.StandardScaler().fit_transform(input_data['sg_filtered'][channel])
    piezo = _pre.StandardScaler().fit_transform(input_data['sg_filtered']['piezoresponse'])
    partition = _cluster.KMeans(n_clusters=clustering['initial_clusters']).fit_predict(piezo)
    if np.any(partition == 1):
        _cluster.KMeans(n_clusters=clustering['a_clusters']).fit(data[partition == 1])
    if np.any(partition == 0):
        _cluster.KMeans(n_clusters=clustering['c_clusters']).fit(data[partition == 0])

def test_case_input_generator(n=200):
    # Keep the original 200 draws and declared clustering difficulty. Check
    # the input domain against the same seeded clustering operations; regenerate
    # only the piezo input when a nonempty child has too few samples.
    initial_state = np.random.get_state()
    values = _original_test_case_input_generator(n)
    final_state = np.random.get_state()
    replacements = np.random.RandomState()
    replacements.set_state(final_state)
    np.random.set_state(initial_state)
    try:
        for args in values:
            before = np.random.get_state()
            for attempt in range(100):
                np.random.set_state(before)
                try:
                    _validate_cluster_input_and_advance_rng(args)
                    break
                except ValueError as error:
                    if 'n_samples=' not in str(error) or 'n_clusters=' not in str(error):
                        raise
                    piezo = args[0]['sg_filtered']['piezoresponse']
                    args[0]['sg_filtered']['piezoresponse'] = replacements.rand(*piezo.shape)
            else:
                raise ValueError('CLUSTER_INPUT_DOMAIN_GENERATION_EXHAUSTED')
    finally:
        np.random.set_state(final_state)
    return values
"""


# Original source hashes prevent applying historical edits to a changed upstream.
REPAIRS = {
    "pandas_43": ("test_script", "17b5ddbbd8d2df8942efcdb5d22e3e6e7da3656596a93c2ac247859e1c04d19b", "clf = xgb.Booster()", "clf = xgb.Booster(params={'num_feature': num_features})"),
    "sklearn_71": ("test_script", "ff90a898ef69237ed4e3277f96e96bca830c063fce1889c969fd782c45b7f439", "def test_case_input_generator(n=200):", "def _original_test_case_input_generator(n=200):"),
    "matplotlib_104": ("ground_truth_code", "a6d1b8ad9363f48ff741d3d8dc460928558c0e0acc17bbc56c3c358129bda074", "    return ax", "    plt.savefig('output.png')\n    return ax"),
}


# Zero weight does not mask NaN/Inf from torch.empty. Pin this source edit
# instead of changing allocation behavior or tolerance during scoring.
INITIAL_ACCUMULATOR_SOURCE_SHA = "cb982294e1df9530d813b6bb5d85e22d12354e92759da1a8b8514d5d264373cc"
INITIAL_ACCUMULATOR_CORRECTED_SHA = "ceea6d25e94ad52e971c2b073e31840128d668d9f9aaaf012de8606a484091f5"


def repair_rows(rows):
    """Return a new full input and per-field provenance; leave the source untouched."""
    result = deepcopy(rows)
    indexed = {row["problem_id"]: row for row in result}
    if len(indexed) != len(result) or not REPAIRS.keys() <= indexed.keys():
        raise ValueError("DSCODEBENCH_REPAIR_SOURCE_IDS_MISMATCH")
    changes = []
    for sample_id, (field, expected, needle, replacement) in REPAIRS.items():
        original = indexed[sample_id][field]
        digest = hashlib.sha256(original.encode()).hexdigest()
        if digest != expected or original.count(needle) != 1:
            raise ValueError("DSCODEBENCH_REPAIR_SOURCE_CHANGED: " + sample_id)
        corrected = original.replace(needle, replacement)
        if sample_id == "sklearn_71":
            corrected += _CLUSTER_DOMAIN_SUFFIX
        indexed[sample_id][field] = corrected
        changes.append(dict(sample_id=sample_id, field=field, before_sha256=digest,
                            after_sha256=hashlib.sha256(corrected.encode()).hexdigest()))
    matched = [row for row in result
               if hashlib.sha256(row["ground_truth_code"].encode()).hexdigest()
               == INITIAL_ACCUMULATOR_SOURCE_SHA]
    if len(matched) != 1:
        raise ValueError("DSCODEBENCH_INITIAL_ACCUMULATOR_SOURCE_CHANGED")
    row = matched[0]
    original = row["ground_truth_code"]
    if original.count("torch.empty(3)") != 2:
        raise ValueError("DSCODEBENCH_INITIAL_ACCUMULATOR_SOURCE_CHANGED")
    corrected = original.replace("torch.empty(3)", "torch.zeros(3)")
    corrected_sha = hashlib.sha256(corrected.encode()).hexdigest()
    if corrected_sha != INITIAL_ACCUMULATOR_CORRECTED_SHA:
        raise ValueError("DSCODEBENCH_INITIAL_ACCUMULATOR_REPAIR_CHANGED")
    row["ground_truth_code"] = corrected
    changes.append(dict(sample_id=row["problem_id"], field="ground_truth_code",
                        before_sha256=INITIAL_ACCUMULATOR_SOURCE_SHA,
                        after_sha256=corrected_sha))
    return result, changes
