"""Offline MCP batch tests. Real job directories and subprocesses, no CATIA access."""

import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
from pathlib import Path
import sys
import threading

from jsonschema import Draft202012Validator
from mcp.types import ListToolsRequest
import pytest

from catia_mcp.batch import coordination
from catia_mcp.batch.definitions import DEFINITIONS, READ_ONLY
from catia_mcp.connection import CATIAConnection
from catia_mcp.server import CATIAMCPServer, parse_args


CREATE = "catia_new_drawing"
DOCUMENTS = "catia_list_documents"
STEP = "catia_export"
TEMPLATES = {
    CREATE: "catia_create_drawing",
    DOCUMENTS: "catia_get_state",
    STEP: "catia_export_step",
}
EXPORT = "catia_export_tif"
GET = "catia_get_job"
LIST = "catia_list_jobs"
LOG = "catia_read_job_log"
CANCEL = "catia_cancel_job"
SHOW = "catia_show_all"

# Only the test controls the fixture's mode. The worker accepts one request path,
# reads the staged snapshot and writes all reports and outputs next to the request.
WORKER = r"""
import hashlib
import json
from pathlib import Path
import sys
import time

def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

mode = Path(__file__).stem
request = Path(sys.argv[1])
assert request.name == 'request.json' and len(sys.argv) == 2
directory = request.parent
payload = json.loads(request.read_text(encoding='utf-8'))
action, p = payload['action'], payload['parameters']
print('fixture started', flush=True)
if mode == 'slow':
    time.sleep(30)
result = {'backend': 'CATIA COM Automation'}
if action == 'catia_get_state':
    assert p == {}
    result.update(connected=True, document_count=0, documents=[])
elif action == 'catia_export_step':
    assert set(p) == {'catia_path', 'include_unsaved'}
    source, output = directory / 'input.CATPart', directory / 'export.stp'
    output.write_bytes(b'fixture STEP: ' + source.read_bytes())
    result.update(source_path=p['catia_path'], source_sha256=digest(source),
                  step_file=str(output), step_sha256=digest(output),
                  body_count=1, hybrid_body_count=0)
    if mode == 'bad_output':
        output.write_bytes(b'changed after hashing')
elif action == 'catia_show_all':
    backup = directory / 'input.CATPart'
    result.update(source_path=p['catia_path'], backup_file=str(backup),
                  source_sha256_before=digest(backup), source_sha256_after=digest(backup),
                  hidden_before=1, hidden_after=0, selected_object_count=1, saved_to_source=True)
else:
    assert action in ('catia_create_drawing', 'catia_export_tif')
    if action == 'catia_create_drawing':
        source, output, key = directory / 'input.CATPart', directory / 'drawing.CATDrawing', 'drawing'
        result.update(view_count=4, isolated=True, reopened=True, paper_size=p['paper_size'],
                      body_index=p['body_index'], title=p['title'])
    else:
        source, output, key = directory / 'input.CATDrawing', directory / 'drawing.tif', 'tif'
        result.update(sheet_index=p['sheet_index'], dpi=p['dpi'], width_px=16, height_px=8)
    output.write_bytes(b'fixture artifact: ' + source.read_bytes())
    result.update(source_path=p['catia_path'], source_sha256=digest(source), sheet_count=1,
                  source_geometry_modified=False, preexisting_documents_preserved=True)
    result[key + '_file'] = str(output)
    result[key + '_sha256'] = digest(output)
    if mode == 'bad_input':
        result['source_sha256'] = '0' * 64
    if mode == 'bad_output':
        output.write_bytes(b'changed after hashing')
(directory / 'engine-result.json').write_text(json.dumps(result), encoding='utf-8')
if mode != 'no_marker':
    print('CATIA_MCP_OK')
"""


@pytest.fixture
def offline(tmp_path, monkeypatch):
    allowed = tmp_path / "CAD inputs"
    allowed.mkdir()
    (allowed / "source.CATPart").write_bytes(b"fixture part")
    (allowed / "source.CATDrawing").write_bytes(b"fixture drawing")
    monkeypatch.setenv("CATIA_MCP_WORK_DIR", str(tmp_path / "private jobs"))
    monkeypatch.setenv("CATIA_MCP_ALLOWED_ROOTS", json.dumps([str(allowed)]))
    monkeypatch.delenv("CATIA_MCP_ALLOW_SOURCE_WRITES", raising=False)
    monkeypatch.setattr(coordination, "session_lock_path", lambda: tmp_path / "session.lock")

    def reject_com(*args, **kwargs):
        pytest.fail("Batch routing tried to connect the interactive STA client")

    monkeypatch.setattr(CATIAConnection, "connect", reject_com)
    monkeypatch.setattr(CATIAConnection, "ensure_connected", reject_com)

    @asynccontextmanager
    async def open_server(mode="normal", *, batch=True, read_only=False):
        worker = tmp_path / f"{mode}.py"
        worker.write_text(WORKER, encoding="utf-8")
        server = CATIAMCPServer(batch=batch, read_only=read_only)
        try:
            if batch:
                server.batch_tools.command = (sys.executable, str(worker))
            yield server
        finally:
            await server.close()

    return open_server


async def call(server, name, **args):
    response = await server.call_tool(name, args)
    data = response.structuredContent
    assert not response.isError and data["ok"] is True, data
    return data


async def finished(server, job_id):
    async def poll():
        while True:
            record = (await server.call_tool(GET, {"job_id": job_id})).structuredContent
            assert record["job_id"] == job_id
            if record["status"] not in {"queued", "running"}:
                return record
            await asyncio.sleep(0.04)

    return await asyncio.wait_for(poll(), timeout=10)


def test_batch_opt_in_preserves_existing_tools(offline):
    assert parse_args([]).batch is False
    assert parse_args(["--batch"]).batch is True
    with pytest.raises(SystemExit):
        parse_args(["--batch", "--http"])

    async def run():
        async with offline(batch=False) as base, offline() as enabled:
            names = {item["name"] for item in DEFINITIONS}
            assert len(names) == len(DEFINITIONS) == 10
            assert len(base._tool_router) == 111
            assert names.isdisjoint(base._tool_router)
            assert set(enabled._tool_router) == set(base._tool_router) | names
            request = ListToolsRequest(method="tools/list")
            tools = (await enabled.server.request_handlers[ListToolsRequest](request)).root.tools
            schemas = {tool.name: tool.inputSchema for tool in tools}
            assert len(tools) == len(schemas) == 121
            assert set(schemas) == set(enabled._tool_router)
            for name in names | set(TEMPLATES):
                schema = enabled._schemas[name]
                assert schemas[name] == schema
                Draft202012Validator.check_schema(schema)
                assert schema["additionalProperties"] is False
            for name, option in [(CREATE, "body_index"), (DOCUMENTS, "running_only"),
                                 (STEP, "include_unsaved")]:
                assert option not in base._schemas[name]["properties"]
                fields = schemas[name]["properties"]
                assert option in fields and "timeout_seconds" in fields
                assert all("default" not in entry for entry in fields.values())
            for internal in TEMPLATES.values():
                assert internal not in schemas
                refused = await enabled.call_tool(internal, {})
                assert refused.isError and refused.structuredContent["code"] == "UNKNOWN_TOOL"
            disabled = await base.call_tool(EXPORT, {})
            assert disabled.isError and disabled.structuredContent["code"] == "UNKNOWN_TOOL"

    asyncio.run(run())


@pytest.mark.parametrize("batch", [False, True])
def test_original_calls_still_reach_the_interactive_tools(offline, monkeypatch, tmp_path, batch):
    path = str(tmp_path / "active.stp")
    calls = []

    def interactive(name, args):
        calls.append((name, args))
        return "interactive"

    async def run():
        async with offline(batch=batch) as server:
            monkeypatch.setattr(server.connection, "ensure_connected", lambda: None)
            for tools in (server.document_tools, server.drafting_tools, server.export_tools):
                monkeypatch.setattr(tools, "execute", interactive)
            expected = [(CREATE, {}), (DOCUMENTS, {}), (STEP, {"file_path": path}),
                        (STEP, {"file_path": path, "format": "step"})]
            for name, args in expected:
                response = await server.call_tool(name, args.copy())
                assert not response.isError and response.content[0].text == "interactive"
            assert calls == expected
            if batch:
                assert (await call(server, LIST))["total"] == 0

    asyncio.run(run())


@pytest.mark.parametrize("batch", [False, True])
def test_ambiguous_options_never_fall_back_to_interactive_com(offline, tmp_path, batch):
    part = str(tmp_path / "CAD inputs" / "source.CATPart")
    path = str(tmp_path / "active.stp")
    invalid = [
        (CREATE, {"body_index": 1}),
        (CREATE, {"paper_size": "A1", "title": "test"}),
        (DOCUMENTS, {"timeout_seconds": 15}),
        (DOCUMENTS, {"running_only": False, "timeout_seconds": 15}),
        (DOCUMENTS, {"running_only": "true"}),
        (STEP, {"catia_path": part}),
        (STEP, {"catia_path": part, "format": "stl"}),
        (STEP, {"file_path": path, "catia_path": part, "format": "step"}),
        (STEP, {"file_path": path, "format": "step", "include_unsaved": False}),
        (STEP, {"file_path": path, "timeout_seconds": 300}),
        (STEP, {"catia_path": part, "format": "step", "include_unsaved": 1}),
    ]
    if not batch:
        invalid.extend([(CREATE, {"catia_path": part}), (DOCUMENTS, {"running_only": True}),
                        (STEP, {"catia_path": part, "format": "step"})])

    async def run():
        async with offline(batch=batch) as server:
            for name, args in invalid:
                response = await server.call_tool(name, args)
                assert response.isError and response.structuredContent["code"] == "INVALID_ARGUMENT", args
                assert response.structuredContent["effects"]["modified"] is False
            if batch:
                assert (await call(server, LIST))["total"] == 0

    asyncio.run(run())


def test_read_only_filters_and_rejects_hidden_calls(offline):
    async def run():
        async with offline(read_only=True) as server:
            names = {item["name"] for item in DEFINITIONS}
            assert READ_ONLY == {
                "catia_get_state", "catia_inspect_part", GET, LIST, LOG,
            }
            assert names.intersection(server._tool_router) == READ_ONLY - {TEMPLATES[DOCUMENTS]}
            assert set(TEMPLATES).intersection(server._tool_router) == {DOCUMENTS}
            for name in (names - READ_ONLY) | {CREATE, STEP} | set(TEMPLATES.values()):
                refused = await server.call_tool(name, {})
                assert refused.isError and refused.structuredContent["code"] == "READ_ONLY_MODE"
            job = await call(server, DOCUMENTS, running_only=True)
            assert job["template"] == TEMPLATES[DOCUMENTS] and job["timeout_seconds"] == 30
            assert (await finished(server, job["job_id"]))["status"] == "succeeded"

    asyncio.run(run())


def test_visibility_requires_explicit_source_write_permission(offline, tmp_path, monkeypatch):
    path = tmp_path / "CAD inputs" / "source.CATPart"

    async def run():
        async with offline() as server:
            for save in (False, True):
                response = await server.call_tool(SHOW, {"catia_path": str(path), "save_as_source": save})
                assert response.isError and response.structuredContent["code"] == "ACCESS_DENIED"
                assert response.structuredContent["effects"]["modified"] is False
            assert (await call(server, LIST))["total"] == 0
        monkeypatch.setenv("CATIA_MCP_ALLOW_SOURCE_WRITES", "1")
        async with offline() as server:
            job = await call(server, SHOW, catia_path=str(path))
            done = await finished(server, job["job_id"])
            assert done["status"] == "succeeded", done
            assert Path(done["result"]["backup_file"]).read_bytes() == path.read_bytes()

    asyncio.run(run())


def test_invalid_inputs_never_enqueue(offline, tmp_path):
    part = tmp_path / "CAD inputs" / "source.CATPart"
    drawing = part.with_suffix(".CATDrawing")
    other = tmp_path / "outside.CATPart"
    other.write_bytes(b"outside allowed directory")

    async def run():
        async with offline() as server:
            for name, path, cases in (
                (CREATE, part, {"body_index": [0, -1, True, 1.5], "title": ["x" * 41, "bad\nline"],
                                "paper_size": ["A5"], "timeout_seconds": [0, True, 3601],
                                "catia_path": [str(other), str(drawing), part.name], "extra": [0]}),
                (EXPORT, drawing, {"dpi": [71, 601, True, 400.5], "sheet_index": [0, False, -1],
                                   "catia_path": [str(part)]}),
                (GET, None, {"job_id": ["../jobs", "a" * 31]}),
                (LIST, None, {"limit": [0, 201], "offset": [-1]}),
            ):
                for key, values in cases.items():
                    for value in values:
                        args = {"catia_path": str(path)} if path else {}
                        args[key] = value
                        response = await server.call_tool(name, args)
                        code = "ACCESS_DENIED" if value == str(other) else "INVALID_ARGUMENT"
                        assert response.isError and response.structuredContent["code"] == code, args
            assert (await call(server, LIST))["total"] == 0

    asyncio.run(run())


@pytest.mark.parametrize("options", [{}, {"include_unsaved": True, "timeout_seconds": 45}])
def test_private_step_export_and_persisted_job_lookup(offline, tmp_path, options):
    source = tmp_path / "CAD inputs" / "source.CATPart"
    original = source.read_bytes()

    async def run():
        async with offline() as server:
            job = await call(server, STEP, catia_path=str(source), format="step", **options)
            assert job["status"] == "queued" and job["template"] == TEMPLATES[STEP]
            assert job["timeout_seconds"] == options.get("timeout_seconds", 300)
            params = {"catia_path": str(source), "include_unsaved": options.get("include_unsaved", False)}
            assert job["parameters"] == params
            job_id = job["job_id"]
            done = await finished(server, job_id)
            assert done["status"] == "succeeded", done
            directory = tmp_path / "private jobs" / job_id
            request = json.loads((directory / "request.json").read_text(encoding="utf-8"))
            assert request == {"action": TEMPLATES[STEP], "parameters": params}
            assert source.read_bytes() == (directory / "input.CATPart").read_bytes() == original
            result = done["result"]
            assert result["source_sha256"] == hashlib.sha256(original).hexdigest()
            output = Path(result["step_file"])
            assert output == directory / "export.stp"
            assert hashlib.sha256(output.read_bytes()).hexdigest() == result["step_sha256"]
            assert output.name in {item["name"] for item in done["artifacts"]}
        # A newly started reader must find jobs stored with the internal template name.
        async with offline(read_only=True) as reader:
            previous = await call(reader, GET, job_id=job_id)
            assert previous["template"] == TEMPLATES[STEP] and previous["result"] == result
            assert (await call(reader, LIST))["jobs"][0]["job_id"] == job_id

    asyncio.run(run())


def test_private_drawing_to_tif_and_job_controls(offline, tmp_path):
    part = tmp_path / "CAD inputs" / "source.CATPart"
    title = "透镜支架"

    async def run():
        async with offline() as server:
            source = part
            for action, key, staged, output, params in (
                (CREATE, "drawing", "input.CATPart", "drawing.CATDrawing",
                 {"body_index": 2, "paper_size": "A0", "title": title}),
                (EXPORT, "tif", "input.CATDrawing", "drawing.tif", {}),
            ):
                before = source.read_bytes()
                job = await call(server, action, catia_path=str(source), **params)
                assert job["status"] == "queued" and job["timeout_seconds"] == 600
                job_id = job["job_id"]
                done = await finished(server, job_id)
                assert done["status"] == "succeeded" and done["ok"] is True, done
                assert done["template"] == TEMPLATES.get(action, action)
                directory = tmp_path / "private jobs" / job_id
                assert source.read_bytes() == (directory / staged).read_bytes() == before
                assert {a["name"] for a in done["artifacts"]} == {
                    "engine-result.json", "result.json", output,
                }
                result = done["result"]
                assert result["source_sha256"] == hashlib.sha256(before).hexdigest()
                assert result["source_sha256"] == done["inputs"][0]["source_sha256"]
                source = Path(result[key + "_file"])
                assert source == directory / output
                assert result[key + "_sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
                if action == CREATE:
                    assert result["view_count"] == 4 and result["isolated"] is True
                    assert all(result[k] == value for k, value in params.items())
                else:
                    assert (result["sheet_index"], result["dpi"]) == (1, 400)
                log = await call(server, LOG, job_id=job_id, tail_bytes=16)
                assert log["truncated"] is True and "CATIA_MCP_OK" in log["text"]
            page = await call(server, LIST, status="succeeded", limit=1)
            assert page["total"] == 2 and len(page["jobs"]) == 1
            assert (await call(server, CANCEL, job_id=job_id))["cancel_requested"] is False

    asyncio.run(run())


@pytest.mark.parametrize("action, mode", [(CREATE, "bad_input"), (CREATE, "bad_output"),
                                         (CREATE, "no_marker"), (STEP, "bad_output")])
def test_successful_exit_cannot_bypass_verification(offline, tmp_path, action, mode):
    async def run():
        async with offline(mode) as server:
            options = {"format": "step"} if action == STEP else {}
            path = tmp_path / "CAD inputs" / "source.CATPart"
            job = await call(server, action, catia_path=str(path), **options)
            done = await finished(server, job["job_id"])
            assert done["exit_code"] == 0 and done["status"] == "failed", done
            assert done["artifacts"] == [] and "result" not in done
            if mode != "no_marker":
                assert "hash" in done["error"].lower()

    asyncio.run(run())


@pytest.mark.parametrize("cancel", [False, True], ids=["timeout", "cancel"])
def test_stop_worker_keeps_job_controls_responsive(offline, cancel):
    async def run():
        async with offline("slow") as server:
            job = await call(server, DOCUMENTS, running_only=True, timeout_seconds=15 if cancel else 1)
            job_id = job["job_id"]
            if cancel:
                async def started():
                    while "fixture started" not in (await call(server, LOG, job_id=job_id))["text"]:
                        await asyncio.sleep(0.04)

                await asyncio.wait_for(started(), timeout=8)
                assert (await call(server, CANCEL, job_id=job_id))["cancel_requested"] is True
            done = await finished(server, job_id)
            assert done["status"] == ("cancelled" if cancel else "timed_out"), done
            assert done["error_details"]["code"] == ("JOB_CANCELLED" if cancel else "JOB_TIMEOUT")
            assert not done["artifacts"]

    asyncio.run(run())


def test_batch_waits_for_cancelled_sta_call_to_really_finish(offline, monkeypatch):
    started = threading.Event()
    release = threading.Event()

    def simulated_sta(name, args):
        started.set()
        assert release.wait(10)
        return "done"

    async def run():
        async with offline() as server:
            monkeypatch.setattr(server.connection, "ensure_connected", lambda: None)
            monkeypatch.setattr(server.document_tools, "execute", simulated_sta)
            active = asyncio.create_task(server.call_tool("catia_list_documents", {}))
            try:
                assert await asyncio.to_thread(started.wait, 5)
                active.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await active
                assert coordination.lease_held(coordination.session_lock_path())
                job = await call(server, DOCUMENTS, running_only=True)
                await asyncio.sleep(0)
                waiting = await call(server, GET, job_id=job["job_id"])
                assert waiting["phase"] == "waiting_for_session"
            finally:
                release.set()
            assert (await finished(server, job["job_id"]))["status"] == "succeeded"

    asyncio.run(run())
