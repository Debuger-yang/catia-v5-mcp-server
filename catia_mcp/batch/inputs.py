"""Native file validation and bounded binary snapshots for local CATIA jobs."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

MAX_BYTES = 256 * 1024 * 1024


def work_root() -> Path:
    root = Path(os.environ.get("CATIA_MCP_WORK_DIR") or Path.home() / ".catia-mcp" / "work")
    if not root.is_absolute():
        raise ValueError("CATIA_MCP_WORK_DIR must be absolute")
    return root.resolve()


def input_file(value: str, suffixes: set[str]) -> Path:
    if not isinstance(value, str) or not value or any(ord(c) < 32 for c in value):
        raise ValueError("A nonempty file path without control characters is required")
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError("Input path must be absolute")
    path = path.resolve(strict=True)
    roots = json.loads(os.environ.get("CATIA_MCP_ALLOWED_ROOTS", "[]"))
    if not isinstance(roots, list) or any(not isinstance(r, str) or not Path(r).is_absolute() for r in roots):
        raise ValueError("CATIA_MCP_ALLOWED_ROOTS must be a JSON list of absolute directories")
    if roots:
        resolved = [Path(r).resolve(strict=True) for r in roots]
        if not all(r.is_dir() for r in resolved):
            raise ValueError("All allowed roots must be existing directories")
        if not any(path.is_relative_to(r) for r in [work_root(), *resolved]):
            raise PermissionError("File is outside allowed CATIA batch input directories")
    if path.suffix.lower() not in suffixes or not path.is_file():
        raise ValueError(f"Expected an existing file with extension {sorted(suffixes)}")
    return path


def snapshot(source: Path, target: Path) -> list[dict]:
    size = source.stat().st_size
    if not 0 < size <= MAX_BYTES:
        raise ValueError("Expected a nonempty CAD file up to 256 MiB")
    digest = hashlib.sha256()
    written = 0
    with source.open("rb") as src, target.open("xb") as dst:
        while data := src.read(1024 * 1024):
            written += len(data)
            if written > size:
                raise ValueError("Source grew during snapshot")
            digest.update(data)
            dst.write(data)
    if written != size:
        raise ValueError("Source size changed during snapshot")
    return [{"source": str(source), "staged_name": target.name,
             "source_bytes": written, "source_sha256": digest.hexdigest()}]

