"""Plays the per-light loops the Glowform app bakes, from one clock, on Twinkly, WLED and Home Assistant lamps.

Nothing in here imports Home Assistant: everything it needs from outside (HTTP to the lights, sending UDP,
calling light services) goes through a `Backend`, so the engine can be tested on its own.
"""

from __future__ import annotations

import asyncio
import base64
import os
import struct
from typing import Any, Protocol


class HttpStatusError(Exception):
    """A light answered with an HTTP error."""

    def __init__(self, status: int):
        super().__init__(f"HTTP {status}")
        self.status = status


class Backend(Protocol):
    async def http_json(self, url: str, payload: Any = None, token: str | None = None) -> Any: ...
    async def resolve(self, host: str) -> str: ...
    def send_udp(self, ip: str, port: int, packets: list[bytes]) -> None: ...
    async def call_light(self, service: str, body: dict[str, Any]) -> None: ...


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


def is_ipv4(host: str) -> bool:
    parts = host.split(".")
    return len(parts) == 4 and all(p.isdigit() and 0 <= int(p) <= 255 for p in parts)


# ---------------------------------------------------------------------------
# Lights
# ---------------------------------------------------------------------------

class Light:
    kind = ""

    def __init__(self, spec: dict[str, Any], frames: int):
        self.name = str(spec.get("name") or spec.get("host") or spec.get("entity_id") or "Light")
        self.frames = frames
        self.error: str | None = None

    async def start(self, backend: Backend) -> None:
        """Begin any upkeep the light needs while a show plays."""

    async def stop(self, backend: Backend) -> None:
        """Hand the light back."""

    def status(self) -> dict[str, Any]:
        return {"name": self.name, "kind": self.kind, "ok": self.error is None, "problem": self.error}


class StrandLight(Light):
    """A Twinkly set or WLED strip: one frame of raw LED bytes per tick."""

    port = 0

    def __init__(self, spec: dict[str, Any], frames: int, bytes_per_led: int):
        super().__init__(spec, frames)
        # "host" or "host:http_port"; real-time frames always go to the light's own UDP port.
        self.http_host = str(spec["host"]).strip()
        if not self.http_host or any(c in self.http_host for c in "/ @"):
            raise ValueError(f"{self.name}: bad host")
        self.host = self.http_host.split(":")[0]
        self.ip: str | None = self.host if is_ipv4(self.host) else None
        self.led_count = int(spec["led_count"])
        self.bpl = bytes_per_led
        self.frame_size = self.led_count * self.bpl
        self.data = base64.b64decode(spec["data"])
        if self.led_count <= 0 or len(self.data) != self.frame_size * frames:
            raise ValueError(f"{self.name}: expected {self.frame_size * frames} bytes, got {len(self.data)}")
        self.task: asyncio.Task | None = None

    async def resolve(self, backend: Backend) -> None:
        if self.ip is None:
            self.ip = await backend.resolve(self.host)

    def frame(self, index: int) -> bytes:
        o = (index % self.frames) * self.frame_size
        return self.data[o:o + self.frame_size]

    def packets(self, index: int) -> list[bytes] | None:
        raise NotImplementedError

    async def _cancel_task(self) -> None:
        if self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except (asyncio.CancelledError, Exception):
                pass
            self.task = None


class TwinklyLight(StrandLight):
    kind = "twinkly"
    port = 7777
    keepalive_seconds = 3.0

    def __init__(self, spec: dict[str, Any], frames: int):
        super().__init__(spec, frames, int(spec.get("bytes_per_led", 3)))
        self.token_text: str | None = None
        self.token: bytes | None = None
        self.restore_mode = "movie"
        self.first_check = True
        self.base = f"http://{self.http_host}/xled/v1"

    async def login(self, backend: Backend) -> None:
        challenge = base64.b64encode(os.urandom(32)).decode()
        reply = await backend.http_json(f"{self.base}/login", {"challenge": challenge})
        token = reply["authentication_token"]
        await backend.http_json(f"{self.base}/verify", {"challenge-response": reply.get("challenge-response", "")}, token)
        self.token_text = token
        self.token = base64.b64decode(token)

    async def ensure_realtime(self, backend: Backend) -> None:
        """Logs in when needed (Home Assistant's own Twinkly integration can replace the token) and puts the
        set back into real-time mode if anything switched it out."""
        if self.token_text is None:
            await self.login(backend)
        try:
            mode = (await backend.http_json(f"{self.base}/led/mode", token=self.token_text)).get("mode")
        except HttpStatusError as err:
            if err.status != 401:
                raise
            self.token_text = None
            self.token = None
            await self.login(backend)
            mode = (await backend.http_json(f"{self.base}/led/mode", token=self.token_text)).get("mode")
        if self.first_check:
            self.restore_mode = "movie" if mode in (None, "rt", "off") else str(mode)
            self.first_check = False
        if mode != "rt":
            await backend.http_json(f"{self.base}/led/mode", {"mode": "rt"}, self.token_text)

    async def start(self, backend: Backend) -> None:
        self.task = asyncio.create_task(self._keepalive(backend), name=f"glowform-twinkly-{self.host}")

    async def _keepalive(self, backend: Backend) -> None:
        while True:
            try:
                await self.resolve(backend)
                await self.ensure_realtime(backend)
                self.error = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # unreachable, rebooting, or a refused login
                self.error = f"Not reaching {self.name} ({exc.__class__.__name__})"
                self.token_text = None
                self.token = None
            await asyncio.sleep(self.keepalive_seconds)

    def packets(self, index: int) -> list[bytes] | None:
        token = self.token
        if token is None or len(token) != 8 or self.ip is None:
            return None
        return twinkly_v3_packets(token, self.frame(index))

    async def stop(self, backend: Backend) -> None:
        # Stop the upkeep first, so it can't switch real-time back on after the restore.
        await self._cancel_task()
        if self.token_text is None:
            return
        try:
            await backend.http_json(f"{self.base}/led/mode", {"mode": self.restore_mode}, self.token_text)
        except Exception:
            pass


class WLEDLight(StrandLight):
    kind = "wled"
    port = 4048
    check_seconds = 20.0

    def __init__(self, spec: dict[str, Any], frames: int):
        super().__init__(spec, frames, 3)
        self.base = f"http://{self.http_host}/json"

    async def start(self, backend: Backend) -> None:
        self.task = asyncio.create_task(self._check(backend), name=f"glowform-wled-{self.host}")

    async def _check(self, backend: Backend) -> None:
        first = True
        while True:
            try:
                await self.resolve(backend)
                if first:
                    await backend.http_json(f"{self.base}/state", {"on": True, "lor": 0})
                    first = False
                else:
                    await backend.http_json(f"{self.base}/info")
                self.error = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.error = f"Not reaching {self.name} ({exc.__class__.__name__})"
            await asyncio.sleep(self.check_seconds)

    def packets(self, index: int) -> list[bytes] | None:
        if self.ip is None:
            return None
        return ddp_packets(self.frame(index))

    async def stop(self, backend: Backend) -> None:
        await self._cancel_task()
        try:
            await backend.http_json(f"{self.base}/state", {"live": False})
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
    """Checks a show and makes its lights. Raises ValueError on anything malformed."""
    if not isinstance(show, dict):
        raise ValueError("expected a show object")
    frames = int(show["frames"])
    if not 1 <= frames <= 20000:
        raise ValueError("frames out of range")
    fps = float(show.get("fps", 20))
    if not 1 <= fps <= 60:
        raise ValueError("fps out of range")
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
    """Plays one show at a time. Strand frames and lamp colours come from the same clock."""

    def __init__(self, backend: Backend, lamp_hz: float = 1.0):
        self.backend = backend
        self.lamp_hz = max(0.2, min(4.0, lamp_hz))
        self.show: dict[str, Any] | None = None
        self.lights: list[Light] = []
        self.tasks: list[asyncio.Task] = []
        self.lock = asyncio.Lock()

    @property
    def playing(self) -> bool:
        return bool(self.tasks)

    async def play(self, show: dict[str, Any]) -> None:
        lights = build_lights(show)  # check before stopping what's playing
        async with self.lock:
            await self._stop_locked()
            self.show = show
            self.lights = lights
            fps = float(show.get("fps", 20))
            for light in lights:
                await light.start(self.backend)
            loop = asyncio.get_running_loop()
            t0 = loop.time()
            strands = [l for l in lights if isinstance(l, StrandLight)]
            lamps = [l for l in lights if isinstance(l, LampLight)]
            if strands:
                self.tasks.append(asyncio.create_task(self._strand_loop(strands, fps, t0), name="glowform-strands"))
            if lamps:
                self.tasks.append(asyncio.create_task(self._lamp_loop(lamps, fps, t0), name="glowform-lamps"))

    async def stop(self) -> None:
        async with self.lock:
            await self._stop_locked()

    async def _stop_locked(self) -> None:
        for task in self.tasks:
            task.cancel()
        for task in self.tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self.tasks = []
        for light in self.lights:
            try:
                await light.stop(self.backend)
            except Exception:
                pass
        self.lights = []

    async def _strand_loop(self, strands: list[StrandLight], fps: float, t0: float) -> None:
        loop = asyncio.get_running_loop()
        dt = 1.0 / fps
        index = 0
        while True:
            for strand in strands:
                packets = strand.packets(index)
                if packets and strand.ip:
                    try:
                        self.backend.send_udp(strand.ip, strand.port, packets)
                    except OSError as exc:
                        strand.error = f"Not reaching {strand.name} ({exc.__class__.__name__})"
            # Stay on the wall clock: a slow tick skips ahead instead of drifting out of step.
            index = int((loop.time() - t0) / dt) + 1
            await asyncio.sleep(max(0.0, t0 + index * dt - loop.time()))

    async def _lamp_loop(self, lamps: list[LampLight], fps: float, t0: float) -> None:
        loop = asyncio.get_running_loop()
        transition = round(1.0 / self.lamp_hz, 2)
        while True:
            # Sample half a fade ahead, so each fade is centred on the moment it belongs to.
            index = int((loop.time() - t0 + transition / 2) * fps)
            for lamp in lamps:
                call = lamp.service_call(index, transition)
                if call is None:
                    continue
                try:
                    await self.backend.call_light(*call)
                    lamp.error = None
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    lamp.error = f"Home Assistant refused {lamp.entity_id} ({exc.__class__.__name__})"
                    lamp.last_sent = None
            await asyncio.sleep(1.0 / self.lamp_hz)

    def light_status(self) -> list[dict[str, Any]]:
        if self.lights:
            return [l.status() for l in self.lights]
        show = self.show or {}
        return [{"name": s.get("name"), "kind": s.get("kind"), "ok": None, "problem": None}
                for s in show.get("lights") or []]
