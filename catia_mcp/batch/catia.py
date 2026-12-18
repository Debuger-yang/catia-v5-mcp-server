"""Validated requests for fixed CATIA Automation tasks.

COM objects live only in a dedicated worker process; they never cross an asyncio
or thread boundary. This module can be imported without pywin32 installed.
"""
from __future__ import annotations

import math
import unicodedata
from typing import Literal, get_args

from .inputs import input_file


DrawingPaperSize = Literal["A0", "A1", "A2", "A3", "A4"]
PAPER_SIZES = get_args(DrawingPaperSize)
MAX_TITLE_LENGTH = 40
MIN_TIF_DPI, MAX_TIF_DPI = 72, 600
DRAWING_FILES = {
    "catia_create_drawing": ("input.CATPart", "drawing.CATDrawing"),
    "catia_export_tif": ("input.CATDrawing", "drawing.tif"),
}


def _check_index(value, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a one-based integer")


def parameters(action: str, width_mm=100, height_mm=80, tilt_deg=0, catia_path=None,
               save_as_source=False, include_unsaved=False, cad_path=None, body_name=None,
               *, body_index=None, paper_size="A3", title="", sheet_index=1, dpi=400) -> dict:
    if action == "catia_get_state":
        return {}
    if action == "catia_create_drawing":
        if body_index is not None:
            _check_index(body_index, "body_index")
        if not isinstance(paper_size, str) or paper_size not in PAPER_SIZES:
            raise ValueError(f"paper_size must be one of {', '.join(PAPER_SIZES)}")
        if (not isinstance(title, str) or len(title) > MAX_TITLE_LENGTH
                or any(unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for c in title)):
            raise ValueError(f"title must be a single line of up to {MAX_TITLE_LENGTH} characters without controls")
        return {"catia_path": str(input_file(catia_path, {".catpart"})),
                "body_index": body_index, "paper_size": paper_size, "title": title}
    if action == "catia_export_tif":
        _check_index(sheet_index, "sheet_index")
        if isinstance(dpi, bool) or not isinstance(dpi, int) or not MIN_TIF_DPI <= dpi <= MAX_TIF_DPI:
            raise ValueError(f"dpi must be an integer from {MIN_TIF_DPI} to {MAX_TIF_DPI}")
        return {"catia_path": str(input_file(catia_path, {".catdrawing"})),
                "sheet_index": sheet_index, "dpi": dpi}
    if action=='catia_convert_step_to_stl':
        return {'cad_path':str(input_file(cad_path,{'.stp','.step'}))}
    if action=='catia_export_body_stl':
        if not isinstance(body_name,str) or not body_name.strip() or len(body_name)>256 or any(ord(c)<32 for c in body_name) or not isinstance(include_unsaved,bool):
            raise ValueError('An explicit nonempty CATIA body name and boolean include_unsaved are required')
        return {'catia_path':str(input_file(catia_path,{'.catpart'})),'body_name':body_name,'include_unsaved':include_unsaved}
    if action in ("catia_export_step","catia_show_all","catia_inspect_part"):
        result={"catia_path": str(input_file(catia_path, {".catpart"}))}
        if action=="catia_show_all":
            if not isinstance(save_as_source,bool):
                raise ValueError("save_as_source must be boolean")
            result["save_as_source"]=save_as_source
        if action=="catia_export_step":
            if not isinstance(include_unsaved,bool):
                raise ValueError("include_unsaved must be boolean")
            result["include_unsaved"]=include_unsaved
        return result
    if action != "catia_create_plane_mirror":
        raise ValueError("Unknown CATIA action")
    limits = {"width_mm": (width_mm, 1, 1000), "height_mm": (height_mm, 1, 1000), "tilt_deg": (tilt_deg, -15, 15)}
    result = {}
    for name, (value, lower, upper) in limits.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not lower <= value <= upper:
            raise ValueError(f"{name} must be finite and between {lower} and {upper}")
        result[name] = value
    return result
