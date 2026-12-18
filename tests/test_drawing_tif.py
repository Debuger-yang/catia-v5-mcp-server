"""Synthetic sheet tests. No CATIA, customer data or external PDF creator needed."""
from hashlib import sha256
from importlib.util import find_spec
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from catia_mcp.batch import drawing_tif


def _pdf(*pages):
    """Create one simple content stream per page, with coordinates in points."""
    kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(len(pages)))
    objects = ["<< /Type /Catalog /Pages 2 0 R >>",
               f"<< /Type /Pages /Count {len(pages)} /Kids [{kids}] >>"]
    for width, height, commands in pages:
        objects.extend([
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] "
            f"/Resources << >> /Contents {len(objects) + 2} 0 R >>",
            f"<< /Length {len(commands)} >>\nstream\n{commands}\nendstream",
        ])
    data = "%PDF-1.4\n"
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data += f"{i} 0 obj\n{obj}\nendobj\n"
    start = len(data)
    data += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n"
    data += "".join(f"{offset:010} 00000 n \n" for offset in offsets)
    data += f"trailer\n<< /Root 1 0 R /Size {len(objects) + 1} >>\nstartxref\n{start}\n%%EOF\n"
    return data.encode("ascii")


class DrawingTifValidationTests(unittest.TestCase):
    def test_rejects_invalid_selection_or_dpi_before_opening_files(self):
        for dpi, index, count in [(71, 1, 1), (601, 1, 1), (72.0, 1, 1), (True, 1, 1),
                                  (400, 0, 1), (400, 2, 1), (400, 1, 0), (400, 1.0, 2),
                                  (400, True, 1), (400, 1, True), (400, 1, 1.0)]:
            with self.subTest(dpi=dpi, index=index, count=count), self.assertRaises(ValueError):
                drawing_tif.render_tif(Path("unused.pdf"), Path("unused.tif"), dpi=dpi,
                                       sheet_index=index, sheet_count=count)

    def test_optional_renderer_is_imported_on_demand(self):
        with patch.dict(sys.modules, {"pypdfium2": None}):
            with self.assertRaisesRegex(RuntimeError, "pypdfium2 and Pillow"):
                drawing_tif.render_tif(Path("unused.pdf"), Path("unused.tif"),
                                       dpi=400, sheet_index=1, sheet_count=1)


@unittest.skipUnless(find_spec("pypdfium2") and find_spec("PIL"), "requires drawing TIFF dependencies")
class DrawingTifTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.pdf = Path(folder.name) / "drawing.pdf"
        self.tif = Path(folder.name) / "图纸 2.tif"

    def render(self, dpi=72, index=1, count=1):
        return drawing_tif.render_tif(self.pdf, self.tif, dpi=dpi, sheet_index=index, sheet_count=count)

    def test_one_based_sheet_selection_and_verified_a4_file(self):
        from PIL import Image

        self.pdf.write_bytes(_pdf((100, 100, ""), (595.28, 841.89, "20 30 40 50 re f")))
        result = self.render(144, 2, 2)
        self.assertEqual(json.loads(json.dumps(result)), result)
        self.assertEqual(result["tif_sha256"], sha256(self.tif.read_bytes()).hexdigest())
        self.assertEqual(result["bytes"], self.tif.stat().st_size)
        self.assertEqual((result["width_px"], result["height_px"]), (1191, 1684))
        self.assertEqual((result["sheet_index"], result["sheet_count"]), (2, 2))
        with Image.open(self.tif) as image:
            self.assertEqual((image.size, image.mode, image.n_frames), ((1191, 1684), "1", 1))
            self.assertEqual(image.info["compression"], "group4")
            self.assertEqual(image.info["dpi"], (144, 144))
            self.assertEqual(image.getpixel((80, 1580)), 0)
            self.assertEqual(image.getpixel((80, 104)), 255)
            self.assertEqual(image.histogram()[0], result["black_pixels"])

    def test_partial_pdf_is_never_assumed_to_be_the_requested_sheet(self):
        self.pdf.write_bytes(_pdf((80, 100, "10 10 20 30 re f")))
        for index in (1, 2):
            with self.assertRaisesRegex(ValueError, "page count 1.*sheet_count 2"):
                self.render(index=index, count=2)
            self.assertFalse(self.tif.exists())

    def test_uniform_pages_leave_no_output(self):
        for commands in ("", "0 0 72 72 re f"):
            self.pdf.write_bytes(_pdf((72, 72, commands)))
            with self.assertRaisesRegex(ValueError, "blank or solid black"):
                self.render()
            self.assertFalse(self.tif.exists())

    def test_preexisting_output_is_preserved(self):
        self.pdf.write_bytes(_pdf((72, 72, "5 20 20 10 re f")))
        self.tif.write_bytes(b"other drawing")
        with self.assertRaises(FileExistsError):
            self.render()
        self.assertEqual(self.tif.read_bytes(), b"other drawing")

    def test_readback_rejects_wrong_dpi_and_restores_pillow_limit(self):
        from PIL import Image

        self.pdf.write_bytes(_pdf((72, 72, "5 20 20 10 re f")))
        save = Image.Image.save

        def wrong_dpi(image, stream, **settings):
            save(image, stream, **{**settings, "dpi": (300, 300)})

        with patch.object(Image, "MAX_IMAGE_PIXELS", 1000):
            with patch.object(Image.Image, "save", wrong_dpi), self.assertRaisesRegex(RuntimeError, "read-back"):
                self.render()
            self.assertEqual(Image.MAX_IMAGE_PIXELS, 1000)
            self.assertFalse(self.tif.exists())
            self.render()
            self.assertEqual(Image.MAX_IMAGE_PIXELS, 1000)

    def test_a0_400dpi_passes_size_checks_but_excessive_pages_fail_before_allocation(self):
        with patch("PIL.Image.new", side_effect=MemoryError("allocation probe")) as allocate:
            self.pdf.write_bytes(_pdf((3370.39, 2383.94, "")))
            with self.assertRaisesRegex(MemoryError, "allocation probe"):
                self.render(400)
            allocate.assert_called_once_with("1", (18725, 13245), 255)
            allocate.reset_mock()
            for width, height in [(5000, 100), (3000, 3000)]:
                self.pdf.write_bytes(_pdf((width, height, "")))
                with self.assertRaisesRegex(ValueError, "exceeds raster limits"):
                    self.render(600)
            allocate.assert_not_called()
            self.assertFalse(self.tif.exists())

    def test_strips_preserve_rows_at_non_integral_scale(self):
        from PIL import Image

        self.pdf.write_bytes(_pdf((64, 72, "0 2 14 63 re f 16 5 10 7 re f 32 38 12 4 re f")))
        old_limit = Image.MAX_IMAGE_PIXELS
        self.render(400)
        with Image.open(self.tif) as image:
            expected = image.tobytes()
        self.tif = self.tif.with_name("strips.tif")
        with patch.object(drawing_tif, "_STRIP_PIXELS", 7_500):
            self.render(400)
        self.assertEqual(Image.MAX_IMAGE_PIXELS, old_limit)
        with Image.open(self.tif) as image:
            self.assertEqual(image.tobytes(), expected)


if __name__ == "__main__":
    unittest.main()
