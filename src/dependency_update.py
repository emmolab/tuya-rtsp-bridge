"""Update Python dependencies in the application's local virtual environment."""
from __future__ import annotations

import subprocess
import sys
import threading
from pathlib import Path

from paths import install_root


class DependencyUpdate:
    def __init__(self):
        self._lock = threading.Lock()
        self._status = "idle"
        self._message = ""

    def available(self):
        root = install_root()
        return (
            Path(sys.prefix).resolve() == (root / ".venv").resolve()
            and (root / "requirements.txt").is_file()
        )

    def status(self):
        with self._lock:
            return {"available": self.available(), "status": self._status, "message": self._message}

    def start(self):
        with self._lock:
            if not self.available():
                raise RuntimeError("Use your installer or rebuild the container to update dependencies.")
            if self._status == "running":
                raise RuntimeError("A dependency update is already running.")
            self._status = "running"
            self._message = "Updating Python packages…"
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        try:
            result = subprocess.run(
                [sys.executable, "-m", "pip", "install", "--upgrade", "-r",
                 str(install_root() / "requirements.txt")],
                capture_output=True, text=True, timeout=600,
            )
            if result.returncode:
                message = (result.stderr or result.stdout or "Update failed.")[-2000:]
                status = "error"
            else:
                message = "Dependencies updated. Restart the app to load them."
                status = "done"
        except (OSError, subprocess.TimeoutExpired) as exc:
            status = "error"
            message = f"Update failed: {exc}"
        with self._lock:
            self._status = status
            self._message = message
