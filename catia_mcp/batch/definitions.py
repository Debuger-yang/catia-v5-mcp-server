"""Closed schemas for the local CATIA job service."""
from __future__ import annotations

from .catia import MAX_TITLE_LENGTH, MAX_TIF_DPI, MIN_TIF_DPI, PAPER_SIZES

PART = {"type": "string", "minLength": 1, "description": "Absolute .CATPart path on the CATIA host"}
UNSAVED = {"type": "boolean", "default": False,
           "description": "Explicitly include unsaved source geometry without saving the source"}
JOB_ID = {"type": "string", "pattern": "^[0-9a-f]{32}$"}
READ_ONLY = frozenset({"catia_get_state", "catia_inspect_part", "catia_get_job",
                       "catia_list_jobs", "catia_read_job_log"})


def _tool(name, description, fields, required=(), *, timeout=None):
    if timeout is not None:
        description += " Requires running CATIA. Returns job_id. Poll catia_get_job for completion and artifacts."
        fields = {**fields, "timeout_seconds": {
            "type": "integer", "minimum": 1, "maximum": 3600, "default": timeout,
        }}
    return {
        "name": name, "description": description,
        "inputSchema": {"type": "object", "properties": fields, "required": list(required),
                        "additionalProperties": False},
        "annotations": {"readOnlyHint": name in READ_ONLY, "destructiveHint": name == "catia_show_all",
                        "openWorldHint": False},
    }


# Persisted job names are internal identifiers. Only the existing native tools
# publish these modes. Old request.json and job.json records stay readable.
MODES = {
    "catia_list_documents": _tool(
        "catia_get_state",
        "Set running_only=true to queue a snapshot of the active document, open documents, "
        "saved and read-only flags without starting CATIA.",
        {}, timeout=30,
    ),
    "catia_export": _tool(
        "catia_export_step",
        "For a private STEP job, pass catia_path (source CATPart) and format=step and omit file_path. "
        "The job backs up the source, preserves open documents and returns result.step_file.",
        {"catia_path": PART, "include_unsaved": UNSAVED}, ["catia_path"], timeout=300,
    ),
    "catia_new_drawing": _tool(
        "catia_create_drawing",
        "With catia_path, queue an independent editable four-view CATDrawing with automatic layout. "
        "Omit body_index for the whole saved part. Default A3. No manufacturing dimensions.",
        {"catia_path": PART, "body_index": {"type": ["integer", "null"], "minimum": 1, "default": None},
         "paper_size": {"type": "string", "enum": list(PAPER_SIZES), "default": "A3"},
         "title": {"type": "string", "maxLength": MAX_TITLE_LENGTH, "default": ""}},
        ["catia_path"], timeout=600,
    ),
}


def extend_native(definition):
    """Describe both mutually exclusive forms without changing the native defaults."""
    name = definition["name"]
    mode = MODES.get(name)
    if mode is None:
        return definition
    native = definition["inputSchema"]
    # A client inserting job defaults into an interactive call could select
    # the wrong document. Apply defaults only inside the selected job.
    fields = {key: {k: v for k, v in spec.items() if k != "default"}
              for key, spec in mode["inputSchema"]["properties"].items()}
    if name == "catia_list_documents":
        fields["running_only"] = {"type": "boolean", "description": "Queue a no-launch session check"}
        condition = {"required": ["running_only"], "properties": {"running_only": {"const": True}}}
        job = {}
        direct = {"not": {"required": ["timeout_seconds"]}}
    elif name == "catia_export":
        condition = {"required": ["catia_path"]}
        job = {"required": ["format"], "properties": {"format": {"const": "step"}, "file_path": False}}
        direct = {"required": ["file_path"], "properties": {"include_unsaved": False, "timeout_seconds": False}}
    else:
        condition = {"required": ["catia_path"]}
        job = {}
        direct = {"maxProperties": 0}
    schema = {
        "type": "object", "properties": {**native["properties"], **fields},
        "additionalProperties": False, "if": condition, "then": job, "else": direct,
    }
    return {**definition, "inputSchema": schema,
            "description": definition["description"] + " " + mode["description"]}


def job_request(name, arguments):
    """Translate a validated operation into a worker request or select the STA call."""
    if name == "catia_list_documents":
        if arguments.get("running_only") is not True:
            return None
    elif "catia_path" not in arguments:
        return None
    data = {k: v for k, v in arguments.items() if k not in ("running_only", "format")}
    return MODES[name]["name"], data


DEFINITIONS = [
    _tool("catia_inspect_part", "Read bodies, features, axes, parameters and materials of an already open part.",
          {"catia_path": PART}, ["catia_path"], timeout=120),
    _tool("catia_export_tif",
          "Export one sheet of a saved CATDrawing to a monochrome Group 4 TIFF. Sheet numbers start at 1.",
          {"catia_path": {"type": "string", "minLength": 1, "description": "Absolute .CATDrawing path"},
           "sheet_index": {"type": "integer", "minimum": 1, "default": 1},
           "dpi": {"type": "integer", "minimum": MIN_TIF_DPI, "maximum": MAX_TIF_DPI, "default": 400}},
          ["catia_path"], timeout=600),
    _tool("catia_show_all",
          "Show hidden items and save previously clean CATParts after backup. Source writes require "
          "CATIA_MCP_ALLOW_SOURCE_WRITES=1. save_as_source may also commit unsaved edits and requires consent.",
          {"catia_path": PART, "save_as_source": {"type": "boolean", "default": False}},
          ["catia_path"], timeout=300),
    _tool("catia_create_plane_mirror", "Create a rectangular mirror surface in a new CATPart and export STEP.",
          {"width_mm": {"type": "number", "minimum": 1, "maximum": 1000, "default": 100},
           "height_mm": {"type": "number", "minimum": 1, "maximum": 1000, "default": 80},
           "tilt_deg": {"type": "number", "minimum": -15, "maximum": 15, "default": 0}}, timeout=90),
    _tool("catia_convert_step_to_stl", "Import a private STEP copy and export a CATPart and STL.",
          {"cad_path": {"type": "string", "minLength": 1, "description": "Absolute .step or .stp path"}},
          ["cad_path"], timeout=600),
    _tool("catia_export_body_stl",
          "Copy a named body from an already open CATPart and export a private CATPart and STL. "
          "CATIA Copy can replace clipboard content.",
          {"catia_path": PART, "body_name": {"type": "string", "minLength": 1, "maxLength": 256},
           "include_unsaved": UNSAVED}, ["catia_path", "body_name"], timeout=600),
    _tool("catia_get_job", "Read a CATIA job status, verified result and artifact paths by job_id.",
          {"job_id": JOB_ID}, ["job_id"]),
    _tool("catia_list_jobs", "List CATIA job summaries, newest first.",
          {"status": {"enum": [None, "queued", "running", "succeeded", "failed", "timed_out",
                               "cancelled", "interrupted"], "default": None},
           "offset": {"type": "integer", "minimum": 0, "default": 0},
           "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50}}),
    _tool("catia_read_job_log", "Read the trailing bytes of one CATIA job's diagnostic log.",
          {"job_id": JOB_ID, "tail_bytes": {"type": "integer", "minimum": 1, "maximum": 64000,
                                             "default": 8000}}, ["job_id"]),
    _tool("catia_cancel_job", "Request cancellation by the owning process. Never terminates CATIA. "
          "Check CATIA for partial results before retrying.", {"job_id": JOB_ID}, ["job_id"]),
]
SCHEMAS = {item["name"]: item["inputSchema"] for item in [*DEFINITIONS, *MODES.values()]}

