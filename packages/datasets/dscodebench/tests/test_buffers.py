import unittest

from dscodebench.exchange import MAX_BUFFERS, read_values, value_records, write_stream, read_stream


def roundtrip(value):
    files = {}
    write_stream(value_records([value]), files.__setitem__, "outputs")
    return list(read_values(read_stream(files.__getitem__, "outputs")))


class TestBufferBound(unittest.TestCase):
    def test_exact_buffer_boundary(self):
        value = [memoryview(b"x") for _ in range(MAX_BUFFERS)]
        self.assertEqual(len(roundtrip(value)[0]), MAX_BUFFERS)

    def test_excess_buffers_still_rejected(self):
        with self.assertRaisesRegex(ValueError, "Grading value buffer limit"):
            roundtrip([memoryview(b"x") for _ in range(MAX_BUFFERS + 1)])
