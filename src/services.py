"""Start/stop optional services. No secrets."""
from __future__ import annotations

import json
import os
import subprocess
import threading
from pathlib import Path
from typing import Any

from paths import tuya_data, user_data
from procutil import creationflags, kill_pids, pids_matching, python_exe

DATA = tuya_data()
FLAGS = DATA / "ui_flags.json"
SRC = Path(__file__).resolve().parent
_watchdog_process = None
_watchdog_lock = threading.Lock()

DEFAULTS = {
    "rtsp": True,
    "watchdog": True,
    "archive": False,
    "hls": False,
}


def load_flags() -> dict[str, bool]:
    out = dict(DEFAULTS)
    if FLAGS.exists():
        try:
            raw = json.loads(FLAGS.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k in DEFAULTS:
                    if k in raw:
                        out[k] = bool(raw[k])
        except (OSError, json.JSONDecodeError):
            pass
    return out


def save_flags(flags: dict[str, bool]) -> dict[str, bool]:
    merged = load_flags()
    for k in DEFAULTS:
        if k in flags:
            merged[k] = bool(flags[k])
    DATA.mkdir(parents=True, exist_ok=True)
    FLAGS.write_text(json.dumps(merged, indent=2), encoding="utf-8")
    return merged


def _spawn(script: str) -> subprocess.Popen:
    exe = python_exe()
    path = SRC / script
    if not path.exists() or not exe.exists():
        raise RuntimeError(f"Cannot start {script}: executable or script is missing.")

    env = dict(**__import__("os").environ)
    env["PYTHONPATH"] = str(SRC) + __import__("os").pathsep + env.get("PYTHONPATH", "")
    return subprocess.Popen(
        [str(exe), "-u", str(path)],
        cwd=str(user_data()),
        env=env,
        creationflags=creationflags(),
    )


def _watchdog_pids() -> list[int]:
    pids = list(pids_matching("rtsp_watchdog.py"))
    if os.name != "nt":
        try:
            pid = int((user_data() / "rtsp_watchdog.lock").read_text().strip())
            command = (Path("/proc") / str(pid) / "cmdline").read_bytes().split(b"\0")
            if any(Path(part.decode(errors="replace")).name == "rtsp_watchdog.py" for part in command):
                if pid not in pids:
                    pids.append(pid)
        except (OSError, ValueError):
            pass
    return pids


def watchdog_running() -> bool:
    if _watchdog_process is not None and _watchdog_process.poll() is None:
        return True
    return bool(_watchdog_pids())


def archive_running() -> bool:
    return bool(pids_matching("archive_recorder.py"))


def set_watchdog(on: bool) -> None:
    global _watchdog_process
    with _watchdog_lock:
        if on:
            if not watchdog_running():
                _watchdog_process = _spawn("rtsp_watchdog.py")
            return
        if _watchdog_process is not None and _watchdog_process.poll() is None:
            _watchdog_process.terminate()
            try:
                _watchdog_process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _watchdog_process.kill()
                _watchdog_process.wait()
        _watchdog_process = None
        kill_pids(_watchdog_pids())
        lock = user_data() / "rtsp_watchdog.lock"
        if lock.exists():
            try:
                lock.unlink()
            except OSError:
                pass


def set_archive(on: bool) -> None:
    if on:
        if not archive_running():
            _spawn("archive_recorder.py")
        return
    kill_pids(pids_matching("archive_recorder.py"))


def status() -> dict[str, Any]:
    flags = load_flags()
    return {
        "flags": flags,
        "watchdogRunning": watchdog_running(),
        "archiveRunning": archive_running(),
    }
