"""The watchdog must not open camera streams or restart a running engine."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
_tmp = tempfile.TemporaryDirectory()
with patch.dict(os.environ, {"XDG_DATA_HOME": _tmp.name}):
    import rtsp_watchdog as watchdog
unittest.addModuleCleanup(_tmp.cleanup)


class WatchdogTest(unittest.TestCase):
    def test_running_engine_does_not_probe_or_restart(self):
        state = {"loggedIn": True, "flags": {"rtsp": True}, "cameras": [{"rtspHd": "rtsp://camera/hd"}]}
        with patch.object(watchdog, "bridge_state", return_value=state), \
             patch.object(watchdog, "port_up", return_value=True), \
             patch.object(watchdog, "restart_engine") as restart, \
             patch.object(watchdog.subprocess, "run") as process:
            watchdog.tick()
        restart.assert_not_called()
        process.assert_not_called()

    def test_stopped_engine_is_restarted(self):
        state = {"loggedIn": True, "flags": {"rtsp": True}}
        with patch.object(watchdog, "bridge_state", return_value=state), \
             patch.object(watchdog, "port_up", return_value=False), \
             patch.object(watchdog, "restart_engine") as restart, \
             patch.object(watchdog, "log"):
            watchdog.tick()
        restart.assert_called_once()

    def test_signed_out_engine_is_not_restarted(self):
        with patch.object(watchdog, "bridge_state", return_value={"loggedIn": False}), \
             patch.object(watchdog, "restart_engine") as restart:
            watchdog.tick()
        restart.assert_not_called()
