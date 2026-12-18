"""Verify UTF-8 worker reports against the requested CATIA job and its files."""

from __future__ import annotations

import json
import math
from pathlib import Path

from . import file_sha256
from .catia import DRAWING_FILES


def _count(value):
    if type(value) is not int or value < 0:
        raise ValueError("Expected a nonnegative integer in the CATIA report")
    return value


def _number(value):
    if type(value) not in (float, int) or not math.isfinite(value):
        raise ValueError("Expected a finite number in the CATIA report")
    return value


def _check_hash(path: Path, expected):
    if not path.is_file() or path.resolve() != path or file_sha256(path) != expected:
        raise ValueError(f"CATIA file path or hash mismatch for {path.name}")


def _check_preservation(raw):
    if (raw.get("source_geometry_modified") is not False
            or raw.get("preexisting_documents_preserved") is not True):
        raise ValueError("CATIA did not confirm preservation of source and existing documents")


def _drawing_report(directory, template, parameters, raw):
    _check_preservation(raw)
    snapshot, output = (directory / name for name in DRAWING_FILES[template])
    create = template == "catia_create_drawing"
    key = "drawing" if create else "tif"
    if raw.get("source_path") != parameters["catia_path"] or raw.get(key + "_file") != str(output):
        raise ValueError("CATIA drawing source or output differs from request")
    _check_hash(snapshot, raw.get("source_sha256"))
    _check_hash(output, raw.get(key + "_sha256"))
    sheets = _count(raw.get("sheet_count"))
    if create:
        if (sheets != 1 or _count(raw.get("view_count")) != 4
                or raw.get("isolated") is not True or raw.get("reopened") is not True
                or any(k not in raw or raw[k] != parameters[k]
                       for k in ("paper_size", "body_index", "title"))
                or (raw["body_index"] is not None and type(raw["body_index"]) is not int)):
            raise ValueError("CATIA drawing parameters or saved view verification differ")
    elif (_count(raw.get("sheet_index")) != parameters["sheet_index"]
          or sheets < parameters["sheet_index"]
          or _count(raw.get("dpi")) != parameters["dpi"]
          or min(_count(raw.get("width_px")), _count(raw.get("height_px"))) < 1):
        raise ValueError("CATIA TIFF page, resolution or size differs")


def _stl_report(directory, template, parameters, raw):
    _check_preservation(raw)
    if template == "catia_convert_step_to_stl":
        source, native = "input.stp", "imported.CATPart"
        if raw.get("source_step") != parameters["cad_path"]:
            raise ValueError("CATIA conversion source differs from request")
    else:
        source, native = "input.CATPart", "body.CATPart"
        if (raw.get("source_path") != parameters["catia_path"]
                or raw.get("body_name") != parameters["body_name"]):
            raise ValueError("CATIA body export source differs from request")
    output = directory / "converted.stl"
    if raw.get("stl_file") != str(output) or raw.get("private_native_file") != str(directory / native):
        raise ValueError("CATIA STL output path differs from request")
    _check_hash(directory / source, raw.get("source_sha256"))
    _check_hash(output, raw.get("stl_sha256"))


def _visibility_report(directory, parameters, raw):
    backup = directory / "input.CATPart"
    if raw.get("source_path") != parameters["catia_path"] or raw.get("backup_file") != str(backup):
        raise ValueError("CATIA visibility source or backup path differs from request")
    _check_hash(backup, raw.get("source_sha256_before"))
    _check_hash(Path(parameters["catia_path"]), raw.get("source_sha256_after"))
    _count(raw.get("hidden_before"))
    if _count(raw.get("hidden_after")) or _count(raw.get("selected_object_count")) < 1:
        raise ValueError("CATIA did not verify all searched objects as visible")
    if ((raw.get("saved_to_source") is True)
            == (raw.get("save_deferred_for_preexisting_changes") is True)):
        raise ValueError("Missing or inconsistent CATIA save disposition")


def read_report(directory: Path, template: str, parameters: dict) -> tuple[dict, list[str]]:
    # Match the worker's canonical job path, including Windows 8.3 aliases.
    directory = directory.resolve()
    path = directory / "engine-result.json"
    if path.resolve() != path or path.stat().st_size > 8 * 1024 * 1024:
        raise ValueError("Invalid CATIA report path or size")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("backend") != "CATIA COM Automation":
        raise ValueError("Expected a CATIA worker report")
    extra_files = []
    if template in DRAWING_FILES:
        _drawing_report(directory, template, parameters, raw)
    elif template in ("catia_convert_step_to_stl", "catia_export_body_stl"):
        _stl_report(directory, template, parameters, raw)
    elif template == "catia_get_state":
        documents = raw.get("documents")
        if (raw.get("connected") is not True or not isinstance(documents, list)
                or len(documents) > min(_count(raw.get("document_count")), 100)):
            raise ValueError("Invalid CATIA state report")
        for document in documents:
            if (not isinstance(document, dict) or not isinstance(document.get("name"), str)
                    or not isinstance(document.get("full_name"), str)):
                raise ValueError("Invalid CATIA document description")
    elif template == "catia_inspect_part":
        if raw.get("read_only") is not True or raw.get("source_path") != parameters["catia_path"]:
            raise ValueError("Invalid CATIA inspection scope")
        if (not isinstance(raw.get("native_document"), dict)
                or raw["native_document"] != raw.get("document_after_inspection")):
            raise ValueError("CATIA document state changed during inspection")
        if (not isinstance(raw.get("bodies"), list)
                or len(raw["bodies"]) != _count(raw.get("body_count"))):
            raise ValueError("Invalid CATIA inspection bodies")
    elif template == "catia_show_all":
        _visibility_report(directory, parameters, raw)
        extra_files.append("input.CATPart")
    elif template == "catia_export_step":
        output = directory / "export.stp"
        if raw.get("source_path") != parameters["catia_path"] or raw.get("step_file") != str(output):
            raise ValueError("CATIA export source or output path differs from request")
        _check_hash(output, raw.get("step_sha256"))
        _check_hash(directory / "input.CATPart", raw.get("source_sha256"))
        _count(raw.get("body_count"))
        _count(raw.get("hybrid_body_count"))
    elif template == "catia_create_plane_mirror":
        for key in ("width_mm", "height_mm", "tilt_deg"):
            if _number(raw.get(key)) != parameters[key]:
                raise ValueError("CATIA mirror parameters differ from request")
        if (raw.get("native_part") != str(directory / "mirror.CATPart")
                or raw.get("step_file") != str(directory / "mirror.stp")):
            raise ValueError("CATIA mirror output path differs from request")
        _check_hash(directory / "mirror.stp", raw.get("step_sha256"))
        box = raw.get("expected_bounding_box_mm")
        if not isinstance(box, list) or len(box) != 6:
            raise ValueError("Invalid CATIA mirror bounding box")
        for value in box:
            _number(value)
    else:
        raise ValueError("Unknown CATIA action")
    return raw, extra_files
