"""The engine on its own: wire formats, checks, Twinkly upkeep and hand-back, lamps, one clock."""

import asyncio
import base64

import pytest

from custom_components.glowform.engine import (
    HttpStatusError,
    LampLight,
    Player,
    build_lights,
    ddp_packets,
    twinkly_v3_packets,
)


class FakeBackend:
    """A Twinkly at 10.0.0.5 (one login token at a time), a WLED at 10.0.0.6, and Home Assistant lamps."""

    def __init__(self):
        self.mode = "movie"
        self.token = None
        self.logins = 0
        self.http = []
        self.udp = []
        self.lamp_calls = []

    def revoke(self):
        self.token = None

    async def http_json(self, url, payload=None, token=None):
        self.http.append((url, payload))
        if "/xled/v1/login" in url:
            self.logins += 1
            self.token = base64.b64encode(bytes([self.logins] * 8)).decode()
            return {"authentication_token": self.token, "challenge-response": "x"}
        if "/xled/v1/" in url:
            if token != self.token:
                raise HttpStatusError(401)
            if url.endswith("/verify"):
                return {}
            if url.endswith("/led/mode"):
                if payload is None:
                    return {"mode": self.mode}
                self.mode = payload["mode"]
                return {}
        return {}

    async def resolve(self, host):
        return "10.0.0.9"

    def send_udp(self, ip, port, packets):
        self.udp.append((ip, port, len(packets)))

    async def call_light(self, service, body):
        self.lamp_calls.append((service, body))


def show(frames=4, lamp=True):
    lights = [
        {"kind": "twinkly", "name": "Tree", "host": "10.0.0.5", "led_count": 2, "bytes_per_led": 3,
         "data": base64.b64encode(bytes(range(6 * frames))).decode()},
        {"kind": "wled", "name": "Garland", "host": "10.0.0.6", "led_count": 2,
         "data": base64.b64encode(bytes(6 * frames)).decode()},
    ]
    if lamp:
        colours = b"".join(bytes([255, 0, 0, 200]) if i % 2 == 0 else bytes([0, 0, 255, 200]) for i in range(frames))
        lights.append({"kind": "ha_light", "name": "Lamp", "entity_id": "light.lamp", "data": base64.b64encode(colours).decode()})
    return {"name": "Rainbow · Living Room", "room": "Living Room", "effect": "Rainbow", "fps": 20, "frames": frames, "lights": lights}


def test_wire_formats():
    rgb = bytes(range(256)) * 12  # 3072 bytes → 3 DDP packets
    packets = ddp_packets(rgb)
    assert len(packets) == 3
    assert packets[0][0] == 0x40 and packets[-1][0] == 0x41
    assert b"".join(p[10:] for p in packets) == rgb
    tw = twinkly_v3_packets(b"ABCDEFGH", bytes(2000))
    assert len(tw) == 3 and tw[0][:9] == b"\x03ABCDEFGH" and tw[2][11] == 2


def test_bad_shows_are_refused():
    with pytest.raises(ValueError):
        build_lights({"frames": 4, "fps": 20, "lights": []})
    bad = show()
    bad["lights"][0]["data"] = base64.b64encode(b"short").decode()
    with pytest.raises(ValueError):
        build_lights(bad)
    with pytest.raises(ValueError):
        build_lights({**show(), "fps": 500})
    with pytest.raises(ValueError):
        build_lights({**show(), "lights": [{"kind": "ha_light", "entity_id": "switch.x", "data": ""}]})


def test_lamp_skips_tiny_changes_and_turns_off():
    lamp = LampLight({"entity_id": "light.a", "data": base64.b64encode(bytes([200, 0, 0, 200, 205, 0, 0, 205, 0, 0, 0, 0])).decode()}, 3)
    assert lamp.service_call(0, 1.0)[0] == "turn_on"
    assert lamp.service_call(1, 1.0) is None  # too small to see
    service, body = lamp.service_call(2, 1.0)
    assert service == "turn_off" and body["entity_id"] == "light.a"


async def test_plays_in_step_and_hands_back():
    backend = FakeBackend()
    player = Player(backend, lamp_hz=4.0)
    await player.play(show())
    await asyncio.sleep(0.5)
    assert player.playing
    assert backend.mode == "rt"
    twinkly = [u for u in backend.udp if u[1] == 7777]
    wled = [u for u in backend.udp if u[1] == 4048]
    assert len(twinkly) >= 5 and len(wled) >= 5
    assert backend.lamp_calls and backend.lamp_calls[0][0] == "turn_on"
    await player.stop()
    assert not player.playing
    assert backend.mode == "movie"  # put back how it was
    assert ("http://10.0.0.6/json/state", {"live": False}) in backend.http


async def test_twinkly_logs_in_again_when_another_app_takes_the_token():
    backend = FakeBackend()
    player = Player(backend)
    tree = show(lamp=False)
    tree["lights"] = tree["lights"][:1]
    await player.play(tree)
    await asyncio.sleep(0.1)
    assert backend.logins == 1
    backend.revoke()
    backend.mode = "movie"
    player.lights[0].keepalive_seconds = 0.05
    await asyncio.sleep(3.2)  # first keepalive waits the full 3 s
    assert backend.logins >= 2 and backend.mode == "rt"
    assert player.lights[0].error is None
    await player.stop()


async def test_unreachable_light_does_not_stop_the_others():
    backend = FakeBackend()

    async def no_dns(host):
        raise OSError("no such host")

    backend.resolve = no_dns
    s = show(lamp=False)
    s["lights"][0]["host"] = "tree.local"
    player = Player(backend)
    await player.play(s)
    await asyncio.sleep(0.4)
    assert any(u[1] == 4048 for u in backend.udp)
    assert not any(u[1] == 7777 for u in backend.udp)
    assert "Not reaching Tree" in (player.lights[0].error or "")
    await player.stop()
