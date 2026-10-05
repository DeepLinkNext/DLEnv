"""Task-image subprocess entrypoint. Each invocation has a fresh sandbox."""

import contextlib
import gc
import io
import json
import itertools
import os
import sys
import types
from pathlib import Path

import test_runner as runner
from value_codec import decode, encode, encode_plot_image, scipy_distributions, scipy_distribution_name, type_module_name
from exchange import ChunkReader, ChunkWriter, write_stream, read_stream, value_records, read_values


class DiagnosticLog(io.TextIOBase):
    """Bound Python library diagnostics independently of numerical results.

    Retain the first and last 128 KiB, including an explicit truncation notice.
    Direct native file-descriptor writes still obey the Workspace output limit.
    This stream is not a security boundary and never changes warning filters.
    """
    _EDGE_BYTES = 128 * 1024

    def __init__(self):
        self.head = bytearray()
        self.tail = bytearray()
        self.total_bytes = 0

    @property
    def encoding(self):
        return "utf-8"

    def writable(self):
        return True

    def write(self, text):
        data = text.encode("utf-8", errors="replace")
        self.total_bytes += len(data)
        count = min(len(data), self._EDGE_BYTES - len(self.head))
        self.head.extend(data[:count])
        remainder = data[count:]
        if len(remainder) >= self._EDGE_BYTES:
            self.tail[:] = remainder[-self._EDGE_BYTES:]
        else:
            self.tail.extend(remainder)
            del self.tail[:max(0, len(self.tail) - self._EDGE_BYTES)]
        return len(text)

    def render(self):
        omitted = self.total_bytes - len(self.head) - len(self.tail)
        if not omitted:
            return (self.head + self.tail).decode("utf-8", errors="replace")
        notice = f"\nDSCodeBench: omitted {omitted} diagnostic bytes; beginning and end retained.\n"
        return self.head.decode("utf-8", errors="replace") + notice + self.tail.decode("utf-8", errors="replace")


@contextlib.contextmanager
def capture_diagnostics():
    output = sys.stderr
    log = DiagnosticLog()
    try:
        with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
            yield
    finally:
        output.write(log.render())
        output.flush()


def read_file(name):
    return Path(name).read_bytes()


def write_file(name, content):
    (Path(__file__).resolve().parent / name).write_bytes(content)


def save_outputs(outputs, *, is_plot=False):
    count = 0
    def values():
        nonlocal count
        for value in outputs:
            yield encode_plot_image(value) if is_plot else encode(value)
            count += 1
            # The serialized value no longer needs the originating model.
            # Collect unreachable graph/model cycles without resetting Keras
            # naming, random seeds, or any reachable user/test state.
            del value
            if "tensorflow" in sys.modules:
                gc.collect()
    write_stream(value_records(values()), write_file, "outputs")
    return count


def has_torch_storage(value):
    """Inspect input objects without importing torch for other datasets."""
    torch = sys.modules.get("torch")
    if torch is None:
        return False
    pending, seen = [value], set()
    while pending:
        item = pending.pop()
        if id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, (torch.Tensor, torch.nn.Module, torch.UntypedStorage, torch.storage.TypedStorage)):
            return True
        if isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, (tuple, list, set, frozenset)):
            pending.extend(item)
        elif hasattr(item, "__dict__") and not isinstance(item, type):
            pending.extend(vars(item).values())
    return False


def restore_tensorflow_dataset(graph, element_spec):
    """Restore only a graph serialized by the protected reference process."""
    import tensorflow as tf

    variant = tf.raw_ops.DatasetFromGraph(graph_def=graph)
    return tf.data.experimental.from_variant(variant, element_spec)


def restore_tensorflow_variable_handle(metadata, value, name, device):
    """Restore a native variable resource, not a replacement Python object."""
    import tensorflow as tf
    from tensorflow.core.framework import cpp_shape_inference_pb2
    from tensorflow.python.eager import context
    from tensorflow.python.ops import handle_data_util

    data = cpp_shape_inference_pb2.CppShapeInferenceResult.HandleData()
    data.ParseFromString(metadata)
    item = data.shape_and_type[0]
    with tf.device(device):
        handle = tf.raw_ops.VarHandleOp(
            dtype=tf.dtypes.as_dtype(item.dtype), shape=tf.TensorShape(item.shape),
            shared_name=context.anonymous_name(), container="",
        )
        handle_data_util.set_handle_data(handle, data)
        if value is not None:
            tf.raw_ops.AssignVariableOp(resource=handle, value=value)
    handle._name = name
    return handle


def restore_tensorflow_variable(handle, options):
    from tensorflow.python.ops.resource_variable_ops import ResourceVariable

    return ResourceVariable(handle=handle, **options)


def restore_scipy_distribution(name):
    return scipy_distributions()[name]


def restore_numpy_random_state(state):
    import numpy as np
    np.random.set_state(state)
    return np.random.mtrand._rand


def trusted_input_pickle():
    """Use framework graph export for Dataset resources, preserving pickle memo."""
    from joblib.externals import cloudpickle

    class InputPickler(cloudpickle.CloudPickler):
        def reducer_override(self, value):
            np = sys.modules.get("numpy")
            if np is not None and value is np.random.mtrand._rand:
                return restore_numpy_random_state, (value.get_state(),)
            if type_module_name(type(value)).startswith("scipy.stats."):
                name = scipy_distribution_name(value)
                if name is not None:
                    # Native state restores RNG/custom attributes while pickle's
                    # memo retains aliases. Never promote a same-name clone.
                    return restore_scipy_distribution, (name,), value.__getstate__()
            tf = sys.modules.get("tensorflow")
            if tf is not None and isinstance(value, tf.Variable):
                from tensorflow.python.ops.resource_variable_ops import ResourceVariable

                if type(value) is ResourceVariable:
                    # Keep native handle aliases, without replacing distributed
                    # or user-defined Variable subclasses with a base variable.
                    return restore_tensorflow_variable, (value.handle, {
                        "shape": value.shape, "dtype": value.dtype, "name": value.name,
                        "trainable": value.trainable, "constraint": value.constraint,
                        "synchronization": value.synchronization, "aggregation": value.aggregation,
                    })
            if tf is not None and isinstance(value, tf.Tensor) and value.dtype == tf.resource:
                from tensorflow.python.ops import handle_data_util

                data = handle_data_util.get_handle_data(value)
                if data is None or not data.is_set or len(data.shape_and_type) != 1:
                    raise TypeError("Unsupported TensorFlow resource handle metadata")
                dtype = tf.dtypes.as_dtype(data.shape_and_type[0].dtype)
                initialized = bool(tf.raw_ops.VarIsInitializedOp(resource=value))
                contents = tf.raw_ops.ReadVariableOp(resource=value, dtype=dtype) if initialized else None
                return restore_tensorflow_variable_handle, (
                    data.SerializeToString(), contents, value._name, value.device,
                )
            if tf is not None and isinstance(value, tf.data.Dataset):
                # Materializing elements changes lazy/random/infinite datasets.
                # Serialize the graph instead; explicitly reject external state
                # that cannot be captured rather than dropping its resources.
                graph = tf.raw_ops.DatasetToGraphV2(
                    input_dataset=tf.data.experimental.to_variant(value),
                    external_state_policy=tf.data.experimental.ExternalStatePolicy.FAIL.value,
                    strip_device_assignment=False,
                ).numpy()
                return restore_tensorflow_dataset, (graph, value.element_spec)
            return super().reducer_override(value)

    module = types.ModuleType("dscodebench_trusted_input_pickle")
    module.Pickler = InputPickler
    return module


def save_inputs(inputs):
    # Only reference-generated trusted inputs may use executable serialization.
    # Outputs never enter this path. A single graph preserves cross-case aliases.
    writer = ChunkWriter(write_file, "inputs")
    pickle_module = trusted_input_pickle()
    use_torch = has_torch_storage(inputs)
    writer.write(b"DSINPUT1" + (b"T" if use_torch else b"P"))
    if use_torch:
        import torch

        # torch.save stores tensors separately from the pickle metadata. Ordinary
        # cloudpickle embeds each Storage's large bytes in its retained memo.
        torch.save(inputs, writer, pickle_module=pickle_module)
    else:
        pickle_module.Pickler(writer).dump(inputs)
    writer.finish()


def load_inputs():
    from joblib.externals import cloudpickle

    with ChunkReader(read_file, "inputs") as header:
        format_tag = header.read(9)
    with ChunkReader(read_file, "inputs", start=9) as reader:
        if format_tag == b"DSINPUT1T":
            import torch

            # This archive is produced by the protected reference stage and
            # restored only in the candidate sandbox; never load candidate output.
            return torch.load(reader, weights_only=False)
        if format_tag == b"DSINPUT1P":
            return cloudpickle.load(reader)
    raise ValueError("Invalid trusted input format")


def main(request):
    mode = request["mode"]
    if mode in ("reference", "candidate"):
        imports = runner.get_library_from_code(request["code"] + "\n" + request.get("test_script", ""))
        if any(name.split(".")[0] == "scipy" for name, _ in imports):
            scipy_distributions()
    if mode == "reference":
        code = runner.prepare_exec_code(
            request["code"],
            request["test_script"],
            random_seed=request["seed"],
            test_case_number=request["num_tests"],
            is_matplotlib_or_seaborn=request["is_plot"],
        )
        # Official generators can produce callables, dtype classes and fitted
        # estimators. Only this protected reference process produces this blob;
        # it is restored exclusively inside the candidate's fresh sandbox.
        # joblib is already part of the DSCodeBench scientific environment.
        with runner.execute_cases(code) as (inputs, outputs):
            save_inputs(inputs)
            return {"count": save_outputs(outputs, is_plot=request["is_plot"])}
    if mode == "candidate":
        code = runner.prepare_exec_code(
            request["code"],
            "",
            random_seed=request["seed"],
            is_matplotlib_or_seaborn=request["is_plot"],
            is_ground_truth_code=False,
        )
        inputs = load_inputs()
        with runner.execute_cases(code, inputs) as (_, outputs):
            return {"count": save_outputs(outputs, is_plot=request["is_plot"])}
    if mode == "compare":
        reference = (decode(value) for value in read_values(read_stream(read_file, "reference")))

        def candidates():
            try:
                for value in read_values(read_stream(read_file, "candidate")):
                    yield decode(value)
            except Exception:
                # Invalid candidate data cannot turn into a scoring failure or
                # drop the remaining reference cases. Missing outputs fail.
                return

        missing = object()
        flags = [int(expected is not missing and actual is not missing and runner.values_equal(actual, expected))
                 for expected, actual in itertools.zip_longest(reference, candidates(), fillvalue=missing)]
        return {"flags": flags}
    raise ValueError("Unknown evaluator mode")


if __name__ == "__main__":
    # Independent test programs run concurrently across tasks. Keep scientific
    # libraries single-threaded in every stage instead of using host CPU count
    # inside a task's much smaller CPU quota. This is not a security boundary.
    for variable in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS",
                     "TF_NUM_INTRAOP_THREADS", "TF_NUM_INTEROP_THREADS"):
        os.environ[variable] = "1"
    # CPU Conv2D with channels_first (keras_53) requires the oneDNN kernels.
    # Apply identically to reference and candidate before TensorFlow imports.
    os.environ["TF_ENABLE_ONEDNN_OPTS"] = "1"
    request = json.loads(Path(sys.argv[1]).read_text())
    with capture_diagnostics():
        result = main(request)
    # Numerical test inputs/outputs may be much larger than a log or RPC frame.
    # Backend returns this private result file only to the protected evaluator.
    Path(sys.argv[2]).write_text(json.dumps(result, allow_nan=False), encoding="utf-8")
