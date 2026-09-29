import unittest

from dscodebench.exchange import MAX_NESTING, read_values, value_records, write_stream
from dscodebench.value_codec import decode


def _nested_list(depth):
    value = 7
    for _ in range(depth):
        value = [value]
    return value


def _stream_values(value):
    files = {}
    write_stream(value_records([value]), files.__setitem__, "outputs")
    return list(read_values((part for part in _chunks(files))))


def _chunks(files):
    from dscodebench.exchange import read_stream
    yield from read_stream(files.__getitem__, "outputs")


class TestDepth(unittest.TestCase):
    def test_official_range_nested_values_round_trip(self):
        self.assertEqual(MAX_NESTING, 256)
        self.assertEqual(_stream_values(_nested_list(150)), [_nested_list(150)])
        value = 7
        for _ in range(150):
            value = {"type": "list", "value": [value]}
        self.assertEqual(decode(value), _nested_list(150))

    def test_excessively_nested_values_still_rejected(self):
        with self.assertRaisesRegex(ValueError, "nesting limit"):
            _stream_values(_nested_list(MAX_NESTING + 1))
        value = 7
        for _ in range(MAX_NESTING + 1):
            value = {"type": "list", "value": [value]}
        with self.assertRaisesRegex(ValueError, "nesting limit"):
            decode(value)
