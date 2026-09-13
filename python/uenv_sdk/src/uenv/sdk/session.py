"""Public capabilities of an already prepared task workspace."""

from pathlib import Path
from typing import Protocol


class Session(Protocol):
    identity: dict
    workspace: Path

    def read_file(self, path: str) -> bytes: ...
    def write_file(self, path: str, content: bytes) -> None: ...
    def run(self, argv: list[str], timeout_ms: int, *, cwd: str = ".") -> dict: ...
