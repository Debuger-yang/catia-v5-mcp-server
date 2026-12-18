"""Render one verified CATIA PDF sheet to a private, bilevel Group 4 TIFF."""
from __future__ import annotations

from contextlib import closing
import math
from pathlib import Path
from threading import Lock

from . import stream_sha256


# A0 at 600 dpi is approximately 558 MP. Pillow uses one byte per pixel
# internally even for bilevel images. Do not also allocate a full RGB page.
_MAX_PIXELS = 600_000_000
_MAX_SIDE = 32_768
_STRIP_PIXELS = 16_000_000
_RENDER_LOCK = Lock()  # PDFium must not be used concurrently in one process.


def _pixel_size(page, scale):
    points = page.get_size()
    if not all(math.isfinite(n) and n > 0 for n in points):
        raise ValueError("Invalid PDF sheet dimensions")
    width, height = (math.ceil(n * scale) for n in points)
    if max(width, height) > _MAX_SIDE or width * height > _MAX_PIXELS:
        raise ValueError(f"PDF sheet exceeds raster limits at {width} x {height} pixels")
    return width, height


def _draw_strips(page, scale, image):
    width, height = image.size
    rows = max(1, _STRIP_PIXELS // width)
    # Retain thin, coloured CAD strokes on white paper without dithering.
    threshold = [0] * 240 + [255] * 16
    for top in range(0, height, rows):
        bottom = min(height, top + rows)
        # PDFium rounds each crop margin up to a pixel. Aim halfway inside
        # that interval to avoid a duplicated/missing row from float error.
        crop = (0, max(0, height - bottom - 0.5) / scale, 0, max(0, top - 0.5) / scale)
        with closing(page.render(scale=scale, crop=crop, grayscale=True,
                                 optimize_mode="print", limit_image_cache=True)) as bitmap:
            with closing(bitmap.to_pil()) as strip:
                if strip.size != (width, bottom - top) or strip.mode != "L":
                    raise RuntimeError("PDFium returned an unexpected raster size or format")
                with closing(strip.point(threshold, mode="1")) as ink:
                    image.paste(ink, (0, top))


def _encode(page, size, dpi, stream, image_module):
    # Release the full-size canvas before decoding its compressed counterpart.
    with closing(image_module.new("1", size, 255)) as image:
        _draw_strips(page, dpi / 72, image)
        black = image.histogram()[0]
        if black == 0 or black == math.prod(size):
            raise ValueError("PDF sheet rendered blank or solid black")
        image.save(stream, format="TIFF", compression="group4", dpi=(dpi, dpi))

    stream.seek(0)
    # A0 exceeds Pillow's default limit. Only the worker's own exclusive
    # output may use this exception, bounded by the preflighted dimensions.
    old_limit = image_module.MAX_IMAGE_PIXELS
    try:
        if old_limit is not None and old_limit < math.prod(size):
            image_module.MAX_IMAGE_PIXELS = math.prod(size)
        with image_module.open(stream, formats=["TIFF"]) as check:
            if (check.size != size or check.n_frames != 1 or check.mode != "1"
                    or check.info.get("compression") != "group4"
                    or check.info.get("dpi") != (dpi, dpi)
                    or check.histogram()[0] != black):
                raise RuntimeError("TIFF read-back verification failed")
    finally:
        image_module.MAX_IMAGE_PIXELS = old_limit
    return black


def render_tif(pdf_path: Path, output_path: Path, *, dpi: int, sheet_index: int, sheet_count: int) -> dict:
    """Select a one-based sheet only when the PDF contains the entire drawing."""
    if type(dpi) is not int or not 72 <= dpi <= 600:
        raise ValueError("dpi must be an integer in [72, 600]")
    if type(sheet_count) is not int or sheet_count < 1:
        raise ValueError("sheet_count must be a positive integer")
    if type(sheet_index) is not int or not 1 <= sheet_index <= sheet_count:
        raise ValueError("sheet_index must be an integer in [1, sheet_count]")
    try:
        import pypdfium2 as pdfium
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError("Drawing TIFF export requires pypdfium2 and Pillow") from exc

    with _RENDER_LOCK, pdfium.PdfDocument(pdf_path) as document:
        if len(document) != sheet_count:
            raise ValueError(f"PDF page count {len(document)} does not match CATIA sheet_count {sheet_count}")
        with closing(document[sheet_index - 1]) as page:
            size = _pixel_size(page, dpi / 72)
            stream = output_path.open("x+b")
            try:
                with stream:
                    black = _encode(page, size, dpi, stream, Image)
                    length = stream.seek(0, 2)
                    stream.seek(0)
                    digest = stream_sha256(stream)
            except Exception:
                output_path.unlink(missing_ok=True)
                raise
    return {
        "tif_file": str(output_path), "tif_sha256": digest, "bytes": length,
        "sheet_index": sheet_index, "sheet_count": sheet_count, "dpi": dpi,
        "width_px": size[0], "height_px": size[1], "mode": "1",
        "compression": "group4", "black_pixels": black,
    }
