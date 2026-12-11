"""The Glowform hub inside Home Assistant: saved shows, the player, and what entities and the panel see."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
from typing import Any

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import LAMP_UPDATES_PER_SECOND, SIGNAL_UPDATE, VERSION
from .engine import HttpStatusError, Player, build_lights
from .library import ShowLibrary, display_name

_LOGGER = logging.getLogger(__name__)


class _UDP(asyncio.DatagramProtocol):
    pass


class HassBackend:
    """What the engine needs from the outside world, done through Home Assistant."""

    def __init__(self, hass: HomeAssistant):
        self.hass = hass
        self.session = async_get_clientsession(hass)
        self.transport: asyncio.DatagramTransport | None = None

    async def ensure_open(self) -> None:
        """Opens the UDP socket the first time a show with strands plays."""
        if self.transport is not None:
            return
        loop = asyncio.get_running_loop()
        self.transport, _ = await loop.create_datagram_endpoint(_UDP, family=socket.AF_INET)

    def close(self) -> None:
        if self.transport is not None:
            self.transport.close()
            self.transport = None

    async def http_json(self, url: str, payload: Any = None, token: str | None = None) -> Any:
        headers = {"X-Auth-Token": token} if token else {}
        timeout = aiohttp.ClientTimeout(total=3)
        method = "POST" if payload is not None else "GET"
        async with self.session.request(method, url, json=payload, headers=headers, timeout=timeout) as resp:
            if resp.status >= 400:
                raise HttpStatusError(resp.status)
            text = await resp.text()
        return json.loads(text or "{}")

    async def resolve(self, host: str) -> str:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, family=socket.AF_INET)
        return infos[0][4][0]

    def send_udp(self, ip: str, port: int, packets: list[bytes]) -> None:
        if self.transport is None:
            raise OSError("not open")
        for packet in packets:
            self.transport.sendto(packet, (ip, port))

    async def call_light(self, service: str, body: dict[str, Any]) -> None:
        await self.hass.services.async_call("light", service, body, blocking=False)


class GlowformHub:
    def __init__(self, hass: HomeAssistant, library: ShowLibrary):
        self.hass = hass
        self.library = library
        self.backend = HassBackend(hass)
        self.player = Player(self.backend, LAMP_UPDATES_PER_SECOND)
        self.shows: list[dict[str, Any]] = []
        self.current: str | None = None

    async def async_start(self) -> None:
        await self.hass.async_add_executor_job(self.library.ensure)
        self.shows = await self.hass.async_add_executor_job(self.library.list)
        state = await self.hass.async_add_executor_job(self.library.load_state)
        self.current = state.get("current") if any(s["id"] == state.get("current") for s in self.shows) else None
        if self.current is None and self.shows:
            self.current = self.shows[0]["id"]
        if state.get("playing") and self.current:
            try:
                await self.play(self.current)
                _LOGGER.info("Resumed %s", self.current)
            except Exception as exc:  # a light gone, a bad file: start idle rather than fail setup
                _LOGGER.warning("Couldn't resume the last show: %s", exc)

    async def async_stop(self) -> None:
        """Home Assistant is stopping or the integration unloads: hand the lights back, remember playing."""
        await self.player.stop()
        self.backend.close()

    # ------------------------------------------------------------------ actions

    async def save_show(self, show: dict[str, Any], play: bool = True) -> str:
        build_lights(show)  # check before storing
        sid = await self.hass.async_add_executor_job(self.library.save, show, self.current)
        self.shows = await self.hass.async_add_executor_job(self.library.list)
        self.current = sid
        if play:
            await self.play(sid)
        else:
            await self._save_state()
            self._notify()
        return sid

    async def play(self, sid: str | None = None) -> None:
        sid = sid or self.current
        if not sid:
            raise ValueError("No show saved yet. Save an effect from a room in the Glowform app.")
        show = await self.hass.async_add_executor_job(self.library.load, sid)
        if show is None:
            raise ValueError("That show isn't saved here any more.")
        if any(l.get("kind") in ("twinkly", "wled", "pixel") for l in show.get("lights") or []):
            await self.backend.ensure_open()
        await self.player.play(show)
        self.current = sid
        await self._save_state()
        self._notify()

    async def stop(self) -> None:
        await self.player.stop()
        await self._save_state()
        self._notify()

    async def delete(self, sid: str) -> None:
        if sid == self.current and self.player.playing:
            await self.player.stop()
        await self.hass.async_add_executor_job(self.library.delete, sid)
        self.shows = await self.hass.async_add_executor_job(self.library.list)
        if sid == self.current:
            self.current = self.shows[0]["id"] if self.shows else None
        await self._save_state()
        self._notify()

    async def _save_state(self) -> None:
        await self.hass.async_add_executor_job(self.library.save_state, self.current, self.player.playing)

    def _notify(self) -> None:
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)

    # ------------------------------------------------------------------ status

    def current_meta(self) -> dict[str, Any] | None:
        return next((s for s in self.shows if s["id"] == self.current), None)

    def status(self) -> dict[str, Any]:
        meta = self.current_meta() or {}
        lights = self.player.light_status()
        if not self.player.lights:
            lights = [{"name": n, "kind": None, "ok": None, "problem": None} for n in meta.get("lights") or []]
        return {
            "version": VERSION,
            "playing": self.player.playing,
            "current": self.current,
            "show": meta.get("name"),
            "title": display_name(meta) if meta else None,
            "effect": meta.get("effect"),
            "room": meta.get("room"),
            "lights": lights,
            "shows": self.shows,
        }
