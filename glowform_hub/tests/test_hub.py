"""Tests for the Glowform hub. Run with: python3 -m pytest ha-addon/glowform_hub/tests -q"""

import base64
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hub  # noqa: E402


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeTwinkly:
    """Speaks enough of /xled/v1 to log in, read and set the mode. `revoke()` mimics another app
    (such as Home Assistant's Twinkly integration) logging in and replacing our token."""

    def __init__(self):
        self.mode = "movie"
        self.tokens = set()
        self.logins = 0
        self.mode_sets = []
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, code, obj):
                raw = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _authed(self):
                return self.headers.get("X-Auth-Token") in fake.tokens

            def do_POST(self):
                n = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(n) or b"{}")
                if self.path == "/xled/v1/login":
                    fake.logins += 1
                    tok = base64.b64encode(bytes([fake.logins] * 8)).decode()
                    fake.tokens = {tok}  # one token at a time
                    self._json(200, {"authentication_token": tok, "challenge-response": "x", "code": 1000})
                elif self.path == "/xled/v1/verify":
                    self._json(200 if self._authed() else 401, {"code": 1000})
                elif self.path == "/xled/v1/led/mode":
                    if not self._authed():
                        return self._json(401, {})
                    fake.mode = body["mode"]
                    fake.mode_sets.append(body["mode"])
                    self._json(200, {"code": 1000})
                else:
                    self._json(404, {})

            def do_GET(self):
                if self.path == "/xled/v1/led/mode":
                    if not self._authed():
                        return self._json(401, {})
                    self._json(200, {"mode": fake.mode, "code": 1000})
                else:
                    self._json(404, {})

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.host = f"127.0.0.1:{self.srv.server_address[1]}"

    def revoke(self):
        self.tokens = set()

    def close(self):
        self.srv.shutdown()


class FakeWLED:
    def __init__(self):
        self.states = []
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length", "0"))
                fake.states.append(json.loads(self.rfile.read(n)))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            do_GET = do_POST

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.host = f"127.0.0.1:{self.srv.server_address[1]}"

    def close(self):
        self.srv.shutdown()


class FakeSupervisor(hub.Supervisor):
    def __init__(self):
        super().__init__(token="sup")
        self.calls = []
        self.states = {}

    def call_light(self, service, body):
        self.calls.append((service, body))

    def set_state(self, entity_id, state, attributes):
        self.states[entity_id] = (state, attributes)


class RecordingSender:
    def __init__(self):
        self.sent = []
        self.lock = threading.Lock()

    def send(self, ip, port, packets):
        with self.lock:
            self.sent.append((ip, port, packets))


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def strand_frames(frames: int, leds: int, bpl: int) -> bytes:
    # Frame k lights every LED at level k, so tests can tell which frame went out.
    return b"".join(bytes([k]) * (leds * bpl) for k in range(frames))


def wait_for(cond, timeout=4.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_wire_formats_match_the_app():
    ddp = hub.ddp_packets(bytes(3000))
    assert len(ddp) == 3
    assert [p[0] for p in ddp] == [0x40, 0x40, 0x41]  # push on the last packet only
    assert ddp[0][2:4] == bytes([0x01, 0x01])  # RGB 8-bit, output 1, as WLEDClient sends
    assert int.from_bytes(ddp[1][4:8], "big") == 1440
    assert sum(len(p) - 10 for p in ddp) == 3000

    v3 = hub.twinkly_v3_packets(bytes(range(8)), bytes(1200))
    assert [len(p) for p in v3] == [12 + 900, 12 + 300]
    assert v3[1][:12] == bytes([0x03]) + bytes(range(8)) + bytes([0, 0, 1])


def test_show_validation_rejects_wrong_sizes(tmp_path):
    player = hub.Player(tmp_path, FakeSupervisor(), {}, RecordingSender())
    good = {"name": "Aurora", "fps": 20, "frames": 2,
            "lights": [{"kind": "wled", "name": "Strip", "host": "10.0.0.2", "led_count": 4, "data": b64(bytes(24))}]}
    player.load_show(good)
    bad = json.loads(json.dumps(good))
    bad["lights"][0]["data"] = b64(bytes(23))
    with pytest.raises(ValueError):
        player.load_show(bad)
    with pytest.raises(ValueError):
        player.load_show({**good, "lights": [{"kind": "ha_light", "entity_id": "switch.x", "data": b64(bytes(8))}]})
    with pytest.raises(ValueError):
        player.load_show({**good, "lights": [{**good["lights"][0], "host": "evil.com/x"}]})
    assert player.show["name"] == "Aurora"  # a bad upload never replaces a good one


def test_plays_twinkly_and_wled_in_step_and_restores_on_stop(tmp_path):
    tw, wl = FakeTwinkly(), FakeWLED()
    sup, sender = FakeSupervisor(), RecordingSender()
    try:
        player = hub.Player(tmp_path, sup, {}, sender)
        frames = 10
        player.load_show({
            "name": "Aurora", "room": "Living room", "fps": 20, "frames": frames,
            "lights": [
                {"kind": "twinkly", "name": "Tree", "host": tw.host, "led_count": 400, "bytes_per_led": 3,
                 "data": b64(strand_frames(frames, 400, 3))},
                {"kind": "wled", "name": "Window", "host": wl.host, "led_count": 150,
                 "data": b64(strand_frames(frames, 150, 3))},
            ],
        })
        player.play()
        assert wait_for(lambda: tw.mode == "rt")
        assert wait_for(lambda: any(port == 7777 for _, port, _ in sender.sent))
        assert wl.states[0] == {"on": True, "lor": 0}
        assert sup.states["sensor.glowform_hub"][0] == "playing"
        assert sup.states["sensor.glowform_hub"][1]["show"] == "Aurora"

        # Each tick sends the same frame to both lights.
        time.sleep(0.4)
        with sender.lock:
            sent = list(sender.sent)
        tw_frames = [p[0][12] for h, port, p in sent if port == 7777]
        wl_frames = [p[0][10] for h, port, p in sent if port == 4048]
        assert len(tw_frames) >= 5 and len(set(tw_frames)) > 1
        common = min(len(tw_frames), len(wl_frames))
        assert tw_frames[-common:] == wl_frames[-common:] or tw_frames[:common] == wl_frames[:common]
        twinkly_packets = next(p for h, port, p in sent if port == 7777)
        assert len(twinkly_packets) == 2 and sum(len(x) - 12 for x in twinkly_packets) == 1200

        player.stop()
        assert tw.mode == "movie"  # handed back to what it was playing
        assert wl.states[-1] == {"live": False}
        assert sup.states["sensor.glowform_hub"][0] == "idle"
    finally:
        tw.close()
        wl.close()


def test_twinkly_logs_back_in_when_its_token_is_replaced(tmp_path):
    tw = FakeTwinkly()
    try:
        light = hub.TwinklyLight({"name": "Tree", "host": tw.host, "led_count": 2, "data": b64(bytes(6))}, 1)
        light.ensure_realtime()
        assert tw.mode == "rt" and tw.logins == 1
        tw.revoke()  # another app logged in
        tw.mode = "movie"  # ...and switched the show
        light.ensure_realtime()
        assert tw.logins == 2 and tw.mode == "rt"
        assert light.packets(0)[0][1:9] == bytes([2] * 8)  # frames now carry the new token
        assert light.restore_mode == "movie"
    finally:
        tw.close()


def test_lamps_follow_through_home_assistant_with_a_cap(tmp_path):
    lamp = hub.LampLight({"name": "Lamp", "entity_id": "light.sofa", "supports_color": True,
                          "data": b64(bytes([255, 100, 0, 200, 255, 101, 0, 201, 0, 0, 0, 0]))}, 3)
    assert lamp.service_call(0, 1.0) == ("turn_on", {"entity_id": "light.sofa", "brightness": 200,
                                                     "transition": 1.0, "rgb_color": [255, 100, 0]})
    assert lamp.service_call(1, 1.0) is None  # too small a change to bother the bulb
    assert lamp.service_call(2, 1.0) == ("turn_off", {"entity_id": "light.sofa", "transition": 1.0})
    assert lamp.service_call(2, 1.0) is None

    white = hub.LampLight({"name": "Hall", "entity_id": "light.hall", "supports_color": False,
                           "data": b64(bytes([10, 20, 30, 90]))}, 1)
    assert "rgb_color" not in white.service_call(0, 1.0)[1]


def test_resumes_after_restart(tmp_path):
    sup, sender = FakeSupervisor(), RecordingSender()
    wl = FakeWLED()
    try:
        show = {"name": "Snow", "fps": 10, "frames": 1,
                "lights": [{"kind": "wled", "name": "Strip", "host": wl.host, "led_count": 2, "data": b64(bytes(6))}]}
        first = hub.Player(tmp_path, sup, {}, sender)
        first.load_show(show)
        first.play()
        first._stop_locked()  # the add-on is killed without a clean stop

        second = hub.Player(tmp_path, sup, {}, sender)
        second.resume_if_needed()
        assert second.playing and second.status()["show"] == "Snow"
        second.stop()
        third = hub.Player(tmp_path, sup, {}, sender)
        third.resume_if_needed()
        assert not third.playing
    finally:
        wl.close()


def test_an_unresolvable_light_never_stalls_the_others(tmp_path, monkeypatch):
    calls = []

    def slow_lookup(host):
        calls.append(host)
        time.sleep(0.5)
        raise OSError("no such host")

    monkeypatch.setattr(hub.socket, "gethostbyname", slow_lookup)
    sender = RecordingSender()
    player = hub.Player(tmp_path, FakeSupervisor(), {}, sender)
    player.load_show({"name": "Snow", "fps": 20, "frames": 4, "lights": [
        {"kind": "wled", "name": "Good", "host": "127.0.0.1:9", "led_count": 2, "data": b64(bytes(24))},
        {"kind": "wled", "name": "Missing", "host": "wled-window.local", "led_count": 2, "data": b64(bytes(24))},
    ]})
    player.play()
    time.sleep(0.6)
    good = [s for s in sender.sent if s[0] == "127.0.0.1"]
    player.stop()
    assert len(good) >= 8  # ~20 fps despite the other light's lookups
    assert all(s[0] == "127.0.0.1" for s in sender.sent)


def test_http_api_needs_the_hub_key(tmp_path):
    sup, sender = FakeSupervisor(), RecordingSender()
    player = hub.Player(tmp_path, sup, {}, sender)
    key = hub.load_hub_key(tmp_path)
    assert hub.load_hub_key(tmp_path) == key and len(key) >= 32  # stable across restarts
    player.hub_key = key
    player.publish_status()
    assert sup.states["sensor.glowform_hub"][1]["hub_key"] == key  # how the app gets it

    srv = ThreadingHTTPServer(("127.0.0.1", 0), hub.make_handler(player, key))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def call(path, body=None, token=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(base + path, data=json.dumps(body).encode() if body is not None else None,
                                     headers=headers, method="POST" if body is not None else "GET")
        try:
            with urllib.request.urlopen(req, timeout=3) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    try:
        assert call("/api/health")[1]["app"] == "glowform-hub"  # discovery needs no key
        assert call("/api/status")[0] == 401  # not even from this machine
        assert call("/api/stop", {})[0] == 401
        assert call("/api/stop", {}, token="wrong")[0] == 401
        status, body = call("/api/stop", {}, token=key)
        assert status == 200 and body["playing"] is False
        assert call("/api/play", {}, token=key)[0] == 400  # nothing uploaded yet
    finally:
        srv.shutdown()


def test_status_names_the_show_that_is_actually_playing(tmp_path):
    wl = FakeWLED()
    try:
        player = hub.Player(tmp_path, FakeSupervisor(), {}, RecordingSender())
        light = {"kind": "wled", "name": "Strip", "host": wl.host, "led_count": 1, "data": b64(bytes(3))}
        player.load_show({"name": "A", "fps": 10, "frames": 1, "lights": [light]})
        player.play()
        player.load_show({"name": "B", "fps": 10, "frames": 1, "lights": [light]})
        assert player.status()["show"] == "A"
        player.stop()
        assert player.status()["show"] == "B"
    finally:
        wl.close()
