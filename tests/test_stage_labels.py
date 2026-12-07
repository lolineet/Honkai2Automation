import io
import unittest
from unittest.mock import patch

from PIL import Image

from hka.ocr import TextHit, stage_labels


def map_frame() -> bytes:
    # Sampled from the 1-3 label and the orange scenery behind it.
    image = Image.new("RGB", (1600, 900), (247, 158, 41))
    image.paste((255, 150, 0), (1120, 312, 1180, 342))
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


class StageLabelTests(unittest.TestCase):
    def test_saturated_mask_separates_1_3_from_orange_scenery(self):
        def read_mask(png, *, min_score):
            with Image.open(io.BytesIO(png)) as mask:
                self.assertEqual(mask.getpixel((100, 100)), 255)
                self.assertEqual(mask.getpixel((1900, 244)), 0)
            return [TextHit("1-3", 0.99, 1900, 244, 120, 60)]

        with patch("hka.ocr.read_text", side_effect=read_mask) as read:
            self.assertEqual(stage_labels(map_frame(), expected="1-3"),
                             [TextHit("1-3", 0.99, 1120, 312, 60, 30)])
        read.assert_called_once()

    def test_broad_mask_can_fill_missing_labels_without_replacing_primary_hits(self):
        with patch("hka.ocr.read_text", side_effect=[
                [TextHit("1-3", 0.99, 1900, 244, 120, 60)],
                [TextHit("1-3", 0.8, 1880, 230, 140, 80),
                 TextHit("bonus", 0.9, 1500, 500, 140, 60),
                 TextHit("S", 0.99, 1150, 500, 40, 60)],
        ]) as read:
            self.assertEqual(stage_labels(map_frame(), expected="BONUS"), [
                TextHit("1-3", 0.99, 1120, 312, 60, 30),
                TextHit("BONUS", 0.9, 920, 440, 70, 30),
            ])
        self.assertEqual(read.call_count, 2)
