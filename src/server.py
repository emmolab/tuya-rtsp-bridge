"""Lokales Tuya→RTSP Brücken-Tool. UI auf http://127.0.0.1:8787"""
from __future__ import annotations

import io
import json
import os
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import traceback
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import requests
from media_gateway import API as MEDIA_API, MediaGateway
from dependency_update import DependencyUpdate

import qrcode
from PIL import Image

from rtsp_manager import RtspManager
from hd_proxy import MultiHdProxy
from tuya_client import REGIONS, TuyaClient, safe_poll_text, slug
from local_ptz import LocalPtz
import services

from paths import tuya_data, user_data, web_dir
from i18n import t, load_lang

ROOT = user_data()
WEB = web_dir()
DATA = tuya_data()
HOST = "0.0.0.0"
PORT = 8787

load_lang()
client = TuyaClient(DATA)
rtsp = RtspManager(ROOT)
hd_proxy = MultiHdProxy()
sd_proxy = MultiHdProxy(copy=True)
local_ptz = LocalPtz(DATA, client)
gateway = MediaGateway()
dependency_update = DependencyUpdate()
auth_lock = threading.RLock()
state_lock = threading.Lock()
ui_state = {
    "phase": "idle",
    "message": t("msg_qr"),
}

client.load_latest_session()
if client.login:
    ui_state["phase"] = "logged_in"
    ui_state["message"] = t("msg_session")


def lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def public_state() -> dict:
    ip = lan_ip()
    login = client.login or {}
    cameras = []
    used_names = set()
    for cam in client.cameras:
        path = cam.get("rtspPath") or f"/{cam.get('deviceId')}"
        fid = slug(cam.get("deviceName") or cam.get("deviceId") or "cam")
        base = fid
        suffix = 2
        while fid in used_names or f"{fid}_talk" in used_names or fid.endswith("_talk"):
            fid = f"{base}_{suffix}"
            suffix += 1
        used_names.add(fid)
        used_names.add(f"{fid}_talk")
        cameras.append(
            {
                **cam,
                "rtspHd": f"rtsp://{ip}:{rtsp.port}{path}/hd",
                "rtspSd": f"rtsp://{ip}:{rtsp.port}{path}/sd",
                "hlsHd": f"http://{ip}:{PORT}/live/{fid}/index.m3u8",
                "hlsSd": f"http://{ip}:{PORT}/live/{fid}/sd/index.m3u8",
                "frigateId": fid,
            }
        )
    with state_lock:
        phase = ui_state["phase"]
        message = ui_state["message"]
    state = {
        "phase": phase,
        "message": message,
        "region": client.region_id,
        "regions": {k: {"host": v["host"], "label": v["label"]} for k, v in REGIONS.items()},
        "host": client.host,
        "loginUrl": f"https://{client.host}/login",
        "loggedIn": bool(client.login),
        "user": {
            "nickname": login.get("nickname") or "",
            "email": login.get("email") or login.get("username") or "",
            "uid": login.get("uid") or "",
        }
        if client.login
        else None,
        "hasQr": bool(client.token) and phase == "waiting",
        "qrId": (client.token or "")[-12:],
        "authorizationPending": client.smartlife.pending is not None,
        "automaticAuthorization": client.smartlife.configured(),
        "pollCount": client.poll_count,
        "lastPoll": safe_poll_text(client.last_poll),
        "cameras": cameras,
        "discovery": getattr(client, "discovery", None) or {},
        "rtsp": rtsp.status(),
        "hdProxy": hd_proxy.status(),
        "sdProxy": sd_proxy.status(),
        "dependencies": dependency_update.status(),
        "onvifUrl": f"http://{ip}:{PORT}/onvif/device_service",
        "lanIp": ip,
        "uiPort": PORT,
        "lang": __import__("i18n").current_lang(),
        "error": client.last_error,
        **services.status(),
        "hlsRunning": any((v or {}).get("running") for v in hd_proxy.status().values()),
    }
    state["frigateConfig"] = frigate_yaml(state)
    return state


def apply_service_flags(body: dict) -> dict:
    flags = services.save_flags(body)
    if not flags["rtsp"]:
        gateway.stop()
    if flags["rtsp"]:
        if not rtsp.running():
            rtsp.start()
    else:
        hd_proxy.stop()
        sd_proxy.stop()
        rtsp.stop()
    if flags["hls"] and rtsp.running():
        start_hls_proxies()
    else:
        hd_proxy.stop()
        sd_proxy.stop()
    services.set_watchdog(flags["watchdog"])
    services.set_archive(flags["archive"])
    return flags


def restart_rtsp_engine() -> None:
    hd_proxy.stop()
    sd_proxy.stop()
    rtsp.stop()
    time.sleep(0.4)
    rtsp.start()


def restart_ui_later() -> None:
    gateway.stop()
    from procutil import creationflags, python_exe

    server = Path(__file__).resolve()
    exe = python_exe()
    flags = creationflags()
    if os.name == "nt":
        cmd = f'ping -n 3 127.0.0.1 >nul & "{exe}" -u "{server}"'
    else:
        cmd = f'sleep 2 && "{exe}" -u "{server}"'
    env = os.environ.copy()
    env["PYTHONPATH"] = str(server.parent) + os.pathsep + env.get("PYTHONPATH", "")
    subprocess.Popen(
        cmd,
        shell=True,
        cwd=str(user_data()),
        env=env,
        creationflags=flags,
    )
    threading.Thread(target=lambda: (time.sleep(0.5), os._exit(0)), daemon=True).start()


def start_hls_proxies() -> None:
    """Nur manuell oder Flag HLS. Autostart aus — Agent nutzt RTSP."""
    if not rtsp.running() or not client.cameras:
        return
    for cam in client.cameras:
        cam_id = slug(cam.get("deviceName") or cam.get("deviceId") or "cam")
        path = cam.get("rtspPath") or f"/{cam.get('deviceId')}"
        url = f"rtsp://127.0.0.1:{rtsp.port}{path}/hd"
        try:
            hd_proxy.get(cam_id).start(url)
        except Exception as exc:
            set_phase("logged_in", f"HD-Proxy für {cam_id}: {exc}")


def set_phase(phase: str, message: str) -> None:
    with state_lock:
        ui_state["phase"] = phase
        ui_state["message"] = message


def qr_png_bytes() -> bytes:
    """Square QR PNG at fixed pixel size — GUI must not stretch further."""
    payload = client.qr_payload()
    # box_size picked so final image ≈ 320px after border
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=2,
    )
    qr.add_data(payload)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    # Normalize to fixed size with NEAREST (module edges stay sharp).
    target = 320
    if img.size != (target, target):
        img = img.resize((target, target), Image.Resampling.NEAREST)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def finish_login():
    set_phase("logged_in", "Signed in. Finding cameras…")
    try:
        cams = client.discover_cameras()
        if cams:
            apply_service_flags(services.load_flags())
            local_ptz.warmup([cam["deviceId"] for cam in cams])
        set_phase("logged_in", client.discovery.get("note") or f"{len(cams)} camera(s) found.")
    except Exception as exc:
        set_phase("logged_in", f"Signed in. Camera setup: {exc}")


def renew_sessions(stop):
    while not stop.is_set():
        with auth_lock:
            if client.smartlife.configured() and client.smartlife.due():
                client._try_session_relogin()
        stop.wait(900)


def frigate_yaml(state: dict) -> str:
    cameras = state["cameras"]
    if not cameras:
        return "# Discover cameras to generate the Frigate configuration.\n"

    lines = [
        "# Merge these sections into your existing Frigate config.",
        "# Set go2rtc.webrtc.candidates to your Frigate host address if needed.",
        "go2rtc:",
        "  streams:",
    ]
    for cam in cameras:
        name = cam["frigateId"]
        source = cam["rtspHd"]
        lines += [
            f"    {name}:",
            f"      - {json.dumps(source + '#backchannel=0')}",
            f"    {name}_talk:",
            f"      - {json.dumps(source + '?backchannel=1')}",
        ]

    lines += ["", "cameras:"]
    for cam in cameras:
        name = cam["frigateId"]
        lines += [
            f"  {name}:",
            "    ffmpeg:",
            "      inputs:",
            f"        - path: rtsp://127.0.0.1:8554/{name}",
            "          input_args: preset-rtsp-restream",
            "          roles: [detect, record]",
            "    live:",
            "      streams:",
            f"        Live: {name}",
            f"        Two-way audio: {name}_talk",
            "",
        ]
    return "\n".join(lines)


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(WEB), **kwargs)

    def log_message(self, fmt: str, *args) -> None:
        msg = fmt % args
        if "/api/state" in msg:
            return
        try:
            sys.stderr.write("[ui] " + msg + "\n")
        except Exception:
            pass

    def _json(self, code: int, payload) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _text(self, code: int, text: str, ctype: str) -> None:
        raw = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        return json.loads(self.rfile.read(n).decode("utf-8") or "{}")

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            html = (WEB / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return
        if path == "/api/frame.jpeg":
            self._media_request(path)
            return
        if path == "/api/state":
            self._json(200, public_state())
            return
        if path == "/api/qr.png":
            if not client.token:
                self.send_error(404, "Kein QR")
                return
            png = qr_png_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(png)))
            self.end_headers()
            self.wfile.write(png)
            return
        if path == "/api/frigate.yaml":
            self._text(200, frigate_yaml(public_state()), "text/yaml; charset=utf-8")
            return
        return super().do_GET()

    def _media_request(self, path):
        try:
            if not client.login or not rtsp.running():
                self._json(503, {"error": "Start the RTSP service and sign in first."})
                return
            params = {}
            if path in ("/api/webrtc", "/api/frame.jpeg"):
                src = parse_qs(urlparse(self.path).query).get("src", [""])[0]
                if src not in {f"{cam['deviceId']}_{q}" for cam in client.cameras for q in ("hd", "sd")}:
                    self._json(404, {"error": "Unknown camera profile"})
                    return
                params["src"] = src
            size = int(self.headers.get("Content-Length", 0))
            if not 0 <= size <= 131072:
                self.send_error(413)
                return
            gateway.ensure(client.cameras, rtsp.port)
            response = requests.request(self.command, MEDIA_API + path, params=params,
                data=self.rfile.read(size), headers={"Host": self.headers["Host"],
                "Content-Type": self.headers.get("Content-Type", "")}, timeout=30,
                allow_redirects=False)
            self.send_response(response.status_code)
            self.send_header("Content-Type", response.headers.get("Content-Type", "application/octet-stream"))
            self.send_header("Content-Length", str(len(response.content)))
            self.end_headers()
            self.wfile.write(response.content)
        except (OSError, ValueError, RuntimeError, requests.RequestException) as exc:
            self._json(503, {"error": str(exc)})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path.startswith("/onvif/") or path == "/api/webrtc":
            self._media_request(path)
            return
        with auth_lock:
            self._bridge_post()

    def _bridge_post(self):
        global client, local_ptz
        path = urlparse(self.path).path
        try:
            body = self._read_json()
            if path in ("/api/qr/start", "/api/qr/finish"):
                origin = self.headers.get("Origin")
                if origin and urlparse(origin).netloc != self.headers.get("Host"):
                    self._json(403, {"error": "Origin does not match this server."})
                    return
                try:
                    if path == "/api/qr/start":
                        region = str(body.get("region") or "")
                        profile = str(body.get("profile") or "smart_life")
                        if region not in REGIONS or profile not in ("smart_life", "tuya_smart"):
                            raise ValueError("Select a valid server and app.")
                        if client.login and client.host != REGIONS[region]["host"]:
                            raise ValueError("Select the server used by your existing camera session.")
                        if not client.login:
                            client.set_region(region)
                        else:
                            region = client.region_id
                        client.token = client.smartlife.begin_setup(region, profile)
                        set_phase("waiting", "Scan and confirm in your phone app, then select I approved.")
                        self._json(200, public_state())
                    else:
                        home = body.get("homeId")
                        result = client.smartlife.finish_setup((client.login or {}).get("uid"),
                                                               int(home) if home is not None else None)
                        if result.get("homes"):
                            self._json(200, result)
                            return
                        with client._renew_lock:
                            client.smartlife.authorize_web(client)
                        finish_login()
                        self._json(200, public_state())
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                except Exception:
                    self._json(502, {"error": "Mobile authorization failed. Scan and confirm in the selected app, then try again."})
                return
            if path == "/api/ptz/move":
                device_id = body.get("deviceId")
                direction = body.get("direction")
                if not device_id or not direction:
                    self._json(400, {"error": "deviceId and direction required"})
                    return
                try:
                    res = local_ptz.move(str(device_id), str(direction))
                    self._json(200, {"status": "ok", "response": res})
                except Exception as exc:
                    self._json(500, {"error": f"PTZ: {exc}"})
                return

            if path == "/api/dependencies/update":
                origin = self.headers.get("Origin")
                if origin and urlparse(origin).netloc != self.headers.get("Host"):
                    self._json(403, {"error": "Origin does not match this server."})
                    return
                try:
                    dependency_update.start()
                except RuntimeError as exc:
                    self._json(409, {"error": str(exc)})
                    return
                self._json(202, dependency_update.status())
                return

            if path == "/api/cloud/auth":
                # Smart Life reverse-app login (public app secrets, user password once)
                email = (body.get("email") or "").strip()
                password = body.get("password") or ""
                country = str(body.get("countryCode") or "49")
                if not password:
                    self._json(400, {"error": "password required"})
                    return
                if not email:
                    # fall back to session email
                    try:
                        lr = getattr(client, "login", None) or {}
                        email = (lr.get("email") if isinstance(lr, dict) else "") or ""
                    except Exception:
                        email = ""
                if not email:
                    self._json(400, {"error": "email required"})
                    return
                try:
                    local_ptz.cloud.set_credentials(email, password, country)
                    local_ptz.cloud.login(force=True)
                    self._json(
                        200,
                        {
                            "status": "ok",
                            "cloud": True,
                            "email": email,
                            "hasSid": bool(local_ptz.cloud._sid),
                        },
                    )
                except Exception as exc:
                    self._json(500, {"error": f"Cloud-Auth: {exc}"})
                return

            if path == "/api/logout":
                services.set_watchdog(False)
                services.set_archive(False)
                hd_proxy.stop()
                sd_proxy.stop()
                rtsp.stop()
                gateway.stop()
                client.logout()
                local_ptz = LocalPtz(DATA, client)
                set_phase("idle", "Signed out.")
                self._json(200, public_state())
                return
            if path == "/api/cameras/refresh":
                if client.login:
                    try:
                        client.save_session()
                    except Exception:
                        pass
                cams = client.discover_cameras()
                set_phase("logged_in", f"{len(cams)} Kamera(s) gefunden.")
                try:
                    restart_rtsp_engine()
                    apply_service_flags(services.load_flags())
                    set_phase("logged_in", f"{len(cams)} Kamera(s) · RTSP :{rtsp.port}")
                except Exception as exc:
                    set_phase("logged_in", f"{len(cams)} Kamera(s). RTSP: {exc}")
                self._json(200, public_state())
                return
            if path == "/api/rtsp/start":
                rtsp.start(int(body.get("port") or 8554))
                self._json(200, public_state())
                return
            if path == "/api/rtsp/stop":
                gateway.stop()
                hd_proxy.stop()
                sd_proxy.stop()
                rtsp.stop()
                self._json(200, public_state())
                return
            if path == "/api/hd-proxy/start":
                start_hls_proxies()
                self._json(200, public_state())
                return
            if path == "/api/hd-proxy/stop":
                hd_proxy.stop()
                sd_proxy.stop()
                self._json(200, public_state())
                return
            if path == "/api/flags":
                apply_service_flags(body)
                self._json(200, public_state())
                return
            if path == "/api/lang":
                from i18n import save_lang
                save_lang(str(body.get("lang") or "en"))
                self._json(200, public_state())
                return
            if path == "/api/restart/rtsp":
                restart_rtsp_engine()
                self._json(200, public_state())
                return
            if path == "/api/restart/ui":
                self._json(200, {"ok": True, "restart": "ui"})
                restart_ui_later()
                return
            if path == "/api/restart/all":
                hd_proxy.stop()
                sd_proxy.stop()
                services.set_archive(False)
                restart_rtsp_engine()
                self._json(200, public_state())
                restart_ui_later()
                return
            self._json(404, {"error": "unknown"})
        except Exception as exc:
            traceback.print_exc()
            self._json(500, {"error": str(exc)})


def _attach_file_log() -> None:
    log = ROOT / "server_utf8.log"
    try:
        fh = open(log, "a", encoding="utf-8", buffering=1)
    except OSError:
        return
    tty = False
    try:
        tty = bool(sys.stdout) and sys.stdout.isatty()
    except Exception:
        tty = False
    if not tty:
        sys.stdout = fh
        sys.stderr = fh


def main() -> None:
    _attach_file_log()
    WEB.mkdir(parents=True, exist_ok=True)
    if client.login:
        try:
            # Always discover cameras when session is loaded
            cams = client.discover_cameras()
            set_phase("logged_in", f"{len(cams)} Kamera(s) gefunden.")
            client.cameras = cams
            if cams:
                try:
                    rtsp.start()
                    apply_service_flags(services.load_flags())
                    set_phase("logged_in", f"{len(cams)} Kamera(s) · RTSP :{rtsp.port}")
                    local_ptz.warmup([c.get("deviceId") for c in cams if c.get("deviceId")])
                except Exception as exc:
                    set_phase("logged_in", f"{len(cams)} Kamera(s). RTSP: {exc}")
        except Exception as exc:
            set_phase("logged_in", f"Sitzung geladen. Kamerasuche: {exc}")

    httpd = ThreadingHTTPServer((HOST, PORT), Handler)
    httpsd = None
    cert = os.environ.get("TUYA_HTTPS_CERT")
    key = os.environ.get("TUYA_HTTPS_KEY")
    if cert or key:
        if not cert or not key:
            raise RuntimeError("Set both TUYA_HTTPS_CERT and TUYA_HTTPS_KEY.")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        https_port = int(os.environ.get("TUYA_HTTPS_PORT", "8788"))
        httpsd = ThreadingHTTPServer((HOST, https_port), Handler)
        httpsd.socket = context.wrap_socket(httpsd.socket, server_side=True)
        threading.Thread(target=httpsd.serve_forever, daemon=True).start()
        print(f"HTTPS admin page listening on port {https_port}")
    print(f"Tuya-Brücke: http://127.0.0.1:{PORT}  (PTZ=LAN-DP 119)")
    stop = threading.Event()
    threading.Thread(target=renew_sessions, args=(stop,), daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=httpd.shutdown).start())
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        if httpsd:
            httpsd.shutdown()
            httpsd.server_close()
        gateway.stop()
        hd_proxy.stop()
        sd_proxy.stop()
        rtsp.stop()
        httpd.server_close()


if __name__ == "__main__":
    main()
