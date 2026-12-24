"""The primary QR flow uses mobile authorization for setup and completion."""
import unittest
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
_test_dirs = tempfile.TemporaryDirectory()
with patch.dict(os.environ, {"XDG_DATA_HOME": _test_dirs.name, "XDG_CONFIG_HOME": _test_dirs.name}):
    import server
unittest.addModuleCleanup(_test_dirs.cleanup)


class LoginFlowTest(unittest.TestCase):
    def setUp(self):
        self.handler = object.__new__(server.Handler)
        self.handler.headers = {}
        self.handler._json = Mock()
        self.client = Mock()
        self.client.login = None
        self.client.smartlife.begin_setup.return_value = "qr-token"
        self.client.smartlife.finish_setup.return_value = {"ok": True}

    def request(self, path, body):
        self.handler.path = path
        self.handler._read_json = Mock(return_value=body)
        with patch.object(server, "client", self.client), \
             patch.object(server, "public_state", return_value={"phase": "waiting"}), \
             patch.object(server, "finish_login"), patch.object(server, "set_phase"):
            self.handler._bridge_post()

    def test_start_uses_selected_app_and_returns_pending_state(self):
        self.request("/api/qr/start", {"region": "eu", "profile": "tuya_smart"})
        self.client.smartlife.begin_setup.assert_called_once_with("eu", "tuya_smart")
        self.assertEqual(self.client.token, "qr-token")
        self.handler._json.assert_called_once_with(200, {"phase": "waiting"})

    def test_home_choice_is_returned_without_authorizing(self):
        self.client.smartlife.finish_setup.return_value = {"homes": [{"id": 3, "name": "Home"}]}
        self.request("/api/qr/finish", {})
        self.client.smartlife.authorize_web.assert_not_called()
        self.handler._json.assert_called_once_with(200, {"homes": [{"id": 3, "name": "Home"}]})

    def test_finish_installs_authorized_session(self):
        import threading
        self.client._renew_lock = threading.RLock()
        self.request("/api/qr/finish", {"homeId": 3})
        self.client.smartlife.finish_setup.assert_called_once_with(None, 3)
        self.client.smartlife.authorize_web.assert_called_once_with(self.client)
        self.handler._json.assert_called_once_with(200, {"phase": "waiting"})
