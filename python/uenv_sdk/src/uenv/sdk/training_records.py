"""Interpret recorded generation versions without deciding training eligibility."""


def parameter_version_bounds(record):
    """Return the reported version interval; never infer a missing version.

    A scalar identifies one version. A range is framework-provided metadata,
    not a statement about the version of each token within the response.
    """
    scalar = record.get("parameter_version")
    interval = record.get("parameter_version_range")
    if "parameter_version" in record and "parameter_version_range" in record:
        raise ValueError("MODEL_PARAMETER_VERSION_AMBIGUOUS")
    if interval is not None:
        if not isinstance(interval, dict) or set(interval) != {"min", "max"}:
            raise ValueError("MODEL_PARAMETER_VERSION_RANGE_INVALID")
        lower, upper = interval["min"], interval["max"]
        if type(lower) is not int or type(upper) is not int or not 0 <= lower <= upper:
            raise ValueError("MODEL_PARAMETER_VERSION_RANGE_INVALID")
        return lower, upper
    if type(scalar) is not int or scalar < 0:
        raise ValueError("MODEL_PARAMETER_VERSION_MISSING_OR_INVALID")
    return scalar, scalar
