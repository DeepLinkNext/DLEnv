"""Plots preserve official RGB pixels without repeated PNG encoding."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image
from uenv.sdk.package_loader import load_package

ROOT = Path(__file__).resolve().parents[1]
load_package(ROOT / "packages/datasets/dscodebench")
from dscodebench import value_codec as codec, test_runner


class PlotSnapshotTests(unittest.TestCase):
    def test_png_modes_preserve_official_rgb_conversion_without_reencode(self):
        for mode in ("RGBA", "P", "L", "LA", "RGB", "1", "I;16"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "output.png"
                image = Image.new(mode, (7, 5))
                if mode == "RGBA":
                    image.putpixel((1, 2), (91, 23, 201, 0))
                elif mode == "P":
                    image.putpalette([x for i in range(256) for x in (i, 255-i, i//2)])
                    image.putpixel((1, 2), 87)
                    image.info['transparency'] = 87
                image.save(path)
                original = path.read_bytes()
                with Image.open(path) as source:
                    expected = np.array(source.convert('RGB'))
                with patch.object(Image.Image, "save", side_effect=AssertionError("redundant PNG encode")):
                    snapshot = codec.read_plot_image(path)
                    self.assertEqual(snapshot, original)
                    restored = codec.decode(codec.encode_plot_image(snapshot))
                np.testing.assert_array_equal(restored, expected)
                self.assertTrue(test_runner.values_equal(restored, expected))

    def test_snapshot_survives_next_case_and_wrong_pixels_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'output.png'
            Image.new('RGB', (10, 10), (123, 45, 67)).save(path)
            first = codec.encode_plot_image(codec.read_plot_image(path))
            Image.new('RGB', (10, 10), (123, 46, 67)).save(path)
            second = codec.encode_plot_image(codec.read_plot_image(path))
            self.assertFalse(test_runner.values_equal(codec.decode(first), codec.decode(second)))

    def test_non_png_is_canonicalized_not_accepted_by_comparison(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'output.png'
            Image.new('RGB', (10, 10), (21, 42, 63)).save(path, format='JPEG')
            with Image.open(path) as image:
                expected = np.array(image.convert('RGB'))
            with self.assertRaisesRegex(ValueError, 'format'):
                codec.decode(codec.encode_plot_image(path.read_bytes()))
            np.testing.assert_array_equal(codec.decode(codec.encode_plot_image(codec.read_plot_image(path))), expected)

    def test_decoded_pixel_bound_checked_before_pixel_allocation(self):
        with io.BytesIO() as stream:
            Image.new('RGBA', (128, 128)).save(stream, format='PNG')
            value = codec.encode_plot_image(stream.getvalue())
        with patch.object(codec, 'MAX_VALUE_BYTES', 60000), \
                patch.object(Image.Image, 'convert', side_effect=AssertionError('must reject before decode')):
            with self.assertRaisesRegex(ValueError, 'size'):
                codec.decode(value)

    def test_animated_png_preserves_only_the_official_first_frame(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'output.png'
            first = Image.new('RGBA', (8, 8), (33, 22, 11, 0))
            second = Image.new('RGBA', (8, 8), (99, 88, 77, 255))
            first.save(path, save_all=True, append_images=[second], format='PNG')
            with Image.open(path) as original:
                self.assertEqual(original.n_frames, 2)
                expected = np.array(original.convert('RGB'))
            with self.assertRaisesRegex(ValueError, 'format'):
                codec.decode(codec.encode_plot_image(path.read_bytes()))
            restored = codec.decode(codec.encode_plot_image(codec.read_plot_image(path)))
            np.testing.assert_array_equal(restored, expected)

    def test_float_tiff_native_size_is_bounded_before_rgb_conversion(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'output.png'
            Image.new('F', (128, 128)).save(path, format='TIFF', compression='tiff_lzw')
            with patch.object(codec, 'MAX_VALUE_BYTES', 60000), \
                    patch.object(Image.Image, 'convert', side_effect=AssertionError('must reject before decode')):
                with self.assertRaisesRegex(ValueError, 'size'):
                    codec.read_plot_image(path)

    def test_invalid_or_oversized_encoded_snapshot_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'output.png'
            path.write_bytes(b'not a valid image')
            with self.assertRaises(Exception):
                codec.read_plot_image(path)
            path.write_bytes(b'x'*101)
            with patch.object(codec, 'MAX_VALUE_BYTES', 100):
                with self.assertRaisesRegex(ValueError, 'size'):
                    codec.read_plot_image(path)


if __name__ == '__main__':
    unittest.main()
