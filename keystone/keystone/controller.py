"""Keystone site controller: relay + border control (WAN up) and site trunking (WAN down).

Northbound, the active controller is the site's edge device on the KeyUp servers (the same protocol an
edge uses). Southbound it serves the site's channel units (Pis) with that protocol too, so a unit cannot
tell a Keystone from a KeyUp server:

  WAN up    the unit's floor requests, voice and status go to the KeyUp servers through the controller,
            and calls from the network are handed to the units whose channels they need. Border control:
            the units never reach the WAN (one tunnel per controller), every message and frame is
            checked (authenticated unit, known call, own channel, frame rate), a cap on concurrent WAN
            calls, DSCP marking (EF voice, CS3 signalling).
  WAN down  the controller runs the site itself: floor control, hang time, priority / emergency
            preemption and talkgroup permissions for every channel of the site (all units), with a call
            log that is uploaded when the WAN returns. Units announce SITE TRUNKING to the radios.

Only the active controller of the pair does any of this (ha.py); the standby sends units to the active.
If both controllers are gone, each unit falls back to its own site trunking.
"""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
import socket
import time
from dataclasses import dataclass, field

import httpx
import websockets

from lmrcommon.modes import MODE_CODEC, PACKET_INTERFACES, Codec, SystemMode
from lmrcommon.protocol import (FrameType, Flags, Msg, VoiceFrame, make_keepalive, parse_keepalive,
                                verify_keepalive)

from . import __version__
from .ha import HaState

log = logging.getLogger("keystone")
LOCAL_CALL_BASE = 0x7F000000          # call ids the controller makes while site trunking
EMERGENCY_PRIORITY = 100


@dataclass
class Unit:
    """A channel unit (Pi) connected to this controller."""
    name: str
    ws: object
    num: int
    voice_key: str = field(default_factory=lambda: secrets.token_hex(16))
    voice_addr: tuple | None = None
    telemetry: dict = field(default_factory=dict)
    last_heartbeat: float = field(default_factory=time.time)
    frames: dict = field(default_factory=dict)        # call_id -> (window start, count)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def send(self, msg: dict) -> None:
        async with self.lock:
            await self.ws.send_text(json.dumps(msg))


@dataclass
class LocalCall:
    call_id: int
    tg: int
    src: int
    unit: str
    channel: int
    codec: Codec
    priority: int
    emergency: bool
    hang_ms: int
    dests: dict = field(default_factory=dict)           # unit name -> [channel ids]
    started: float = field(default_factory=time.time)
    last_voice: float = field(default_factory=time.time)
    state: str = "active"
    hang_until: float = 0.0
    frames: int = 0


class Keystone:
    def __init__(self, cfg: dict, state):
        self.cfg, self.state = cfg, state
        self.name = cfg["name"]
        self.ha = HaState(self.name, int(cfg["priority"]), bool(cfg["preempt"]), float(cfg["preempt_after_s"]))
        self.units: dict[str, Unit] = {}
        self._unit_nums = 0
        self.config: dict = state.get("site_config") or {}     # last CONFIG from the KeyUp servers
        self.site_id = int(state.get("site_id", 0) or self.config.get("site", {}).get("id", 0) or 0)
        # northbound
        self.north_ws = None
        self.north_connected = False
        self.north_last_ok = 0.0
        self.north_voice: tuple | None = None
        self.north_voice_key = ""
        self.servers: list[dict] = state.get("servers") or []
        self.uplink_probe_ok = False
        self.north_task: asyncio.Task | None = None
        self.redirect_to = None
        # calls
        self.net_calls: dict[int, set[str]] = {}       # network call -> units that carry it
        self.out_calls: dict[int, str] = {}            # call granted to a unit -> unit name
        self.pending: dict[tuple[str, int], float] = {}   # (unit, channel) floor request awaiting the servers
        self.local_calls: dict[int, LocalCall] = {}
        self.tg_local: dict[int, int] = {}
        self._local_ids = 0
        self.mode = "wide_area"
        self.mode_since = time.time()
        self.pending_logs: list[dict] = state.get("pending_logs") or []
        self.transport_lan: asyncio.DatagramTransport | None = None
        self.transport_wan: asyncio.DatagramTransport | None = None
        self.stats = {"frames_up": 0, "frames_down": 0, "frames_local": 0, "frames_dropped": 0,
                      "calls_relayed": 0, "calls_local": 0, "denied_capacity": 0, "denied_unauthorised": 0,
                      "role_changes": 0}
        self.started = time.time()

    # ================================================================ helpers
    @property
    def active(self) -> bool:
        return self.ha.role == "active"

    def channels(self) -> dict[int, dict]:
        return {c["id"]: c for c in self.config.get("channels", [])}

    def unit_of(self, channel_id: int) -> str | None:
        c = self.channels().get(channel_id)
        return (c or {}).get("unit") or None

    def unit_channels(self, unit: str) -> list[dict]:
        return [c for c in self.config.get("channels", []) if (c.get("unit") or "") == unit]

    def setting(self, key: str, default):
        return (self.config.get("settings") or {}).get(key, default)

    def _dscp(self, sock_or_transport, dscp: int) -> None:
        if not dscp:
            return
        try:
            sock = sock_or_transport.get_extra_info("socket") if hasattr(sock_or_transport, "get_extra_info") \
                else sock_or_transport
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, dscp << 2)
        except Exception:
            pass

    # ================================================================ southbound: units
    def unit_config(self, unit: str) -> dict:
        """The site configuration a unit gets: only its own channels."""
        cfg = dict(self.config)
        cfg["channels"] = self.unit_channels(unit)
        cfg["type"] = Msg.CONFIG
        return cfg

    async def unit_hello(self, ws, hello: dict) -> Unit | None:
        name = str(hello.get("unit") or "")[:64]
        if not name or not secrets.compare_digest(str(hello.get("lan_secret", "")), self.cfg["lan_secret"]):
            self.stats["denied_unauthorised"] += 1
            await ws.send_text(json.dumps({"type": "error", "error": "authentication failed"}))
            return None
        if not self.active:
            await ws.send_text(json.dumps({"type": "redirect", "server": {"index": 0, "name": self.ha.peer_name()},
                                           "keystone": self.name, "reason": "standby"}))
            return None
        old = self.units.get(name)
        if old is not None:
            try:
                await old.ws.close()
            except Exception:
                pass
        self._unit_nums += 1
        u = Unit(name, ws, self._unit_nums)
        self.units[name] = u
        await u.send({"type": Msg.HELLO_ACK, "site_id": self.site_id, "device_id": u.num, "voice_key": u.voice_key,
                      "voice_port": int(self.cfg["lan"]["voice_port"]), "server_time": time.time(),
                      "keystone": self.name})
        if self.config:
            await u.send(self.unit_config(name))
        await u.send({"type": "site_mode", "mode": self.mode})
        log.info("unit %s connected (%d channels)", name, len(self.unit_channels(name)))
        return u

    async def unit_gone(self, u: Unit) -> None:
        if self.units.get(u.name) is not u:
            return
        del self.units[u.name]
        for cid, call in list(self.local_calls.items()):
            if call.unit == u.name:
                await self.local_end(cid, "source_lost")
        for cid, name in list(self.out_calls.items()):
            if name == u.name:
                self.out_calls.pop(cid, None)
                await self.north_send({"type": Msg.CALL_END, "call_id": cid})
        log.info("unit %s disconnected", u.name)

    async def unit_message(self, u: Unit, m: dict) -> None:
        t = m.get("type")
        if t == Msg.HEARTBEAT:
            u.last_heartbeat = time.time()
            u.telemetry = m.get("telemetry") or {}
            await u.send({"type": Msg.HEARTBEAT_ACK, "ts": time.time()})
        elif t == Msg.CALL_REQUEST:
            await self.floor_request(u, m)
        elif t == Msg.CALL_END:
            cid = int(m.get("call_id") or 0)
            if cid in self.local_calls:
                await self.local_source_ended(cid, u.name)
            elif self.out_calls.get(cid) == u.name:
                await self.north_send(m)
        elif t in (Msg.AFFILIATE, Msg.CALL_LOG_UPLOAD):
            if self.north_connected:
                await self.north_send(m)
            elif t == Msg.CALL_LOG_UPLOAD:
                self.add_logs(m.get("calls") or [])

    def own_channel(self, u: Unit, channel) -> bool:
        return (self.unit_of(int(channel or 0)) or "") == u.name

    async def floor_request(self, u: Unit, m: dict) -> None:
        ch = int(m.get("channel") or 0)
        if not self.own_channel(u, ch):
            self.stats["denied_unauthorised"] += 1
            await u.send({"type": Msg.CALL_DENY, "tg": m.get("tg"), "channel": ch, "reason": "not_your_channel"})
            return
        if self.mode == "site_trunking" or not self.north_connected:
            await self.local_request(u, m)
            return
        limit = int(self.cfg["sbc"]["max_network_calls"] or 0)
        if limit and len(set(self.out_calls) | set(self.net_calls)) >= limit:
            self.stats["denied_capacity"] += 1
            await u.send({"type": Msg.CALL_DENY, "tg": m.get("tg"), "channel": ch, "reason": "site_capacity"})
            return
        self.pending[(u.name, ch)] = time.time()
        await self.north_send(m)

    # ---------------------------------------------------------------- unit voice
    def on_lan_datagram(self, data: bytes, addr) -> None:
        try:
            frame = VoiceFrame.unpack(data)
        except ValueError:
            self.stats["frames_dropped"] += 1
            return
        if frame.type == FrameType.KEEPALIVE:
            try:
                dev, ts, body, mac = parse_keepalive(frame)
            except ValueError:
                return
            for u in self.units.values():
                if u.num == dev and verify_keepalive(body, mac, u.voice_key, ts):
                    u.voice_addr = addr
            return
        u = next((x for x in self.units.values() if x.voice_addr == addr), None)
        if u is None or not self._rate_ok(u, frame.call_id):
            self.stats["frames_dropped"] += 1
            return
        call = self.local_calls.get(frame.call_id)
        if call is not None:
            if call.unit == u.name:
                self.local_frame(call, frame)
            return
        if self.out_calls.get(frame.call_id) == u.name and self.north_voice and self.transport_wan:
            frame.site = self.site_id
            self.transport_wan.sendto(frame.pack(), self.north_voice)
            self.stats["frames_up"] += 1
        else:
            self.stats["frames_dropped"] += 1

    def _rate_ok(self, u: Unit, call_id: int) -> bool:
        t = time.time()
        start, n = u.frames.get(call_id, (t, 0))
        if t - start >= 1.0:
            start, n = t, 0
        n += 1
        u.frames[call_id] = (start, n)
        if len(u.frames) > 64:
            u.frames = {k: v for k, v in u.frames.items() if t - v[0] < 5}
        return n <= int(self.cfg["sbc"]["max_frames_per_s"])

    def send_to_unit(self, name: str, data: bytes) -> None:
        u = self.units.get(name)
        if u and u.voice_addr and self.transport_lan:
            self.transport_lan.sendto(data, u.voice_addr)

    # ================================================================ northbound: KeyUp servers
    def _candidates(self) -> list[dict]:
        base = {"index": 0, "control_url": self._control_url(), "voice_host": None, "voice_port": None}
        servers = list(self.servers)
        if not servers:
            return [base]
        first = self.redirect_to or self.state.get("server_index")
        servers.sort(key=lambda s: (s.get("index") != first, s.get("load", 0), s.get("index", 0)))
        if not any(s.get("control_url") == base["control_url"] for s in servers):
            servers.append(base)
        return servers

    def _control_url(self) -> str:
        if self.cfg.get("control_url"):
            return self.cfg["control_url"].rstrip("/")
        return (self.state.get("wireguard") or {}).get("control_url", self.cfg["server_url"]).rstrip("/")

    async def north_send(self, m: dict) -> None:
        ws = self.north_ws
        if ws is not None:
            try:
                await ws.send(json.dumps(m))
            except Exception:
                pass

    async def north_loop(self) -> None:
        """While active: hold the site's session on the KeyUp servers (any server of a cluster)."""
        attempt, backoff = 0, 1
        while True:
            cands = self._candidates()
            server = cands[attempt % len(cands)]
            url = server["control_url"].rstrip("/").replace("http", "ws", 1) + "/edge/ws"
            redirected = self.redirect_to is not None
            try:
                async with websockets.connect(url, open_timeout=4, ping_interval=5, ping_timeout=5,
                                              close_timeout=2) as ws:
                    self._dscp(ws.transport, int(self.cfg["sbc"]["dscp_signalling"]))
                    await ws.send(json.dumps({"type": Msg.HELLO, "device_id": self.state.get("device_id"),
                                              "device_secret": self.state.get("device_secret"),
                                              "version": f"keystone-{__version__}", "vocoders": ["ULAW", "PCM16"],
                                              "mode": self.mode, "redirected": redirected}))
                    ack = json.loads(await asyncio.wait_for(ws.recv(), 10))
                    self.redirect_to = None
                    if ack.get("type") == "redirect":
                        self.redirect_to = (ack.get("server") or {}).get("index")
                        self._learn_servers(ack.get("servers") or [])
                        attempt = 0
                        continue
                    if ack.get("type") != Msg.HELLO_ACK:
                        raise ConnectionError(f"rejected: {ack}")
                    self.north_ws = ws
                    self.north_voice_key = ack["voice_key"]
                    self._learn_servers(ack.get("servers") or [])
                    if ack.get("node"):
                        self.state.set(server_index=ack["node"])
                    from urllib.parse import urlparse
                    host = server.get("voice_host") or urlparse(url).hostname
                    self.north_voice = (host, int(server.get("voice_port") or ack.get("voice_port", 50000)))
                    self.north_connected, self.north_last_ok, attempt, backoff = True, time.time(), 0, 1
                    self.site_id = int(ack.get("site_id") or self.site_id)
                    self._north_keepalive()
                    log.info("site %d online on the KeyUp servers via %s", self.site_id, url)
                    hb = asyncio.create_task(self._north_heartbeat())
                    try:
                        async for raw in ws:
                            self.north_last_ok = time.time()
                            await self.north_message(json.loads(raw))
                    finally:
                        hb.cancel()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.debug("northbound %s: %s", url, e)
            if self.north_connected:
                log.warning("lost the KeyUp servers")
            self.north_connected, self.north_ws = False, None
            await self._drop_network_calls()
            attempt += 1
            if attempt % len(cands):
                await asyncio.sleep(0.5)
            else:
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 8)

    def _learn_servers(self, servers: list[dict]) -> None:
        if servers:
            keep = [{k: s.get(k) for k in ("index", "name", "control_url", "voice_host", "voice_port", "load")}
                    for s in servers]
            if keep != self.servers:
                self.servers = keep
                self.state.set(servers=keep)

    async def _drop_network_calls(self) -> None:
        for cid in list(self.net_calls):
            await self._net_call_end(cid, "network_lost")
        for cid, name in list(self.out_calls.items()):
            u = self.units.get(name)
            if u:
                try:
                    await u.send({"type": Msg.CALL_DENY, "call_id": cid, "reason": "network_lost"})
                except Exception:
                    pass
        self.out_calls.clear()

    def _north_keepalive(self) -> None:
        if self.transport_wan and self.north_voice and self.north_voice_key:
            self.transport_wan.sendto(make_keepalive(self.site_id, int(self.state.get("device_id") or 0),
                                                     self.north_voice_key), self.north_voice)

    async def _north_heartbeat(self) -> None:
        while True:
            await self.north_send({"type": Msg.HEARTBEAT, "mode": self.mode, "telemetry": self.telemetry()})
            self._north_keepalive()
            await asyncio.sleep(3)

    def telemetry(self) -> dict:
        chans = []
        for u in self.units.values():
            for c in u.telemetry.get("channels", []):
                chans.append({**c, "unit": u.name})
        return {"version": f"keystone-{__version__}", "mode": self.mode, "uptime_s": round(time.time() - self.started),
                "channels": chans, "keystone": {**self.ha.status(), "units": sorted(self.units),
                                                "stats": self.stats}}

    async def north_message(self, m: dict) -> None:
        t = m.get("type")
        if t == Msg.CONFIG:
            self.config = m
            self.site_id = int((m.get("site") or {}).get("id") or self.site_id)
            self.state.set(site_config=m, site_id=self.site_id)
            for u in list(self.units.values()):
                await u.send(self.unit_config(u.name))
            await self.peer_sync()
        elif t in (Msg.CALL_GRANT, Msg.CALL_DENY):
            name = self.unit_of(int(m.get("channel") or 0))
            if name:
                self.pending.pop((name, int(m.get("channel") or 0)), None)
                if t == Msg.CALL_GRANT:
                    self.out_calls[int(m["call_id"])] = name
                    self.stats["calls_relayed"] += 1
                elif m.get("call_id"):
                    self.out_calls.pop(int(m["call_id"]), None)
                u = self.units.get(name)
                if u:
                    await u.send(m)
        elif t == Msg.CALL_START:
            cid = int(m["call_id"])
            want: dict[str, list[int]] = {}
            for ch in m.get("channels", []):
                name = self.unit_of(int(ch))
                if name:
                    want.setdefault(name, []).append(int(ch))
            had = self.net_calls.get(cid, set())
            self.net_calls[cid] = set(want)
            codecs = m.get("channel_codecs") or {}
            for name, chans in want.items():
                u = self.units.get(name)
                if u:
                    await u.send({**m, "channels": chans,
                                  "channel_codecs": {str(c): codecs.get(str(c)) for c in chans if str(c) in codecs}})
            for name in had - set(want):     # no longer carried there
                u = self.units.get(name)
                if u:
                    await u.send({**m, "channels": []})
            if not want and cid not in self.out_calls:
                self.net_calls.pop(cid, None)
        elif t == Msg.CALL_END:
            cid = int(m.get("call_id") or 0)
            if cid in self.out_calls:
                name = self.out_calls.pop(cid)
                u = self.units.get(name)
                if u:
                    await u.send(m)
            await self._net_call_end(cid, m.get("reason", "ended"), m)
        elif t == Msg.HEARTBEAT_ACK:
            pass
        else:   # commands, data messages: every unit decides for its own channels
            for u in list(self.units.values()):
                await u.send(m)

    async def _net_call_end(self, cid: int, reason: str, msg: dict | None = None) -> None:
        names = self.net_calls.pop(cid, set())
        for name in names:
            u = self.units.get(name)
            if u:
                try:
                    await u.send(msg or {"type": Msg.CALL_END, "call_id": cid, "reason": reason})
                except Exception:
                    pass

    def on_wan_datagram(self, data: bytes, addr) -> None:
        try:
            frame = VoiceFrame.unpack(data)
        except ValueError:
            return
        names = self.net_calls.get(frame.call_id)
        if not names:
            self.stats["frames_dropped"] += 1
            return
        for name in names:
            self.send_to_unit(name, data)
            self.stats["frames_down"] += 1

    # ================================================================ site trunking
    def subscriber(self, unit_id: int) -> dict | None:
        return next((s for s in self.config.get("subscribers", []) if s.get("id") == unit_id), None)

    def talkgroup(self, tg: int) -> dict | None:
        return next((t for t in self.config.get("talkgroups", []) if t.get("id") == tg), None)

    def chan_codec(self, c: dict) -> Codec:
        if c.get("interface", "radio") in PACKET_INTERFACES:
            return MODE_CODEC[SystemMode(c.get("mode", "P25P1"))]
        try:
            return Codec[self.config.get("network_codec", "ULAW")]
        except KeyError:
            return Codec.ULAW

    def _authorize(self, tg: dict | None, unit_id: int) -> str | None:
        if not tg or not tg.get("enabled", True):
            return "unknown_talkgroup"
        sub = self.subscriber(unit_id) if unit_id else None
        if tg.get("restricted") and (not sub or tg["id"] not in sub.get("talkgroups", [])):
            return "not_permitted"
        if sub and sub.get("talkgroups") and tg["id"] not in sub["talkgroups"]:
            return "not_permitted"
        if not sub and self.setting("require_known_subscriber", "false") == "true":
            return "unknown_unit"
        return None

    async def local_request(self, u: Unit, m: dict) -> None:
        ch, tg_id, src = int(m.get("channel") or 0), int(m.get("tg") or 0), int(m.get("src") or 0)
        emergency = bool(m.get("emergency"))
        tg = self.talkgroup(tg_id)
        reason = self._authorize(tg, src)
        prio = EMERGENCY_PRIORITY if emergency and tg and tg.get("emergency_enabled", True) else int((tg or {}).get("priority", 0))
        existing = self.local_calls.get(self.tg_local.get(tg_id, -1))
        if not reason and existing and existing.state == "active" and existing.unit != u.name:
            if prio > existing.priority:
                await self.local_end(existing.call_id, "preempted", preempt=True)
                existing = None
            else:
                reason = "busy"
        if reason:
            await u.send({"type": Msg.CALL_DENY, "tg": tg_id, "channel": ch, "reason": reason})
            self.add_logs([{"tg": tg_id, "src": src, "channel": ch, "started": time.time(), "duration": 0,
                            "result": f"denied:{reason}"}])
            return
        try:
            codec = Codec[m["codec"]] if m.get("codec") else self.chan_codec(self.channels().get(ch, {}))
        except KeyError:
            codec = Codec.ULAW
        dests: dict[str, list[int]] = {}
        for c in self.config.get("channels", []):
            if c["id"] == ch or not c.get("enabled", True) or c.get("role", "voice") != "voice":
                continue
            if c.get("talkgroup_id") == tg_id and c.get("unit") and self.chan_codec(c) == codec:
                dests.setdefault(c["unit"], []).append(c["id"])
        if existing is not None:          # talkback in hang time
            call = existing
            call.unit, call.channel, call.src, call.codec = u.name, ch, src, codec
            call.state, call.last_voice = "active", time.time()
            call.priority, call.emergency = max(call.priority, prio), call.emergency or emergency
            old = set(call.dests)
            call.dests = {k: v for k, v in dests.items()}
            for name in old - set(call.dests):
                await self._unit_send(name, {"type": Msg.CALL_END, "call_id": call.call_id, "reason": "talkback"})
        else:
            self._local_ids = (self._local_ids + 1) & 0xFFFFFF
            call = LocalCall(LOCAL_CALL_BASE | self._local_ids, tg_id, src, u.name, ch, codec, prio, emergency,
                             int((tg or {}).get("hang_time_ms", self.setting("default_hang_time_ms", 3000))), dests)
            self.local_calls[call.call_id] = call
            self.tg_local[tg_id] = call.call_id
            self.stats["calls_local"] += 1
        await u.send({"type": Msg.CALL_GRANT, "call_id": call.call_id, "tg": tg_id, "channel": ch,
                      "codec": codec.name, "dests": len(call.dests)})
        for name, chans in call.dests.items():
            await self._unit_send(name, {"type": Msg.CALL_START, "call_id": call.call_id, "tg": tg_id, "src": src,
                                         "src_site": self.site_id, "channels": chans, "codec": codec.name,
                                         "channel_codecs": {str(c): codec.name for c in chans},
                                         "emergency": call.emergency})

    async def _unit_send(self, name: str, m: dict) -> None:
        u = self.units.get(name)
        if u:
            try:
                await u.send(m)
            except Exception:
                pass

    def local_frame(self, call: LocalCall, frame: VoiceFrame) -> None:
        call.last_voice = time.time()
        call.frames += 1
        if call.emergency:
            frame.flags |= Flags.EMERGENCY
        data = frame.pack()
        for name in call.dests:
            self.send_to_unit(name, data)
            self.stats["frames_local"] += 1
        if frame.type == FrameType.VOICE_END:
            asyncio.get_running_loop().create_task(self.local_source_ended(call.call_id, call.unit))

    async def local_source_ended(self, cid: int, unit: str) -> None:
        call = self.local_calls.get(cid)
        if call and call.unit == unit and call.state == "active":
            call.state, call.hang_until = "hang", time.time() + call.hang_ms / 1000

    async def local_end(self, cid: int, reason: str, preempt: bool = False) -> None:
        call = self.local_calls.pop(cid, None)
        if not call:
            return
        if self.tg_local.get(call.tg) == cid:
            del self.tg_local[call.tg]
        if preempt:
            await self._unit_send(call.unit, {"type": Msg.CALL_DENY, "tg": call.tg, "channel": call.channel,
                                              "call_id": cid, "reason": "preempted"})
        for name in set(call.dests) | {call.unit}:
            await self._unit_send(name, {"type": Msg.CALL_END, "call_id": cid, "reason": reason})
        self.add_logs([{"tg": call.tg, "src": call.src, "channel": call.channel, "started": call.started,
                        "duration": round(time.time() - call.started, 2),
                        "result": "preempted" if preempt else "granted"}])

    def add_logs(self, calls: list[dict]) -> None:
        if calls:
            self.pending_logs.extend(calls)
            del self.pending_logs[:-5000]
            self.state.set(pending_logs=self.pending_logs)

    async def set_mode(self, mode: str) -> None:
        if mode == self.mode:
            return
        log.warning("site %d: %s", self.site_id, "SITE TRUNKING (KeyUp servers unreachable)" if mode == "site_trunking"
                    else "WIDE AREA restored")
        self.mode, self.mode_since = mode, time.time()
        for cid in list(self.local_calls):
            if mode == "wide_area":
                await self.local_end(cid, "wide_area")
        for u in list(self.units.values()):
            await u.send({"type": "site_mode", "mode": mode})
        if mode == "wide_area" and self.pending_logs and self.north_connected:
            logs, self.pending_logs = self.pending_logs, []
            await self.north_send({"type": Msg.CALL_LOG_UPLOAD, "calls": logs})
            await self.north_send({"type": Msg.SITE_STATUS, "mode": "wide_area"})
            self.state.set(pending_logs=[])
            await self.peer_sync()

    # ================================================================ HA + housekeeping
    async def peer_sync(self) -> None:
        """Keep the standby's copy of the site configuration and the unsent call log current."""
        body = {"name": self.name, "secret": self.cfg["lan_secret"], "config": self.config,
                "pending_logs": self.pending_logs, "servers": self.servers}
        for url in self.cfg["peer_urls"]:
            try:
                async with httpx.AsyncClient(timeout=3) as http:
                    await http.post(url.rstrip("/") + "/ha/sync", json=body)
                return
            except Exception:
                continue

    def accept_sync(self, body: dict) -> bool:
        if not secrets.compare_digest(str(body.get("secret", "")), self.cfg["lan_secret"]) or self.active:
            return False
        if body.get("config"):
            self.config = body["config"]
            self.state.set(site_config=self.config)
        self.pending_logs = list(body.get("pending_logs") or [])
        self.state.set(pending_logs=self.pending_logs)
        if body.get("servers"):
            self._learn_servers(body["servers"])
        return True

    def ha_info(self) -> dict:
        return {"name": self.name, "role": self.ha.role, "priority": self.ha.priority,
                "uplink_ok": self.uplink_ok(), "units": sorted(self.units), "ts": time.time()}

    def uplink_ok(self) -> bool:
        return self.north_connected or self.uplink_probe_ok

    async def ha_loop(self) -> None:
        while True:
            for url in self.cfg["peer_urls"]:
                try:
                    async with httpx.AsyncClient(timeout=1.5) as http:
                        r = await http.get(url.rstrip("/") + "/ha/state")
                    if r.status_code == 200:
                        self.ha.peer_state(r.json())
                        break
                except Exception:
                    continue
            before = self.ha.role
            role = self.ha.decide(self.uplink_ok())
            if role != before:
                self.stats["role_changes"] += 1
                log.warning("controller %s is now %s (%s)", self.name, role.upper(), getattr(self.ha, "last_reason", ""))
                await (self.become_active() if role == "active" else self.become_standby())
            await asyncio.sleep(1.0)

    async def become_active(self) -> None:
        if self.north_task is None or self.north_task.done():
            self.north_task = asyncio.create_task(self.north_loop())

    async def become_standby(self) -> None:
        if self.north_task is not None:
            self.north_task.cancel()
            self.north_task = None
        if self.north_ws is not None:
            try:
                await self.north_ws.close()
            except Exception:
                pass
        self.north_connected, self.north_ws = False, None
        await self.peer_sync()
        for u in list(self.units.values()):      # send every unit to the other controller
            try:
                await u.send({"type": "redirect", "server": {"index": 0, "name": self.ha.peer_name()},
                              "keystone": self.name, "reason": "standby"})
                await u.ws.close()
            except Exception:
                pass
        self.units.clear()
        self.local_calls.clear()
        self.tg_local.clear()
        self.net_calls.clear()
        self.out_calls.clear()
        self.mode = "wide_area"

    async def probe_loop(self) -> None:
        """Is the KeyUp side reachable from this router (also while standby)? Feeds the election."""
        while True:
            ok = False
            for s in self._candidates():
                try:
                    async with httpx.AsyncClient(timeout=2) as http:
                        r = await http.get(s["control_url"].rstrip("/") + "/healthz")
                    if r.status_code == 200:
                        ok = True
                        break
                except Exception:
                    continue
            self.uplink_probe_ok = ok
            await asyncio.sleep(3)

    async def watchdog(self) -> None:
        while True:
            await asyncio.sleep(0.2)
            t = time.time()
            if self.active:
                timeout = float(self.cfg["site_trunking"]["timeout_s"])
                if not self.north_connected and t - max(self.north_last_ok, self.ha.since) > timeout:
                    await self.set_mode("site_trunking")
                elif self.north_connected and self.mode == "site_trunking":
                    await self.set_mode("wide_area")
            for cid, call in list(self.local_calls.items()):
                if call.state == "hang" and t >= call.hang_until:
                    await self.local_end(cid, "hang_expired")
                elif call.state == "active" and t - call.last_voice > 3.0:
                    await self.local_source_ended(cid, call.unit)
            for key, at in list(self.pending.items()):
                if t - at > 10:
                    self.pending.pop(key, None)
            for u in list(self.units.values()):
                if t - u.last_heartbeat > 30:
                    log.warning("unit %s heartbeat timeout", u.name)
                    try:
                        await u.ws.close()
                    except Exception:
                        pass
                    await self.unit_gone(u)

    def status(self) -> dict:
        return {"name": self.name, "ha": self.ha.status(), "site_id": self.site_id, "mode": self.mode,
                "north_connected": self.north_connected, "uplink_ok": self.uplink_ok(),
                "units": {n: {"channels": [c["name"] for c in self.unit_channels(n)],
                              "voice_bound": bool(u.voice_addr)} for n, u in self.units.items()},
                "local_calls": [{"call_id": c.call_id, "tg": c.tg, "src": c.src, "unit": c.unit, "state": c.state,
                                 "dests": c.dests} for c in self.local_calls.values()],
                "network_calls": len(self.net_calls), "pending_logs": len(self.pending_logs), "stats": self.stats}
