"""Restart the RTSP engine if its listener stops."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import time
import urllib.request

from paths import engine_exe, user_data
from procutil import creationflags, kill_engine, pid_alive

LOCK = user_data() / "rtsp_watchdog.lock"
LOG = user_data() / "rtsp_watchdog.log"
EXE = engine_exe()
INTERVAL = 75


def log(msg: str) -> None:
    with LOG.open("a", encoding="utf-8") as f:
        f.write(time.strftime("%H:%M:%S ") + msg + "\n")


def already_running() -> bool:
    if not LOCK.exists():
        return False
    try:
        pid = int(LOCK.read_text(encoding="utf-8").strip())
    except ValueError:
        return False
    if pid == os.getpid():
        return False
    return pid_alive(pid)


def port_up() -> bool:
    s = socket.socket()
    s.settimeout(0.5)
    try:
        return s.connect_ex(("127.0.0.1", 8554)) == 0
    except OSError:
        return False
    finally:
        s.close()


def bridge_state() -> dict:
    try:
        with urllib.request.urlopen("http://127.0.0.1:8787/api/state", timeout=5) as response:
            return json.load(response)
    except Exception:
        return {}


def restart_engine() -> None:
    flags = creationflags()
    kill_engine()
    time.sleep(2)
    try:
        req = urllib.request.Request(
            "http://127.0.0.1:8787/api/rtsp/start",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=20).read()
        return
    except Exception as exc:
        log(f"api start fail {exc}")
    if EXE.exists():
        subprocess.Popen(
            [str(EXE), "rtsp", "start", "--port", "8554"],
            cwd=str(user_data()),
            creationflags=flags,
        )


def tick() -> None:
    state = bridge_state()
    if not state.get("loggedIn") or not (state.get("flags") or {}).get("rtsp"):
        return
    if not port_up():
        log("8554 down → restart")
        restart_engine()
        return


def main() -> None:
    if already_running():
        return
    LOCK.write_text(str(os.getpid()), encoding="utf-8")
    log("watchdog start")
    try:
        while True:
            try:
                tick()
            except Exception as exc:
                log(f"tick {type(exc).__name__} {exc}")
            time.sleep(INTERVAL)
    finally:
        try:
            if LOCK.exists() and LOCK.read_text(encoding="utf-8").strip() == str(os.getpid()):
                LOCK.unlink()
        except OSError:
            pass


if __name__ == "__main__":
    main()
