"""Data-only transport for scientific test values. Never deserialize pickle.

Unsupported runtime objects are an explicit test execution error. No class/module name
from a candidate is imported, and no executable serialization hook is decoded.
"""

from collections import OrderedDict
import base64
import datetime
import io
import math
import re
import uuid
import weakref
from dataclasses import dataclass, fields, is_dataclass

if __package__:
    from .exchange import MAX_NESTING, MAX_VALUE_BYTES
else:
    from exchange import MAX_NESTING, MAX_VALUE_BYTES


@dataclass(frozen=True)
class ScientificValue:
    """Data required for comparison, without rebuilding executable models."""

    kind: str
    value: object


_SCIPY_DISTRIBUTIONS = None
_DISTRIBUTION_IDENTITIES = weakref.WeakKeyDictionary()


def scipy_distributions():
    """Snapshot genuine public objects before solution code can replace them."""
    global _SCIPY_DISTRIBUTIONS
    if _SCIPY_DISTRIBUTIONS is None:
        import scipy.stats as stats
        _SCIPY_DISTRIBUTIONS = {
            name: value for name, value in sorted(vars(stats).items())
            if not name.startswith("_") and isinstance(value, stats.rv_continuous)
        }
    return _SCIPY_DISTRIBUTIONS


def scipy_distribution_name(value):
    return next((name for name, original in scipy_distributions().items() if value is original), None)


def _plot_dimensions(image):
    # Bound both native decoding and the upstream RGB conversion before loading
    # pixels. Four bytes also covers RGBA, palette expansion and 16-bit PNGs.
    bytes_per_pixel = max(3, len(image.getbands()), 4 if image.mode in ("I", "I;16", "F") else 0)
    if image.width * image.height * bytes_per_pixel > MAX_VALUE_BYTES:
        raise ValueError("Invalid plot image size")


def read_plot_image(path):
    """Snapshot each case before its output file is overwritten by the next."""
    from PIL import Image

    with open(path, "rb") as source:
        data = source.read(MAX_VALUE_BYTES + 1)
    if len(data) > MAX_VALUE_BYTES:
        raise ValueError("Invalid plot image buffer size")
    with Image.open(io.BytesIO(data)) as image:
        _plot_dimensions(image)
        if image.format == "PNG" and image.n_frames == 1:
            return data
        # Upstream reads frame zero with convert('RGB'), regardless of the file
        # extension. Preserve that behavior while keeping transport PNG-only.
        with io.BytesIO() as buffer:
            image.convert("RGB").save(buffer, format="PNG")
            data = buffer.getvalue()
        if len(data) > MAX_VALUE_BYTES:
            raise ValueError("Invalid plot image buffer size")
        return data


def encode_plot_image(data):
    """Transport the existing PNG without decoding and re-encoding its pixels."""
    if not isinstance(data, bytes) or len(data) > MAX_VALUE_BYTES:
        raise ValueError("Invalid plot image buffer size or type")
    return {"type": "plot_png", "value": memoryview(data)}


def normalize_keras_config(value):
    """Use the upstream Keras comparison fields; never reconstruct a model."""
    def normalize_names(item):
        if isinstance(item, list):
            return [normalize_names(child) for child in item]
        if isinstance(item, str):
            return re.sub(r"_(\d+)$", "", item)
        return item

    if isinstance(value, list):
        return [normalize_keras_config(child) for child in value]
    if isinstance(value, dict):
        return {
            key: normalize_names(child) if key in ("inbound_nodes", "input_layers") else normalize_keras_config(child)
            for key, child in value.items() if key not in ("name", "dtype", "trainable")
        }
    return value


def type_module_name(value_type):
    """Only a real module string identifies a supported scientific type."""
    module = getattr(value_type, "__module__", None)
    return module if isinstance(module, str) else ""


def encode(value):
    if value is None or type(value) in (bool, int, str):
        return value
    if type(value) is float:
        return (
            value if math.isfinite(value) else {"type": "float", "value": repr(value)}
        )
    if type(value) is complex:
        return {"type": "complex", "value": [encode(value.real), encode(value.imag)]}
    # SciPy statistical results are tuple subclasses. Compare their sequence
    # fields as the upstream evaluator does, without importing their classes.
    if isinstance(value, tuple):
        return {"type": "tuple", "value": [encode(v) for v in value]}
    if type(value) in (list, set, frozenset):
        return {"type": type(value).__name__, "value": [encode(v) for v in value]}
    if type(value) in (dict, OrderedDict):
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
    module = type_module_name(type(value)).split(".")[0]
    # Estimators can be defined by another library (e.g. LightGBM) or by the
    # solution. Follow their base classes rather than the concrete module name.
    # The guard keeps unrelated scientific values independent of sklearn.
    if any(type_module_name(base) == "sklearn.base" for base in type(value).__mro__):
        from sklearn.base import BaseEstimator

        if isinstance(value, BaseEstimator):
            return {"type": "sklearn_estimator", "value": {
                "class": type_module_name(type(value)) + "." + type(value).__qualname__,
                "params": str(value.get_params()),
            }}
    if module in ("keras", "tensorflow"):
        import tensorflow as tf
        import keras

        if isinstance(value, keras.Model):
            config = normalize_keras_config([layer.get_config() for layer in value.layers])
            return {"type": "keras_model", "value": encode(config)}
        if isinstance(value, getattr(keras, "Variable", ())):
            return {"type": "keras_variable", "value": encode(value.numpy())}
        if isinstance(value, tf.Variable):
            return {"type": "tensorflow_variable", "value": encode(value.numpy())}
        if isinstance(value, tf.Tensor):
            return {"type": "tensorflow_tensor", "value": encode(value.numpy())}
    if module == "lightgbm":
        from lightgbm import Booster, Dataset

        if isinstance(value, Booster):
            # The upstream evaluator compares dump_model(), not predictions or
            # a pickled estimator. Retain its exact dictionary equality rule.
            return {"type": "lightgbm_booster", "value": encode(value.dump_model())}
        if isinstance(value, Dataset):
            return {"type": "lightgbm_dataset", "value": encode(value.get_data())}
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
            raw = memoryview(np.ascontiguousarray(array).view(np.uint8)).cast("B") if array.size else memoryview(b"")
            # Inline tiny NumPy scalar bytes as bounded base64 metadata. The
            # official numpy32 result contains thousands of 8-byte scalars;
            # making each one a stream buffer exhausted MAX_BUFFERS at 35 KiB.
            # Keep arrays and large scalars in the existing bounded buffer path.
            if isinstance(value, np.generic) and len(raw) <= 64:
                payload = base64.b64encode(raw).decode("ascii")
            else:
                payload = raw
            return {
                "type": "ndarray",
                "scalar": isinstance(value, np.generic),
                "dtype": array.dtype.str,
                "shape": list(array.shape),
                "value": payload,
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
            if isinstance(value, pd.Interval):
                return {
                    "type": "pandas_interval",
                    "value": [encode(value.left), encode(value.right), value.closed],
                }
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
            import torch

            if isinstance(value, torch.Tensor):
                return {"type": "tensor", "value": encode(value.detach().cpu().numpy())}
            if isinstance(value, torch.nn.Sequential):
                return {"type": "torch_sequential", "value": encode((
                    len(value), [p.detach().cpu().numpy() for p in value.parameters()],
                ))}
            if isinstance(value, torch.nn.Linear):
                return {"type": "torch_linear", "value": encode((
                    value.weight.detach().cpu().numpy(),
                    None if value.bias is None else value.bias.detach().cpu().numpy(),
                ))}
            if isinstance(value, torch.utils.data.TensorDataset):
                return {"type": "torch_dataset", "value": encode(tuple(
                    t.detach().cpu().numpy() for t in value.tensors
                ))}
        if module == "scipy":
            from scipy import sparse
            from scipy.stats._multivariate import multivariate_normal_frozen
            from scipy.stats import rv_continuous

            if isinstance(value, rv_continuous):
                name = scipy_distribution_name(value)
                if name is not None:
                    identity = "global:" + name
                else:
                    # A clone with the same class/name is not the module object.
                    identity = _DISTRIBUTION_IDENTITIES.setdefault(value, "local:" + uuid.uuid4().hex)
                return {"type": "scipy_distribution", "value": {
                    "class": type_module_name(type(value)) + "." + type(value).__qualname__,
                    "identity": identity,
                }}

            # Dataclass statistical results use field equality upstream. Retain
            # the record identity and every field as data, never load its class.
            if type_module_name(type(value)).startswith("scipy.stats.") and is_dataclass(value):
                return {"type": "scipy_record", "value": encode((
                    type_module_name(type(value)) + "." + type(value).__qualname__,
                    {field.name: getattr(value, field.name) for field in fields(value)},
                ))}

            if isinstance(value, multivariate_normal_frozen):
                return {
                    "type": "multivariate_normal",
                    "value": encode((value.mean, value.cov, value.dim, value.random_state.get_state())),
                }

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
    if depth > MAX_NESTING:
        raise ValueError("Test value nesting limit")
    if value is None or type(value) in (bool, int, float, str):
        return value
    if type(value) is not dict or "type" not in value or "value" not in value:
        raise ValueError("Invalid test value")
    kind, data = value["type"], value["value"]
    def unpack(item):
        return decode(item, depth + 1)
    if kind == "plot_png":
        import numpy as np
        from PIL import Image

        if not isinstance(data, (bytes, bytearray, memoryview)) or len(data) > MAX_VALUE_BYTES:
            raise ValueError("Invalid plot image buffer")
        with Image.open(io.BytesIO(data)) as image:
            # Inspect dimensions before decoding candidate pixels. Preserve the
            # existing per-value allocation bound even for highly compressed PNG.
            if image.format != "PNG" or image.n_frames != 1:
                raise ValueError("Invalid plot image format")
            _plot_dimensions(image)
            # Exactly the official first-frame RGB conversion, including alpha
            # removal and palette expansion; never compare encoded PNG bytes.
            return np.array(image if image.mode == "RGB" else image.convert("RGB"))
    if kind == "scipy_distribution":
        if (type(data) is not dict or set(data) != {"class", "identity"}
                or type(data["class"]) is not str or not data["class"].startswith("scipy.stats.")
                or type(data["identity"]) is not str
                or re.fullmatch(r"(?:global:[A-Za-z][A-Za-z0-9_]*|local:[0-9a-f]{32})", data["identity"]) is None):
            raise ValueError("Invalid distribution identity")
        return ScientificValue(kind, data)
    if kind == "sklearn_estimator":
        if (type(data) is not dict or set(data) != {"class", "params"}
                or not all(type(item) is str for item in data.values())
                or not data["class"]):
            raise ValueError("Invalid estimator comparison parameters")
        # Class identity is comparison data only: never import or instantiate
        # the candidate's class. Upstream checks type before get_params().
        return ScientificValue(kind, data)
    if kind in ("torch_sequential", "torch_linear", "torch_dataset", "scipy_record", "lightgbm_dataset"):
        import numpy as np

        items = unpack(data)
        if kind == "torch_sequential":
            valid = (isinstance(items, tuple) and len(items) == 2
                     and type(items[0]) is int and items[0] >= 0
                     and isinstance(items[1], list)
                     and all(isinstance(v, np.ndarray) for v in items[1]))
        elif kind == "torch_linear":
            valid = (isinstance(items, tuple) and len(items) == 2
                     and isinstance(items[0], np.ndarray) and items[0].ndim == 2
                     and (items[1] is None or isinstance(items[1], np.ndarray)
                          and items[1].shape == (items[0].shape[0],)))
        elif kind == "torch_dataset":
            valid = isinstance(items, tuple) and all(isinstance(v, np.ndarray) for v in items)
        elif kind == "scipy_record":
            valid = (isinstance(items, tuple) and len(items) == 2
                     and isinstance(items[0], str) and items[0].startswith("scipy.stats.")
                     and isinstance(items[1], dict) and all(isinstance(k, str) for k in items[1]))
        else:
            valid = items is not None
        if not valid:
            raise ValueError("Invalid scientific comparison fields")
        return ScientificValue(kind, items)
    if kind == "keras_model":
        config = unpack(data)
        if not isinstance(config, list) or any(not isinstance(layer, dict) for layer in config):
            raise ValueError("Invalid Keras comparison config")
        return ScientificValue(kind, config)
    if kind in ("keras_variable", "tensorflow_variable", "tensorflow_tensor"):
        import numpy as np

        array = unpack(data)
        if not isinstance(array, (np.ndarray, np.generic)):
            raise ValueError("Invalid tensor comparison value")
        return ScientificValue(kind, array)
    if kind in ("lightgbm_booster", "multivariate_normal"):
        fields = unpack(data)
        if kind == "lightgbm_booster" and not isinstance(fields, dict):
            raise ValueError("Invalid Booster comparison data")
        if kind == "multivariate_normal" and (not isinstance(fields, tuple) or len(fields) != 4):
            raise ValueError("Invalid distribution comparison data")
        return ScientificValue(kind, fields)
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
        shape = value["shape"]
        if value["scalar"] and isinstance(data, str):
            if len(data) > 128:
                raise ValueError("Invalid numpy scalar buffer")
            try:
                data = base64.b64decode(data, validate=True)
            except (ValueError, base64.binascii.Error) as error:
                raise ValueError("Invalid numpy scalar buffer") from error
        if (not isinstance(shape, list) or len(shape) > 32
                or any(type(n) is not int or n < 0 for n in shape)
                or type(value["scalar"]) is not bool
                or (value["scalar"] and shape)
                or not isinstance(data, (bytes, bytearray, memoryview))
                or math.prod(shape) * dtype.itemsize != len(data)):
            raise ValueError("Invalid numpy buffer shape or size")
        array = np.frombuffer(data, dtype=dtype).reshape(shape)
        return array[()] if value["scalar"] else array
    if kind in (
        "series",
        "frame",
        "index",
        "multiindex",
        "timestamp",
        "pandas_timedelta",
        "pandas_missing",
        "pandas_interval",
    ):
        import pandas as pd

        if kind == "timestamp":
            return pd.Timestamp(data)
        if kind == "pandas_timedelta":
            return pd.Timedelta(data, unit="ns")
        if kind == "pandas_interval":
            if (not isinstance(data, list) or len(data) != 3
                    or data[2] not in ("left", "right", "both", "neither")):
                raise ValueError("Invalid pandas interval")
            return pd.Interval(unpack(data[0]), unpack(data[1]), closed=data[2])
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
