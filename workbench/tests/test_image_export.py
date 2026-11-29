import tempfile
import unittest
from pathlib import Path

from PIL import Image
import image_export


class ImageExportTests(unittest.TestCase):
    def test_png_roundtrip_keeps_alpha_and_dpi(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Image.new('RGBA', (32, 16), (170, 30, 20, 128))
            destination = Path(folder) / 'print.png'
            image_export.save_image(source, destination, dict(format='png', quality=1, ppi=300))
            with Image.open(destination) as saved:
                self.assertEqual(saved.getpixel((0, 0)), (170, 30, 20, 128))
                self.assertAlmostEqual(saved.info['dpi'][0], 300, places=1)
            self.assertEqual(source.mode, 'RGBA')

    def test_jpeg_composites_transparency_on_white(self):
        with tempfile.TemporaryDirectory() as folder:
            destination = Path(folder) / 'print.jpg'
            source = Image.new('RGBA', (32, 32), (255, 0, 0, 128))
            image_export.save_image(source, destination, dict(format='jpg', quality=100, ppi=150))
            with Image.open(destination) as saved:
                self.assertEqual(saved.mode, 'RGB')
                red, green, blue = saved.getpixel((16, 16))
                self.assertGreater(red, 250)
                self.assertAlmostEqual(green, 127, delta=2)
                self.assertAlmostEqual(blue, 127, delta=2)

    def test_contain_preserves_subject_and_transparent_canvas(self):
        source = Image.new('RGBA', (20, 40), (200, 40, 10, 255))
        result = image_export.resize_canvas(source, (100, 100))
        self.assertEqual(result.size, (100, 100))
        self.assertEqual(result.getchannel('A').getbbox(), (25, 0, 75, 100))
        self.assertEqual(source.size, (20, 40))

    def test_cover_and_stretch_fill_requested_size(self):
        source = Image.new('RGBA', (40, 20), (0, 150, 90, 255))
        for fit in ('cover', 'stretch'):
            with self.subTest(fit=fit):
                result = image_export.resize_canvas(source, (20, 40), fit=fit)
                self.assertEqual(result.size, (20, 40))
                self.assertEqual(result.getchannel('A').getextrema(), (255, 255))
