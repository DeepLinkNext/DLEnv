import unittest

import numpy as np

from dscodebench.exchange import read_stream, read_values, value_records, write_stream
from dscodebench.value_codec import decode, encode


class TestScalarStream(unittest.TestCase):
    def test_many_numpy_scalars_round_trip_within_buffer_limit(self):
        # The official numpy_32 output contains more individual scalar values
        # than the stream's buffer count, despite being a small result.
        expected = [np.int64(index) for index in range(1100)]
        files = {}
        write_stream(value_records([encode(expected)]), files.__setitem__, "outputs")
        [restored] = read_values(read_stream(files.__getitem__, "outputs"))
        self.assertEqual([int(value) for value in decode(restored)], list(range(1100)))

    def test_rejects_malformed_inline_scalar(self):
        value = {"type": "ndarray", "scalar": True, "dtype": "<i8", "shape": [], "value": "***"}
        with self.assertRaisesRegex(ValueError, "Invalid numpy scalar buffer"):
            decode(value)


if __name__ == "__main__":
    unittest.main()
