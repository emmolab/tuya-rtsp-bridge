"""On-demand go2rtc instance for the cameras in the current session."""
import json
import os
import shutil
import socket
import subprocess
import threading
import time
from urllib.parse import quote

from paths import bin_dir
from procutil import creationflags

API_PORT = 11984
API = f"http://127.0.0.1:{API_PORT}"


class MediaGateway:
    def __init__(self):
        self.lock = threading.RLock()
        self.process = None
        self.config = None

    def stop(self):
        with self.lock:
            if self.process and self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
            self.process = None

    def ensure(self, cameras, port):
        streams = {}
        for cam in cameras:
            device = cam["deviceId"]
            path = quote(cam.get("rtspPath") or f"/{device}")
            for quality in ("hd", "sd"):
                streams[f"{device}_{quality}"] = f"rtsp://127.0.0.1:{port}{path}/{quality}?backchannel=1"
        if not streams:
            raise RuntimeError("Sign in and discover cameras first.")
        webrtc_port = int(os.environ.get("TUYA_WEBRTC_PORT", "8555"))
        config = {
            "modules": ["api", "rtsp", "webrtc", "onvif", "mjpeg"],
            "api": {"listen": f"127.0.0.1:{API_PORT}",
                    "allow_paths": ["/onvif/", "/api/webrtc", "/api/frame.jpeg"]},
            "rtsp": {"listen": ":8556"},
            "webrtc": {"listen": f":{webrtc_port}"},
            "streams": streams,
        }
        if host := os.environ.get("TUYA_WEBRTC_HOST"):
            config["webrtc"]["candidates"] = [f"{host}:{webrtc_port}"]
        with self.lock:
            if self.process and self.process.poll() is None and self.config == config:
                return
            self.stop()
            exe = shutil.which("go2rtc", path=str(bin_dir())) or shutil.which("go2rtc")
            if not exe:
                raise RuntimeError("Install go2rtc 1.10.0 in bin/ or on PATH for WebRTC and ONVIF.")
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", API_PORT)) == 0:
                    raise RuntimeError(f"Media gateway port {API_PORT} is already in use.")
            self.process = subprocess.Popen([exe, "-config", json.dumps(config)], creationflags=creationflags())
            self.config = config
            for _ in range(50):
                if self.process.poll() is not None:
                    break
                try:
                    with socket.create_connection(("127.0.0.1", API_PORT), timeout=0.2):
                        return
                except OSError:
                    time.sleep(0.1)
            self.stop()
            raise RuntimeError("Media gateway failed to start. Check the bridge log.")
