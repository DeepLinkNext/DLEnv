"""Data-only transport for scientific test values. Never deserialize pickle.

Unsupported runtime objects are an explicit test execution error. No class/module name
from a candidate is imported, and no executable serialization hook is decoded.
"""

import base64
import datetime
import math


def encode(value):
    if value is None or type(value) in (bool, int, str):
        return value
    if type(value) is float:
        return (
            value if math.isfinite(value) else {"type": "float", "value": repr(value)}
        )
    if type(value) is complex:
        return {"type": "complex", "value": [encode(value.real), encode(value.imag)]}
    if type(value) in (list, tuple, set, frozenset):
        return {"type": type(value).__name__, "value": [encode(v) for v in value]}
    if type(value) is dict:
        return {
            "type": "dict",
            "value": [[encode(k), encode(v)] for k, v in value.items()],
        }
    if type(value) is bytes:
        return {"type": "bytes", "value": base64.b64encode(value).decode()}
    if type(value) in (datetime.date, datetime.datetime, datetime.time):
        return {"type": type(value).__name__, "value": value.isoformat()}
    if type(value) is datetime.timedelta:
        return {
            "type": "timedelta",
            "value": [value.days, value.seconds, value.microseconds],
        }
    module = type(value).__module__.split(".")[0]
    if module in ("numpy", "pandas", "torch", "scipy"):
        import numpy as np

        if isinstance(value, np.ma.MaskedArray):
            return {
                "type": "masked",
                "value": [encode(value.data), encode(np.ma.getmaskarray(value))],
            }
        if isinstance(value, (np.ndarray, np.generic)):
            array = np.asarray(value)
            if array.dtype.kind == "O":
                return {
                    "type": "object_array",
                    "value": encode(list(array.flat)),
                    "shape": list(array.shape),
                }
            if array.dtype.fields or array.dtype.kind not in "biufcmMSU":
                raise TypeError("Unsupported numpy dtype")
            return {
                "type": "ndarray",
                "scalar": isinstance(value, np.generic),
                "dtype": array.dtype.str,
                "shape": list(array.shape),
                "value": base64.b64encode(array.tobytes()).decode(),
            }
        if module == "pandas":
            import pandas as pd

            if value is pd.NA or value is pd.NaT:
                return {
                    "type": "pandas_missing",
                    "value": "NA" if value is pd.NA else "NaT",
                }
            if isinstance(value, pd.Timestamp):
                return {"type": "timestamp", "value": value.isoformat()}
            if isinstance(value, pd.Timedelta):
                return {"type": "pandas_timedelta", "value": value.value}
            if isinstance(value, pd.MultiIndex):
                return {
                    "type": "multiindex",
                    "value": encode(value.tolist()),
                    "names": encode(list(value.names)),
                }
            if isinstance(value, pd.Index):
                return {
                    "type": "index",
                    "value": encode(value.tolist()),
                    "name": encode(value.name),
                }
            if isinstance(value, pd.Series):
                return {
                    "type": "series",
                    "value": encode(value.tolist()),
                    "dtype": str(value.dtype),
                    "index": encode(value.index),
                    "name": encode(value.name),
                }
            if isinstance(value, pd.DataFrame):
                return {
                    "type": "frame",
                    "value": [encode(value.iloc[:, i]) for i in range(value.shape[1])],
                    "index": encode(value.index),
                    "columns": encode(value.columns),
                }
        if module == "torch":
            return {"type": "tensor", "value": encode(value.detach().cpu().numpy())}
        if module == "scipy":
            from scipy import sparse

            if sparse.issparse(value):
                csr = value.tocsr()
                return {
                    "type": "sparse",
                    "value": [
                        encode(csr.data),
                        encode(csr.indices),
                        encode(csr.indptr),
                    ],
                    "shape": list(csr.shape),
                }
    raise TypeError("Unsupported test value: " + type(value).__name__)


def decode(value, depth=0):
    if depth > 100:
        raise ValueError("Test value nesting limit")
    if value is None or type(value) in (bool, int, float, str):
        return value
    if type(value) is not dict or "type" not in value or "value" not in value:
        raise ValueError("Invalid test value")
    kind, data = value["type"], value["value"]
    def unpack(item):
        return decode(item, depth + 1)
    if kind in ("list", "tuple", "set", "frozenset"):
        return {"list": list, "tuple": tuple, "set": set, "frozenset": frozenset}[kind](
            unpack(v) for v in data
        )
    if kind == "dict":
        return {unpack(k): unpack(v) for k, v in data}
    if kind == "float" and data in ("nan", "inf", "-inf"):
        return float(data)
    if kind == "complex":
        return complex(*map(unpack, data))
    if kind == "bytes":
        return base64.b64decode(data, validate=True)
    if kind in ("date", "datetime", "time"):
        return getattr(datetime, kind).fromisoformat(data)
    if kind == "timedelta":
        return datetime.timedelta(days=data[0], seconds=data[1], microseconds=data[2])
    if kind in ("ndarray", "object_array", "masked"):
        import numpy as np

        if kind == "masked":
            return np.ma.array(unpack(data[0]), mask=unpack(data[1]))
        if kind == "object_array":
            elements = unpack(data)
            array = np.empty(len(elements), dtype=object)
            for index, item in enumerate(elements):
                array[index] = item
            return array.reshape(value["shape"])
        dtype = np.dtype(value["dtype"])
        if dtype.fields or dtype.kind not in "biufcmMSU" or dtype.itemsize == 0:
            raise ValueError("Unsupported numpy dtype")
        array = (
            np.frombuffer(base64.b64decode(data, validate=True), dtype=dtype)
            .copy()
            .reshape(value["shape"])
        )
        return array[()] if value["scalar"] else array
    if kind in (
        "series",
        "frame",
        "index",
        "multiindex",
        "timestamp",
        "pandas_timedelta",
        "pandas_missing",
    ):
        import pandas as pd

        if kind == "timestamp":
            return pd.Timestamp(data)
        if kind == "pandas_timedelta":
            return pd.Timedelta(data, unit="ns")
        if kind == "pandas_missing" and data in ("NA", "NaT"):
            return pd.NA if data == "NA" else pd.NaT
        if kind == "index":
            return pd.Index(unpack(data), name=unpack(value["name"]))
        if kind == "multiindex":
            return pd.MultiIndex.from_tuples(unpack(data), names=unpack(value["names"]))
        if kind == "series":
            return pd.Series(
                unpack(data),
                index=unpack(value["index"]),
                name=unpack(value["name"]),
                dtype=value["dtype"],
            )
        if kind == "frame":
            frame = (
                pd.concat([unpack(v) for v in data], axis=1)
                if data
                else pd.DataFrame(index=unpack(value["index"]))
            )
            frame.columns = unpack(value["columns"])
            return frame
    if kind == "tensor":
        import torch

        return torch.from_numpy(unpack(data))
    if kind == "sparse":
        from scipy import sparse

        return sparse.csr_matrix(tuple(unpack(v) for v in data), shape=value["shape"])
    raise ValueError("Unsupported test value type")
