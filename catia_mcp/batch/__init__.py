"""Fixed CATIA V5 jobs and shared, bounded-memory SHA-256 helpers."""

from hashlib import sha256
from pathlib import Path
from typing import BinaryIO


def stream_sha256(stream: BinaryIO) -> str:
    """Hash a binary stream from its current offset on Python 3.10 or later."""
    digest = sha256()
    while block := stream.read(1024 * 1024):
        digest.update(block)
    return digest.hexdigest()


def file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return stream_sha256(stream)
