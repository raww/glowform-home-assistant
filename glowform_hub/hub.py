#!/usr/bin/env python3
"""Glowform hub: keeps a room effect playing across every light in a room, with the phone closed.

The Glowform app renders one seamless loop of the effect for each light in the room (in that
light's own LED format, with its latency lead already applied) and uploads it here. The hub then
plays every loop from one clock, so a Twinkly set, a WLED strip and Home Assistant lamps stay in
step. Nothing leaves the local network.

Pure standard library so it starts fast inside any Home Assistant OS container.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import ssl
import struct
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

VERSION = "0.2.1"
DEFAULT_PORT = 8796
MAX_BODY_BYTES = 48 * 1024 * 1024
STATUS_ENTITY = "sensor.glowform_hub"


def log(msg: str) -> None:
    print(f"[glowform-hub] {msg}", flush=True)


def data_dir() -> Path:
    path = Path(os.environ.get("GLOWFORM_DATA_DIR", "/data"))
    if not path.exists():
        path = Path(os.environ.get("GLOWFORM_FALLBACK_DATA_DIR", "/tmp/glowform-hub"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def load_options(directory: Path) -> dict[str, Any]:
    opts = {"port": DEFAULT_PORT, "lamp_updates_per_second": 1.0}
    try:
        opts.update(json.loads((directory / "options.json").read_text()))
    except (OSError, ValueError):
        pass
    return opts


# ---------------------------------------------------------------------------
# Home Assistant (through the Supervisor)
# ---------------------------------------------------------------------------

class Supervisor:
    """Talks to Home Assistant on the hub's own behalf, with the Supervisor token."""

    def __init__(self, token: str | None = None, base: str = "http://supervisor"):
        self.token = token if token is not None else os.environ.get("SUPERVISOR_TOKEN", "")
        self.base = base.rstrip("/")

    @property
    def available(self) -> bool:
        return bool(self.token)

    def request(self, path: str, method: str = "GET", payload: Any = None, timeout: float = 4.0) -> Any:
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(
            f"{self.base}/{path.lstrip('/')}",
            data=data,
            method=method,
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode() or "{}"
        return json.loads(raw)

    def call_light(self, service: str, body: dict[str, Any]) -> None:
        self.request(f"core/api/services/light/{service}", "POST", body)

    def set_state(self, entity_id: str, state: str, attributes: dict[str, Any]) -> None:
        self.request(f"core/api/states/{entity_id}", "POST", {"state": state, "attributes": attributes})

    def core_api_base(self) -> str:
        """Where Home Assistant's own API answers on this machine, to check a person's token."""
        try:
            info = self.request("core/info").get("data", {})
            port = int(info.get("port") or 8123)
            scheme = "https" if info.get("ssl") else "http"
            return f"{scheme}://127.0.0.1:{port}/api/"
        except Exception:
            return "http://127.0.0.1:8123/api/"

    def lan_address(self) -> str | None:
        """The host's address on the home network, so the app can find the hub."""
        try:
            info = self.request("network/info").get("data", {})
            ifaces = info.get("interfaces") or []
            ifaces.sort(key=lambda i: not i.get("primary"))
            for iface in ifaces:
                for addr in (iface.get("ipv4") or {}).get("address") or []:
                    ip = str(addr).split("/")[0]
                    if ip and not ip.startswith("127."):
                        return ip
        except Exception:
            pass
        return guess_lan_address()


def guess_lan_address() -> str | None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("10.255.255.255", 1))
        return sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()


class TokenChecker:
    """Accepts a request when it carries a Home Assistant access token that Home Assistant accepts.

    The app already holds the person's long-lived token, so no extra pairing step is needed.
    Good answers are remembered for ten minutes; the token itself is never stored.
    """

    def __init__(self, check: Callable[[str], bool], ttl: float = 600.0):
        self.check = check
        self.ttl = ttl
        self.ok: dict[str, float] = {}
        self.lock = threading.Lock()

    def allows(self, token: str) -> bool:
        if not token:
            return False
        key = hashlib.sha256(token.encode()).hexdigest()
        now = time.monotonic()
        with self.lock:
            if self.ok.get(key, 0) > now:
                return True
        good = False
        try:
            good = self.check(token)
        except Exception:
            good = False
        if good:
            with self.lock:
                self.ok[key] = now + self.ttl
        return good


def ha_token_check(api_base_getter: Callable[[], str]) -> Callable[[str], bool]:
    insecure = ssl.create_default_context()
    insecure.check_hostname = False
    insecure.verify_mode = ssl.CERT_NONE  # loopback only: Home Assistant's own certificate won't name 127.0.0.1

    def check(token: str) -> bool:
        req = urllib.request.Request(api_base_getter(), headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=4.0, context=insecure) as resp:
                return resp.status == 200
        except urllib.error.HTTPError:
            return False

    return check


# ---------------------------------------------------------------------------
# Wire formats
# ---------------------------------------------------------------------------

def ddp_packets(rgb: bytes) -> list[bytes]:
    """WLED DDP (UDP 4048): 10-byte header, RGB 8-bit, push flag on the last packet."""
    out = []
    offset = 0
    while offset < len(rgb):
        end = min(len(rgb), offset + 1440)
        flags = 0x41 if end == len(rgb) else 0x40
        out.append(struct.pack(">BBBBIH", flags, 0, 0x01, 0x01, offset, end - offset) + rgb[offset:end])
        offset = end
    return out


def twinkly_v3_packets(token: bytes, frame: bytes) -> list[bytes]:
    """Twinkly real-time UDP 7777, version 3: token, then 900-byte fragments."""
    out = []
    for index, offset in enumerate(range(0, len(frame), 900)):
        out.append(bytes([0x03]) + token + bytes([0x00, 0x00, index & 0xFF]) + frame[offset:offset + 900])
    return out


class UDPSender:
    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addresses: dict[str, str] = {}

    def send(self, host: str, port: int, packets: list[bytes]) -> None:
        ip = self.addresses.get(host)
        if ip is None:
            ip = socket.gethostbyname(host)
            self.addresses[host] = ip
        for packet in packets:
            self.sock.sendto(packet, (ip, port))


def http_json(url: str, payload: Any = None, token: str | None = None, timeout: float = 3.0) -> Any:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Auth-Token"] = token
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode() or "{}"
    return json.loads(raw)


# ---------------------------------------------------------------------------
# Lights
# ---------------------------------------------------------------------------

class Light:
    kind = ""

    def __init__(self, spec: dict[str, Any], frames: int):
        self.name = str(spec.get("name") or spec.get("host") or spec.get("entity_id") or "Light")
        self.frames = frames
        self.error: str | None = None

    def start(self) -> None: ...
    def stop(self) -> None: ...
    def status(self) -> dict[str, Any]:
        return {"name": self.name, "kind": self.kind, "ok": self.error is None, "problem": self.error}


class StrandLight(Light):
    """A Twinkly set or WLED strip: one frame of raw LED bytes per tick."""

    def __init__(self, spec: dict[str, Any], frames: int, bytes_per_led: int):
        super().__init__(spec, frames)
        # "host" or "host:http_port"; real-time frames always go to the light's own UDP port.
        self.http_host = str(spec["host"]).strip()
        if not self.http_host or "/" in self.http_host or " " in self.http_host or "@" in self.http_host:
            raise ValueError(f"{self.name}: bad host")
        self.host = self.http_host.split(":")[0]
        self.led_count = int(spec["led_count"])
        self.bpl = bytes_per_led
        self.frame_size = self.led_count * self.bpl
        self.data = base64.b64decode(spec["data"])
        if self.led_count <= 0 or len(self.data) != self.frame_size * frames:
            raise ValueError(f"{self.name}: expected {self.frame_size * frames} bytes, got {len(self.data)}")
        self.stop_event = threading.Event()

    def frame(self, index: int) -> bytes:
        o = (index % self.frames) * self.frame_size
        return self.data[o:o + self.frame_size]

    def packets(self, index: int) -> list[bytes] | None:
        raise NotImplementedError

    def stop(self) -> None:
        self.stop_event.set()


class TwinklyLight(StrandLight):
    kind = "twinkly"
    port = 7777

    def __init__(self, spec: dict[str, Any], frames: int):
        super().__init__(spec, frames, int(spec.get("bytes_per_led", 3)))
        self.token_text: str | None = None
        self.token: bytes | None = None
        self.restore_mode = "movie"
        self.first_login = True
        self.keepalive_seconds = 3.0
        self.base = f"http://{self.http_host}/xled/v1"

    def login(self) -> None:
        challenge = base64.b64encode(os.urandom(32)).decode()
        reply = http_json(f"{self.base}/login", {"challenge": challenge})
        token = reply["authentication_token"]
        http_json(f"{self.base}/verify", {"challenge-response": reply.get("challenge-response", "")}, token)
        self.token_text = token
        self.token = base64.b64decode(token)

    def ensure_realtime(self) -> None:
        """Logs in when needed (Home Assistant's own Twinkly integration can replace the token) and
        puts the set back into real-time mode if anything switched it out."""
        if self.token_text is None:
            self.login()
        try:
            mode = http_json(f"{self.base}/led/mode", token=self.token_text).get("mode")
        except urllib.error.HTTPError as err:
            if err.code != 401:
                raise
            self.token_text = None
            self.token = None
            self.login()
            mode = http_json(f"{self.base}/led/mode", token=self.token_text).get("mode")
        if self.first_login:
            self.restore_mode = "movie" if mode in (None, "rt", "off") else str(mode)
            self.first_login = False
        if mode != "rt":
            http_json(f"{self.base}/led/mode", {"mode": "rt"}, self.token_text)

    def start(self) -> None:
        self.keeper = threading.Thread(target=self._keepalive, name=f"twinkly-{self.host}", daemon=True)
        self.keeper.start()

    def _keepalive(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.ensure_realtime()
                self.error = None
            except Exception as exc:  # unreachable, rebooting, or a refused login
                self.error = f"Not reaching {self.name} ({exc.__class__.__name__})"
                self.token_text = None
                self.token = None
            self.stop_event.wait(self.keepalive_seconds)

    def packets(self, index: int) -> list[bytes] | None:
        token = self.token
        if token is None or len(token) != 8:
            return None
        return twinkly_v3_packets(token, self.frame(index))

    def stop(self) -> None:
        super().stop()
        keeper = getattr(self, "keeper", None)
        if keeper is not None:
            keeper.join(timeout=4.0)  # so it can't switch real-time back on after the restore
        token, mode = self.token_text, self.restore_mode
        if token is None:
            return
        try:
            http_json(f"{self.base}/led/mode", {"mode": mode}, token)
        except Exception:
            pass


class WLEDLight(StrandLight):
    kind = "wled"
    port = 4048

    def __init__(self, spec: dict[str, Any], frames: int):
        super().__init__(spec, frames, 3)
        self.base = f"http://{self.http_host}/json"

    def start(self) -> None:
        threading.Thread(target=self._check, name=f"wled-{self.host}", daemon=True).start()

    def _check(self) -> None:
        first = True
        while not self.stop_event.is_set():
            try:
                if first:
                    http_json(f"{self.base}/state", {"on": True, "lor": 0})
                    first = False
                else:
                    http_json(f"{self.base}/info")
                self.error = None
            except Exception as exc:
                self.error = f"Not reaching {self.name} ({exc.__class__.__name__})"
            self.stop_event.wait(20.0)

    def packets(self, index: int) -> list[bytes] | None:
        return ddp_packets(self.frame(index))

    def stop(self) -> None:
        super().stop()
        try:
            http_json(f"{self.base}/state", {"live": False})
        except Exception:
            pass


class LampLight(Light):
    """A Home Assistant light entity: one colour per tick as [r, g, b, brightness], 0 = off."""

    kind = "ha_light"

    def __init__(self, spec: dict[str, Any], frames: int):
        super().__init__(spec, frames)
        self.entity_id = str(spec["entity_id"])
        if not self.entity_id.startswith("light."):
            raise ValueError(f"{self.name}: not a light entity")
        self.supports_color = bool(spec.get("supports_color", True))
        self.data = base64.b64decode(spec["data"])
        if len(self.data) != 4 * frames:
            raise ValueError(f"{self.name}: expected {4 * frames} colour bytes, got {len(self.data)}")
        self.last_sent: tuple[int, int, int, int] | None = None

    def colour(self, index: int) -> tuple[int, int, int, int]:
        o = (index % self.frames) * 4
        r, g, b, bri = self.data[o:o + 4]
        return r, g, b, bri

    def service_call(self, index: int, transition: float) -> tuple[str, dict[str, Any]] | None:
        """The light.turn_on / turn_off call for this tick, or None when it hasn't visibly changed."""
        now = self.colour(index)
        last = self.last_sent
        if last is not None and max(abs(a - b) for a, b in zip(now, last)) < 13:
            return None
        if last is not None and last[3] < 2 and now[3] < 2:
            return None
        self.last_sent = now
        r, g, b, bri = now
        if bri < 2:
            return "turn_off", {"entity_id": self.entity_id, "transition": transition}
        body: dict[str, Any] = {"entity_id": self.entity_id, "brightness": bri, "transition": transition}
        if self.supports_color and max(r, g, b) > 0:
            body["rgb_color"] = [r, g, b]
        return "turn_on", body


def build_lights(show: dict[str, Any]) -> list[Light]:
    frames = int(show["frames"])
    if not 1 <= frames <= 20000:
        raise ValueError("frames out of range")
    lights: list[Light] = []
    for spec in show.get("lights") or []:
        kind = spec.get("kind")
        if kind == "twinkly":
            lights.append(TwinklyLight(spec, frames))
        elif kind == "wled":
            lights.append(WLEDLight(spec, frames))
        elif kind == "ha_light":
            lights.append(LampLight(spec, frames))
        else:
            raise ValueError(f"unknown light kind {kind!r}")
    if not lights:
        raise ValueError("no lights in show")
    return lights


# ---------------------------------------------------------------------------
# Player
# ---------------------------------------------------------------------------

class Player:
    def __init__(self, directory: Path, supervisor: Supervisor, options: dict[str, Any],
                 sender: UDPSender | None = None):
        self.dir = directory
        self.supervisor = supervisor
        self.options = options
        self.sender = sender or UDPSender()
        self.lock = threading.Lock()
        self.show: dict[str, Any] | None = None
        self.lights: list[Light] = []
        self.stop_event = threading.Event()
        self.threads: list[threading.Thread] = []
        self.started_at: float | None = None
        self.hub_url: str | None = None
        self._load()

    # Persistence: the last show and whether it was playing survive restarts of the add-on or HA.
    def _load(self) -> None:
        try:
            self.show = json.loads((self.dir / "show.json").read_text())
        except (OSError, ValueError):
            self.show = None

    def resume_if_needed(self) -> None:
        try:
            playing = json.loads((self.dir / "state.json").read_text()).get("playing")
        except (OSError, ValueError):
            playing = False
        if playing and self.show:
            try:
                self.play()
                log(f"Resumed {self.show.get('name')}")
            except Exception as exc:
                log(f"Couldn't resume the last show: {exc}")

    def _save_state(self, playing: bool) -> None:
        (self.dir / "state.json").write_text(json.dumps({"playing": playing}))

    @property
    def playing(self) -> bool:
        return self.started_at is not None

    def load_show(self, show: dict[str, Any]) -> None:
        build_lights(show)  # validate before replacing anything
        fps = float(show.get("fps", 20))
        if not 1 <= fps <= 60:
            raise ValueError("fps out of range")
        with self.lock:
            self.show = show
            (self.dir / "show.json").write_text(json.dumps(show))

    def play(self) -> None:
        with self.lock:
            if not self.show:
                raise ValueError("no show uploaded yet")
            self._stop_locked()
            self.lights = build_lights(self.show)
            self.stop_event = threading.Event()
            fps = float(self.show.get("fps", 20))
            for light in self.lights:
                light.start()
            strands = [l for l in self.lights if isinstance(l, StrandLight)]
            lamps = [l for l in self.lights if isinstance(l, LampLight)]
            self.threads = [threading.Thread(target=self._strand_loop, args=(strands, fps, self.stop_event), daemon=True)]
            if lamps:
                self.threads.append(threading.Thread(target=self._lamp_loop, args=(lamps, fps, self.stop_event), daemon=True))
            self.started_at = time.monotonic()
            for t in self.threads:
                t.start()
            self._save_state(True)
        self.publish_status()

    def stop(self) -> None:
        with self.lock:
            self._stop_locked()
            self._save_state(False)
        self.publish_status()

    def _stop_locked(self) -> None:
        self.stop_event.set()
        for t in self.threads:
            t.join(timeout=2.0)
        self.threads = []
        for light in self.lights:
            light.stop()
        self.lights = []
        self.started_at = None

    def _strand_loop(self, strands: list[StrandLight], fps: float, stop: threading.Event) -> None:
        t0 = time.monotonic()
        dt = 1.0 / fps
        index = 0
        while not stop.is_set():
            for strand in strands:
                packets = strand.packets(index)
                if packets:
                    try:
                        self.sender.send(strand.host, strand.port, packets)
                    except OSError as exc:
                        strand.error = f"Not reaching {strand.name} ({exc.__class__.__name__})"
            # Stay on the wall clock: a slow tick skips ahead instead of drifting out of step.
            index = int((time.monotonic() - t0) / dt) + 1
            stop.wait(max(0.0, t0 + index * dt - time.monotonic()))

    def _lamp_loop(self, lamps: list[LampLight], fps: float, stop: threading.Event) -> None:
        t0 = time.monotonic()
        hz = max(0.2, min(4.0, float(self.options.get("lamp_updates_per_second", 1.0))))
        transition = round(1.0 / hz, 2)
        while not stop.is_set():
            index = int((time.monotonic() - t0 + transition / 2) * fps)
            for lamp in lamps:
                call = lamp.service_call(index, transition)
                if call is None:
                    continue
                try:
                    self.supervisor.call_light(*call)
                    lamp.error = None
                except Exception as exc:
                    lamp.error = f"Home Assistant refused {lamp.entity_id} ({exc.__class__.__name__})"
                    lamp.last_sent = None
            stop.wait(1.0 / hz)

    def status(self) -> dict[str, Any]:
        show = self.show or {}
        return {
            "version": VERSION,
            "playing": self.playing,
            "show": show.get("name"),
            "room": show.get("room"),
            "fps": show.get("fps"),
            "frames": show.get("frames"),
            "lights": [l.status() for l in self.lights]
            or [{"name": s.get("name"), "kind": s.get("kind"), "ok": None, "problem": None} for s in show.get("lights") or []],
            "hub_url": self.hub_url,
        }

    def publish_status(self) -> None:
        """Shows the hub in Home Assistant as sensor.glowform_hub, which is also how the app finds it."""
        if not self.supervisor.available:
            return
        s = self.status()
        try:
            self.supervisor.set_state(STATUS_ENTITY, "playing" if s["playing"] else "idle", {
                "friendly_name": "Glowform hub",
                "icon": "mdi:string-lights",
                "hub_url": s["hub_url"],
                "show": s["show"],
                "room": s["room"],
                "lights": [l["name"] for l in s["lights"]],
                "problems": [l["problem"] for l in s["lights"] if l.get("problem")],
                "version": VERSION,
            })
        except Exception as exc:
            log(f"Couldn't update {STATUS_ENTITY}: {exc}")


# ---------------------------------------------------------------------------
# HTTP API
# ---------------------------------------------------------------------------

def make_handler(player: Player, tokens: TokenChecker):
    class Handler(BaseHTTPRequestHandler):
        server_version = f"GlowformHub/{VERSION}"

        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _send(self, code: int, obj: Any) -> None:
            raw = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _authorised(self) -> bool:
            # Home Assistant itself (rest_command, automations) calls from this machine.
            if self.client_address[0] in ("127.0.0.1", "::1"):
                return True
            header = self.headers.get("Authorization", "")
            token = header[7:].strip() if header.lower().startswith("bearer ") else ""
            if tokens.allows(token):
                return True
            self._send(401, {"error": "Send a Home Assistant access token as 'Authorization: Bearer …'."})
            return False

        def _body(self) -> dict[str, Any] | None:
            n = int(self.headers.get("Content-Length", "0") or 0)
            if n > MAX_BODY_BYTES:
                self._send(413, {"error": "show too large"})
                return None
            if n <= 0:
                return {}
            try:
                body = json.loads(self.rfile.read(n).decode())
            except ValueError as exc:
                self._send(400, {"error": f"invalid json: {exc}"})
                return None
            if not isinstance(body, dict):
                self._send(400, {"error": "expected a JSON object"})
                return None
            return body

        def do_GET(self) -> None:
            if self.path == "/api/health":
                self._send(200, {"ok": True, "app": "glowform-hub", "version": VERSION, "playing": player.playing})
            elif self.path == "/api/status":
                if self._authorised():
                    self._send(200, player.status())
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self) -> None:
            if self.path not in ("/api/show", "/api/play", "/api/stop"):
                self._send(404, {"error": "not found"})
                return
            if not self._authorised():
                return
            body = self._body()
            if body is None:
                return
            try:
                if self.path == "/api/show":
                    player.load_show(body)
                    if body.get("play", True):
                        player.play()
                elif self.path == "/api/play":
                    player.play()
                else:
                    player.stop()
            except (ValueError, KeyError, TypeError) as exc:
                self._send(400, {"error": str(exc)})
                return
            self._send(200, player.status())

    return Handler


def main() -> None:
    directory = data_dir()
    options = load_options(directory)
    supervisor = Supervisor()
    player = Player(directory, supervisor, options)
    port = int(options.get("port", DEFAULT_PORT))
    ip = supervisor.lan_address() if supervisor.available else guess_lan_address()
    player.hub_url = f"http://{ip}:{port}" if ip else None

    api_base = {"url": None}

    def core_api() -> str:
        if api_base["url"] is None:
            api_base["url"] = supervisor.core_api_base() if supervisor.available else os.environ.get(
                "GLOWFORM_HA_API", "http://127.0.0.1:8123/api/")
        return api_base["url"]

    tokens = TokenChecker(ha_token_check(core_api))
    srv = ThreadingHTTPServer(("0.0.0.0", port), make_handler(player, tokens))
    log(f"Glowform hub {VERSION} listening on {player.hub_url or f'port {port}'}")
    if not supervisor.available:
        log("No Supervisor token: can't publish sensor.glowform_hub or drive Home Assistant lamps.")
    player.resume_if_needed()
    player.publish_status()

    def heartbeat() -> None:
        # States set through the API vanish when Home Assistant restarts, so keep re-publishing.
        while True:
            time.sleep(60)
            player.publish_status()

    threading.Thread(target=heartbeat, daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        player.stop()
        srv.server_close()


if __name__ == "__main__":
    main()
