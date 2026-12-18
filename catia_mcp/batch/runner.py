"""Local CATIA jobs. Worker processes own COM objects and never own CATIA itself."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import sys
import uuid

from jsonschema import validate

from .catia import DRAWING_FILES, parameters
from .coordination import session_gate
from .definitions import DEFINITIONS, READ_ONLY, SCHEMAS
from .inputs import snapshot, work_root
from .job_control import JobControl, atomic_json, utc_now
from .results import read_report

# Input and expected artifact names are fixed by the server, never supplied by the caller.
FILES = {
    "catia_get_state": (None, ()),
    "catia_inspect_part": (None, ()),
    "catia_show_all": ("input.CATPart", ()),
    "catia_export_step": ("input.CATPart", ("export.stp",)),
    "catia_create_plane_mirror": (None, ("mirror.CATPart", "mirror.stp")),
    "catia_export_body_stl": ("input.CATPart", ("converted.stl", "body.CATPart")),
    "catia_convert_step_to_stl": ("input.stp", ("converted.stl", "imported.CATPart")),
    **{name: (src, (out,)) for name, (src, out) in DRAWING_FILES.items()},
}


class BatchTools(JobControl):
    def __init__(self, read_only=False):
        self.read_only = read_only
        self.root = work_root()
        self.command = (sys.executable, "-m", "catia_mcp.batch.catia_worker")
        self._tasks = {}
        self.initialize_jobs()

    def get_tool_definitions(self):
        return [d for d in DEFINITIONS if not self.read_only or d["name"] in READ_ONLY]

    def _directory(self, job_id: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{32}", job_id):
            raise ValueError("Invalid job_id")
        directory = self.root / job_id
        if directory.resolve() != directory:
            raise ValueError("Job directory must stay inside the configured work directory")
        return directory

    def get_job(self, job_id):
        record = super().get_job(job_id)
        if record.get("template") not in FILES:
            raise ValueError("Unknown CATIA job")
        return record

    def read_log(self, job_id: str, tail_bytes: int = 8000):
        self.get_job(job_id)
        path = self._directory(job_id) / "engine.log"
        text, size = "", 0
        if path.is_file() and path.resolve() == path:
            with path.open("rb") as stream:
                size = stream.seek(0, 2)
                stream.seek(max(0, size - tail_bytes))
                text = stream.read(tail_bytes).decode("utf-8", errors="replace")
        return {"job_id": job_id, "text": text, "truncated": size > tail_bytes}

    async def execute(self, name: str, args: dict) -> dict:
        if self.read_only and name not in READ_ONLY:
            raise PermissionError("Batch operation disabled in read-only mode")
        if name == "catia_show_all" and os.environ.get("CATIA_MCP_ALLOW_SOURCE_WRITES") != "1":
            raise PermissionError("catia_show_all can save the source. CATIA_MCP_ALLOW_SOURCE_WRITES=1 is required")
        schema = SCHEMAS[name]
        validate(args, schema)
        data = dict(args)
        for key, field in schema["properties"].items():
            if "default" in field:
                data.setdefault(key, field["default"])
            if key in data and field.get("type") == "integer" and type(data[key]) is not int:
                raise ValueError(f"{key} must be an integer")
        actions = {"catia_get_job": self.get_job, "catia_read_job_log": self.read_log,
                   "catia_list_jobs": self.list_jobs, "catia_cancel_job": self.cancel_job}
        if name in actions:
            return actions[name](**data)
        if len(self._tasks) >= 16:
            raise ValueError("CATIA job queue is full")
        timeout = data.pop("timeout_seconds")
        params = parameters(name, **data)
        staged, outputs = FILES[name]
        job_id = uuid.uuid4().hex
        directory = self._directory(job_id)
        directory.mkdir(parents=True)
        record = {"job_id": job_id, "template": name, "parameters": params, "status": "queued",
                  "timeout_seconds": timeout, "artifacts": []}
        try:
            if staged:
                source = params["cad_path" if name == "catia_convert_step_to_stl" else "catia_path"]
                record["inputs"] = snapshot(Path(source), directory / staged)
            atomic_json(directory / "request.json", {"action": name, "parameters": params})
        except (ValueError, OSError) as exc:
            record.update(status="failed", error=f"Could not prepare CATIA job: {exc}")
            self._save(record)
            raise
        return self._enqueue(record, ("engine-result.json", *outputs))

    @staticmethod
    def _verify(directory, record, expected):
        success, failure = False, None
        with (directory / "engine.log").open("rb") as log:
            for line in log:
                if line.strip() == b"CATIA_MCP_OK":
                    success = True
                if line.startswith(b"CATIA_MCP_FAILED:"):
                    failure = line[:1200].decode("utf-8", errors="replace").strip()
        if record["exit_code"] or not success or failure:
            raise RuntimeError(failure or f"CATIA worker did not confirm success (exit={record['exit_code']})")
        for name in expected:
            path = directory / name
            if path.resolve() != path or not path.is_file() or not path.stat().st_size:
                raise RuntimeError(f"Missing or invalid CATIA artifact: {name}")
        result, extra = read_report(directory, record["template"], record["parameters"])
        atomic_json(directory / "result.json", result)
        artifacts = []
        for name in (*expected, "result.json", *extra):
            path = directory / name
            if path.resolve() != path or not path.is_file() or not path.stat().st_size:
                raise RuntimeError(f"Invalid job artifact: {name}")
            artifacts.append({"name": name, "path": str(path), "bytes": path.stat().st_size})
        record.update(status="succeeded", artifacts=artifacts, result=result)

    async def _worker(self, directory, record):
        env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
        with (directory / "engine.log").open("xb") as log:
            launch = asyncio.create_task(asyncio.create_subprocess_exec(
                *self.command, str(directory / "request.json"),
                cwd=Path(__file__).resolve().parents[2], env=env,
                stdin=asyncio.subprocess.DEVNULL, stdout=log, stderr=asyncio.subprocess.STDOUT,
            ))
            process = None
            try:
                try:
                    process = await asyncio.shield(launch)
                except asyncio.CancelledError:
                    # Retain ownership if cancellation and process creation race.
                    process = await launch
                    raise
                record["exit_code"] = await asyncio.wait_for(process.wait(), record["timeout_seconds"])
            finally:
                if process is not None and process.returncode is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                    await process.wait()

    async def _run(self, record, expected):
        directory = self._directory(record["job_id"])
        try:
            record.update(phase="waiting_for_session")
            self._save(record)
            async with session_gate():
                record.update(status="running", phase="running", started_at=utc_now())
                self._save(record)
                await self._worker(directory, record)
                record.update(phase="verifying")
                self._save(record)
                self._verify(directory, record, expected)
        except asyncio.TimeoutError:
            record.update(status="timed_out", error="CATIA worker timed out. Check for partial documents.")
        except asyncio.CancelledError:
            reason = self._cancel_reasons.get(record["job_id"], "CATIA MCP closed")
            record.update(status="cancelled", error=f"{reason}. Check CATIA for partial changes.")
            raise
        except Exception as exc:
            record.update(status="failed", error=f"{type(exc).__name__}: {exc}")
        finally:
            self._save(record)

    async def close(self):
        tasks = list(self._tasks.values())
        monitors = list(self._monitors.values())
        for task in [*monitors, *tasks]:
            if not task.done():
                task.cancel()
        if tasks or monitors:
            await asyncio.gather(*monitors, *tasks, return_exceptions=True)

