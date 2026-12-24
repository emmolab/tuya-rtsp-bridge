"""Atomically replace a private JSON file shared with the streaming engine."""
import json
import os
import tempfile
from pathlib import Path


def write_private(path: Path, data: dict) -> None:
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
