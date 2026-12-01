"""Central call processing: edge sessions, floor control, routing and the UDP voice router.

Endpoints are anything that can source or sink a talkgroup call:
  * EdgeSession    -- one connected edge device (a site, its base radios and packet-voice links)
  * SipLeg         -- an Asterisk channel bridged to a talkgroup (see sip_gateway.py)
  * PocSession     -- a phone running the KeyUp PoC app (see poc.py)
  * ConsoleSession -- a KeyUp Dispatch Console monitoring many talkgroups (see dispatch.py)

Everything except edge sessions is a "leg": it listens to talkgroups (listens()) and may take the
floor through request_call() under the same rules as a radio.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import itertools
import json
import logging
import secrets
import time
from dataclasses import dataclass, field

from lmrcommon.modes import MODE_CODEC, PACKET_INTERFACES, Codec, SystemMode
from lmrcommon.protocol import (FrameType, Flags, Msg, VoiceFrame, parse_keepalive, verify_keepalive)

from ..config import settings
from ..db import fresh_scope, read_scope, session_scope, writer
from ..models import (CallRecord, Channel, EdgeDevice, Site, Subscriber, SystemSetting, TalkGroup,
                      TalkgroupPatch, DEFAULT_SYSTEM_SETTINGS, now)
from .rules import Affiliations, link_groups, site_list
from .events import bus
from .transcoder import TranscoderService

log = logging.getLogger("callctl")
EMERGENCY_PRIORITY = 100


def carried_tg(chan: dict, group: frozenset, tg_id: int) -> int | None:
    """The talkgroup of `group` this channel carries, or None. Radios carry their bound talkgroup;
    packet-voice links may carry more (extra_talkgroups: comma list, or * for every talkgroup)."""
    if chan.get("talkgroup_id") in group:
        return chan["talkgroup_id"]
    extra = str(chan.get("extra_talkgroups") or "").strip()
    if extra and chan.get("interface", "radio") in PACKET_INTERFACES:
        if extra == "*":
            return tg_id
        ids = {int(x) for x in extra.replace(" ", "").split(",") if x.isdigit()}
        hit = sorted(ids & group)
        if hit:
            return tg_id if tg_id in hit else hit[0]
    return None


def get_system_settings(db) -> dict:
    vals = dict(DEFAULT_SYSTEM_SETTINGS)
    for row in db.query(SystemSetting).all():
        vals[row.key] = row.value
    return vals


# ============================================================== endpoints
class Endpoint:
    key: str
    codec: Codec
    site_id: int = 0
    label: str = ""

    def send_frame(self, frame: VoiceFrame) -> None:
        raise NotImplementedError

    def listens(self, group: frozenset) -> bool:
        """Legs: does this endpoint want calls on any talkgroup in `group`? (SIP legs: their one TG.)"""
        return getattr(self, "tg", None) in group

    async def call_started(self, call: "Call", channels: list[int]) -> None:
        pass

    async def call_ended(self, call: "Call", reason: str) -> None:
        pass

    async def preempted(self, call: "Call") -> None:
        """This endpoint's own transmission was taken over (higher priority / emergency)."""
        pass


class EdgeSession(Endpoint):
    def __init__(self, ctl: "CallController", ws, device: EdgeDevice, site: Site, hello: dict, remote_ip: str):
        self.ctl, self.ws = ctl, ws
        self.device_id, self.site_id = device.id, site.id
        self.key = f"site:{site.id}"
        self.label = site.name
        self.remote_ip = remote_ip
        self.voice_key = secrets.token_hex(16)
        self.voice_addr: tuple[str, int] | None = None
        self.vocoders = set(hello.get("vocoders", ["ULAW", "PCM16"]))
        self.mode = "wide_area"
        self.last_heartbeat = time.time()
        self.codec = Codec.ULAW
        self.channels: dict[int, dict] = {}
        self.send_lock = asyncio.Lock()

    async def send(self, msg: dict) -> None:
        async with self.send_lock:
            await self.ws.send_text(json.dumps(msg))

    def send_frame(self, frame: VoiceFrame) -> None:
        if self.voice_addr and self.ctl.transport:
            self.ctl.transport.sendto(frame.pack(), self.voice_addr)

    def channel_codec(self, cid: int) -> Codec:
        """Packet-voice channels take frames in their native codec; radios take the site's codec."""
        c = self.channels.get(cid) or {}
        if c.get("interface", "radio") in PACKET_INTERFACES:
            return MODE_CODEC[SystemMode(c.get("mode", "P25P1"))]
        return self.codec

    def codecs_for(self, channels: list[int]) -> set[Codec]:
        return {self.channel_codec(c) for c in channels} or {self.codec}

    async def call_started(self, call, channels):
        await self.send({"type": Msg.CALL_START, "call_id": call.call_id, "tg": call.tg, "src": call.src_id,
                         "src_site": call.src_site, "channels": channels, "codec": self.codec.name,
                         "channel_codecs": {str(c): self.channel_codec(c).name for c in channels},
                         "emergency": call.emergency})

    async def call_ended(self, call, reason):
        await self.send({"type": Msg.CALL_END, "call_id": call.call_id, "tg": call.tg, "reason": reason})


class PeerNode(Endpoint):
    """Another KeyUp server in the cluster. It hears every call that starts on this node (simulcast) and
    gets the frames exactly as received; it fans them out to its own endpoints."""

    def __init__(self, ctl: "CallController", index: int, name: str):
        self.ctl, self.index = ctl, index
        self.key = f"peer:{index}"
        self.label = f"server {name}"
        self.codec = Codec.ULAW
        self.site_id = 0

    def listens(self, group: frozenset) -> bool:
        return True

    def send_frame(self, frame: VoiceFrame) -> None:
        self.send_raw(frame.pack())

    def send_raw(self, data: bytes) -> None:
        if self.ctl.cluster is not None:
            self.ctl.cluster.send_voice(self.index, data)

    async def call_started(self, call: "Call", channels: list[int]) -> None:
        # only the node where the talker is announces a transmission (a relayed call is not re-announced)
        if self.ctl.cluster is not None and not call.src_key.startswith("peer:"):
            self.ctl.cluster.send(self.index, {"t": "call_start", **call.wire()})

    async def call_ended(self, call: "Call", reason: str) -> None:
        if self.ctl.cluster is not None:
            self.ctl.cluster.send(self.index, {"t": "call_end", "call_id": call.call_id, "reason": reason})


@dataclass
class Call:
    call_id: int
    tg: int
    priority: int
    hang_ms: int
    src_key: str
    src_site: int
    src_channel: int | None
    src_id: int
    codec: Codec
    emergency: bool = False
    via_sip: bool = False
    started: float = field(default_factory=time.time)
    last_voice: float = field(default_factory=time.time)
    state: str = "active"  # active|hang
    hang_until: float = 0.0
    dests: dict[str, list[int]] = field(default_factory=dict)  # endpoint key -> channel ids
    frames: int = 0
    record_uid: str = ""                 # call record key (written by the owner node)
    owner: int = 0                       # cluster node that started the call (records it)
    tx_started: float = field(default_factory=time.time)   # start of the current transmission
    seq: int = 0
    linked: frozenset = frozenset()      # talkgroups this call holds the floor on (patches)
    parrot: list | None = None           # recorded (codec, payload) frames to echo back

    def wire(self) -> dict:
        """What other cluster nodes need to carry this call."""
        return {"call_id": self.call_id, "tg": self.tg, "src_id": self.src_id, "src_site": self.src_site,
                "priority": self.priority, "hang_ms": self.hang_ms, "codec": self.codec.name,
                "emergency": self.emergency, "via_sip": self.via_sip, "started": self.started,
                "tx_started": self.tx_started, "owner": self.owner, "uid": self.record_uid, "state": self.state}

    def summary(self, ctl: "CallController") -> dict:
        return {
            "call_id": self.call_id, "tg": self.tg, "tg_name": ctl.tg_names.get(self.tg, str(self.tg)),
            "src_id": self.src_id, "src_alias": ctl.unit_alias(self.src_id), "src_site": self.src_site,
            "src_label": ctl.endpoint_label(self.src_key), "codec": self.codec.name, "state": self.state,
            "emergency": self.emergency, "via_sip": self.via_sip, "started": self.started,
            "dests": [ctl.endpoint_label(k) for k in self.dests], "frames": self.frames,
            "linked": sorted(self.linked - {self.tg}), "parrot": self.parrot is not None or self.src_key.startswith("parrot:"),
            "owner": self.owner, "remote": self.src_key.startswith("peer:"),
        }


# ============================================================== controller
class CallController:
    def __init__(self, transcoder: TranscoderService):
        self.transcoder = transcoder
        self.sessions: dict[int, EdgeSession] = {}          # site_id -> session
        self.addr_map: dict[tuple[str, int], EdgeSession] = {}
        self.legs: dict[str, Endpoint] = {}                 # key -> SIP / PoC / console leg
        self.calls: dict[int, Call] = {}                    # call_id -> call
        self.tg_calls: dict[int, int] = {}                  # tg -> call_id
        self.transport: asyncio.DatagramTransport | None = None
        self._ids = itertools.count(int(time.time()) & 0xFFFFFF)
        self.tg_names: dict[int, str] = {}
        self.unit_aliases: dict[int, str] = {}
        self.stats = {"calls_granted": 0, "calls_denied": 0, "frames_routed": 0, "frames_dropped": 0}
        self.sip_gateway = None  # set by main
        self.links: dict[int, frozenset[int]] = {}   # tg -> patched talkgroup set
        self.tg_rules: dict[int, dict] = {}
        self.affiliations = Affiliations()
        self.aff_timeout = 1800.0
        self._parrot_ids = itertools.count(1)
        self.recorder = None   # services/recorder.Recorder, set by main
        self.max_call_s = 300.0
        self.cluster = None    # services/cluster.Cluster when clustered (set by main)
        self.node_index = 0
        self.lost_calls: set[int] = set()   # remote calls that lost a contention here (drop their frames)
        self.peer_nodes: dict[int, PeerNode] = {}

    @property
    def sip_legs(self) -> dict[str, Endpoint]:   # older name, used by the SIP gateway
        return self.legs

    def new_call_id(self) -> int:
        """Call ids are unique across the cluster: the node number sits in the top bits."""
        return ((self.node_index & 0x7F) << 24) | (next(self._ids) & 0xFFFFFF)

    def local_legs(self) -> dict[str, Endpoint]:
        return {k: v for k, v in self.legs.items() if not k.startswith("peer:")}

    # -------------------------------------------------------------- helpers
    def endpoint(self, key: str) -> Endpoint | None:
        if key.startswith("site:"):
            return self.sessions.get(int(key[5:]))
        if key.startswith("peer:"):
            return self.peer_nodes.get(int(key[5:]))
        return self.legs.get(key)

    def endpoint_label(self, key: str) -> str:
        ep = self.endpoint(key)
        return ep.label if ep else key

    def unit_alias(self, uid: int) -> str:
        return self.unit_aliases.get(uid, str(uid) if uid else "unknown")

    def refresh_names(self) -> None:
        try:
            self._refresh_names(fresh_scope)
        except Exception as e:   # primary unreachable (failover): the local replica will do
            log.warning("reading configuration from the primary failed (%s); using the local copy", e)
            self._refresh_names(read_scope)

    def _refresh_names(self, scope) -> None:
        with scope() as db:
            tgs = db.query(TalkGroup).all()
            self.tg_names = {t.id: t.name for t in tgs}
            self.tg_rules = {t.id: {"site_ids": site_list(t.site_ids), "affiliated_only": t.affiliated_only,
                                    "parrot": t.parrot, "restricted": t.restricted} for t in tgs}
            self.unit_aliases = {s.id: s.alias for s in db.query(Subscriber).all()}
            self.links = link_groups([p.to_dict() for p in db.query(TalkgroupPatch).all()])
            sysset = get_system_settings(db)
            self.aff_timeout = float(sysset.get("affiliation_timeout_s", 1800))
            self.max_call_s = float(sysset.get("max_call_s", 300))
        if self.recorder is not None:
            self.recorder.refresh(sysset)

    def linked(self, tg: int) -> frozenset[int]:
        return self.links.get(tg, frozenset({tg}))

    def floor_call(self, tg: int) -> "Call | None":
        for t in self.linked(tg):
            call = self.calls.get(self.tg_calls.get(t, -1))
            if call:
                return call
        return None

    def site_codec(self, site: Site, vocoders: set[str]) -> Codec:
        if site.network_codec and site.network_codec != "AUTO":
            return Codec[site.network_codec]
        modes = {c.mode for c in site.channels if c.enabled}
        codecs = {MODE_CODEC[SystemMode(m)] for m in modes}
        if len(codecs) == 1:
            c = codecs.pop()
            if c.name in vocoders:
                return c
        return Codec.ULAW

    # ---------------------------------------------------------- config push
    def build_config(self, db, site_id: int) -> dict:
        site = db.get(Site, site_id)
        sysset = get_system_settings(db)
        channels = [c.to_dict() for c in site.channels]
        tg_ids = {c["talkgroup_id"] for c in channels if c["talkgroup_id"]}
        tgs = [t.to_dict() for t in db.query(TalkGroup).all()]
        subs = []
        for s in db.query(Subscriber).filter(Subscriber.enabled.is_(True)).all():
            ids = {t.id for t in s.talkgroups}
            if s.home_site_id == site_id or not ids or ids & tg_ids:
                subs.append({"id": s.id, "alias": s.alias, "home": s.home_site_id == site_id,
                             "talkgroups": sorted(ids), "notify": s.notify_site_trunking})
        return {"type": Msg.CONFIG, "site": site.to_dict(), "channels": channels, "talkgroups": tgs,
                "subscribers": subs, "settings": sysset}

    async def push_config(self, site_id: int) -> None:
        sess = self.sessions.get(site_id)
        if not sess:
            return
        with read_scope() as db:
            cfg = self.build_config(db, site_id)
            site = db.get(Site, site_id)
            sess.codec = self.site_codec(site, sess.vocoders)
            sess.channels = {c["id"]: c for c in cfg["channels"]}
        cfg["network_codec"] = sess.codec.name
        try:
            await sess.send(cfg)
        except Exception as e:
            log.warning("config push to site %d failed: %s", site_id, e)

    async def push_all_configs(self) -> None:
        self.refresh_names()
        for sid in list(self.sessions):
            await self.push_config(sid)

    # ------------------------------------------------------- edge sessions
    async def register_edge(self, sess: EdgeSession) -> None:
        old = self.sessions.get(sess.site_id)
        if old:
            await self.unregister_edge(old, reason="replaced")
            try:
                await old.ws.close()
            except Exception:
                pass
        self.sessions[sess.site_id] = sess
        self._set_site_status(sess.site_id, "online", connected=True, device_id=sess.device_id)
        ack = {"type": Msg.HELLO_ACK, "site_id": sess.site_id, "voice_key": sess.voice_key,
               "voice_port": settings.voice_port, "server_time": time.time()}
        if self.cluster is not None and self.cluster.enabled:
            ack.update(node=self.node_index, servers=self.cluster.servers_for_clients())
            self.cluster.broadcast({"t": "site_online", "site": sess.site_id})
        await sess.send(ack)
        await self.push_config(sess.site_id)
        bus.publish("site", site_id=sess.site_id, status="online")
        log.info("edge site %d (%s) connected from %s", sess.site_id, sess.label, sess.remote_ip)

    async def unregister_edge(self, sess: EdgeSession, reason: str = "disconnected") -> None:
        if self.sessions.get(sess.site_id) is not sess:
            return
        del self.sessions[sess.site_id]
        for addr, s in list(self.addr_map.items()):
            if s is sess:
                del self.addr_map[addr]
        # end calls sourced here, drop it from others
        for call in list(self.calls.values()):
            if call.src_key == sess.key:
                await self.end_call(call.call_id, f"source_{reason}")
            else:
                call.dests.pop(sess.key, None)
        self._set_site_status(sess.site_id, "offline", connected=False, device_id=sess.device_id)
        bus.publish("site", site_id=sess.site_id, status="offline")
        log.info("edge site %d %s", sess.site_id, reason)

    def _set_site_status(self, site_id: int, status: str, connected: bool | None = None,
                         device_id: int | None = None, telemetry: dict | None = None) -> None:
        writer.submit(lambda db: self._write_site_status(db, site_id, status, connected, device_id, telemetry),
                      f"site {site_id} status")

    @staticmethod
    def _write_site_status(db, site_id, status, connected, device_id, telemetry) -> None:
        site = db.get(Site, site_id)
        if site:
            site.status = status
            site.last_seen = now()
        if device_id:
            dev = db.get(EdgeDevice, device_id)
            if dev:
                if connected is not None:
                    dev.connected = connected
                dev.last_seen = now()
                if telemetry is not None:
                    dev.telemetry = json.dumps(telemetry)
                    dev.agent_version = telemetry.get("version", dev.agent_version)

    async def handle_edge_message(self, sess: EdgeSession, msg: dict) -> None:
        t = msg.get("type")
        if t == Msg.HEARTBEAT:
            sess.last_heartbeat = time.time()
            sess.mode = msg.get("mode", "wide_area")
            self._set_site_status(sess.site_id, "online", device_id=sess.device_id, telemetry=msg.get("telemetry", {}))
            await sess.send({"type": Msg.HEARTBEAT_ACK, "ts": time.time()})
        elif t == Msg.CALL_REQUEST:
            await self.request_call(sess, msg)
        elif t == Msg.CALL_END:
            await self.source_ended(msg.get("call_id", 0), sess.key)
        elif t == Msg.AFFILIATE:
            self._seen_unit(msg.get("unit", 0), sess.site_id, msg.get("tg"))
        elif t == Msg.CALL_LOG_UPLOAD:
            self._store_site_trunking_logs(sess.site_id, msg.get("calls", []))
        elif t == Msg.SITE_STATUS:
            bus.publish("site", site_id=sess.site_id, status="online", detail=msg)

    def _seen_unit(self, unit: int, site_id: int, tg: int | None) -> None:
        if not unit:
            return
        seen = now()

        def write(db):
            s = db.get(Subscriber, unit)
            if s:
                s.last_site_id, s.last_seen = site_id, seen
                if tg:
                    s.last_tg_id = tg
        writer.submit(write, f"unit {unit} seen")

    def _store_site_trunking_logs(self, site_id: int, calls: list[dict]) -> None:
        writer.submit(lambda db: self._write_trunking_logs(db, site_id, calls), f"site {site_id} call log")
        bus.publish("calls_imported", site_id=site_id, count=len(calls))
        log.info("importing %d site-trunking call records from site %d", len(calls), site_id)

    def _write_trunking_logs(self, db, site_id: int, calls: list[dict]) -> None:
        for c in calls:
            start = dt.datetime.utcfromtimestamp(c.get("started", time.time()))
            db.add(CallRecord(call_id=0, talkgroup_id=c.get("tg", 0), source_id=c.get("src", 0),
                              source_site_id=site_id, source_channel_id=c.get("channel"),
                              started_at=start, ended_at=start + dt.timedelta(seconds=c.get("duration", 0)),
                              duration_s=c.get("duration", 0), site_trunking=True,
                              dest_sites=json.dumps([f"site:{site_id}"]), result=c.get("result", "granted"),
                              node_index=self.node_index))

    # ------------------------------------------------------------ floor control
    def _authorize(self, db, tg: TalkGroup | None, unit: int, sysset: dict, site_id: int = 0) -> str | None:
        if not tg or not tg.enabled:
            return "unknown_talkgroup"
        if site_id and site_list(tg.site_ids) and site_id not in site_list(tg.site_ids):
            return "site_not_permitted"
        if tg.restricted:
            sub = db.get(Subscriber, unit) if unit else None
            if not sub or tg.id not in {t.id for t in sub.talkgroups}:
                return "not_permitted"
        if unit:
            sub = db.get(Subscriber, unit)
            if not sub:
                if sysset.get("require_known_subscriber") == "true":
                    return "unknown_unit"
            else:
                if not sub.enabled:
                    return "unit_disabled"
                allowed = {t.id for t in sub.talkgroups}
                if allowed and tg.id not in allowed:
                    return "not_permitted"
        elif sysset.get("require_known_subscriber") == "true":
            return "unknown_unit"
        return None

    def _site_allowed(self, tg: int, site_id: int, src_site: int) -> bool:
        rule = self.tg_rules.get(tg, {})
        if rule.get("site_ids") and site_id not in rule["site_ids"]:
            return False
        if rule.get("affiliated_only") and site_id != src_site:
            return site_id in self.affiliations.sites_for(tg, self.aff_timeout)
        return True

    def _destinations(self, db, tg_id: int, exclude_key: str, exclude_channel: int | None,
                      src_site: int = 0) -> dict[str, list[int]]:
        if self.tg_rules.get(tg_id, {}).get("parrot"):
            return {}  # parrot: nobody hears it live; it is echoed back to the talker
        group = self.linked(tg_id)
        dests: dict[str, list[int]] = {}
        for sid, sess in self.sessions.items():
            if sess.mode == "site_trunking":
                continue
            chans = []
            for cid, c in sess.channels.items():
                if not c.get("enabled") or c.get("role", "voice") != "voice":
                    continue
                if sess.key == exclude_key and cid == exclude_channel:
                    continue
                tg = carried_tg(c, group, tg_id)
                if tg is not None and self._site_allowed(tg, sid, src_site):
                    chans.append(cid)
            if chans:
                dests[sess.key] = chans
        from_peer = exclude_key.startswith("peer:")
        for key, leg in self.legs.items():
            if key == exclude_key or (from_peer and key.startswith("peer:")):
                continue        # a call from another node is only fanned out to this node's own endpoints
            if leg.listens(group):
                dests[key] = []
        return dests

    async def request_call(self, src: Endpoint, msg: dict) -> dict:
        """Floor request from an edge (COR) or a leg (SIP, PoC, console). Returns the grant / deny message.

        Reads come from the local database (still there during a failover); the call record is written
        through the write queue, so a slow or failing-over primary never delays a key-up."""
        tg_id = int(msg.get("tg") or 0)
        channel = msg.get("channel")
        unit = int(msg.get("src") or 0)
        emergency = bool(msg.get("emergency"))
        try:   # packet-voice channels send in their own codec, not the site's
            src_codec = Codec[msg["codec"]] if msg.get("codec") else src.codec
        except KeyError:
            src_codec = src.codec
        with read_scope() as db:
            sysset = get_system_settings(db)
            tg = db.get(TalkGroup, tg_id)
            reason = self._authorize(db, tg, unit, sysset, src.site_id)
            prio = (EMERGENCY_PRIORITY if emergency and tg and tg.emergency_enabled else (tg.priority if tg else 0))
            prio = max(prio, int(msg.get("priority") or 0))   # dispatch consoles with call priority
            hang = tg.hang_time_ms if tg else int(sysset["default_hang_time_ms"])
            dests = self._destinations(db, tg_id, src.key, channel, src.site_id) if not reason else {}

        existing = self.floor_call(tg_id)
        if not reason and existing and existing.state == "active" and existing.src_key != src.key:
            if prio > existing.priority:
                await self._preempt(existing)
            else:
                reason = "busy"
        if reason:
            self.stats["calls_denied"] += 1
            node = self.node_index
            writer.submit(lambda db: db.add(CallRecord(call_id=0, talkgroup_id=tg_id, source_id=unit,
                                                       source_site_id=src.site_id, source_channel_id=channel,
                                                       result=f"denied:{reason}", ended_at=now(), node_index=node)),
                          "call denied")
            deny = {"type": Msg.CALL_DENY, "tg": tg_id, "channel": channel, "reason": reason}
            bus.publish("call_denied", tg=tg_id, src=unit, site=src.site_id, reason=reason)
            if isinstance(src, EdgeSession):
                await src.send(deny)
            return deny

        self.affiliations.heard(unit, src.site_id, tg_id)
        if self.cluster is not None:
            self.cluster.broadcast({"t": "aff", "unit": unit, "site": src.site_id, "tg": tg_id})
        existing = self.floor_call(tg_id)
        t = time.time()
        if existing:  # reuse during hang time (or same source re-key): keep call id, update floor
            call = existing
            old_dests = dict(call.dests)
            call.src_key, call.src_site, call.src_channel, call.src_id = src.key, src.site_id, channel, unit
            call.codec, call.state, call.last_voice, call.tx_started = src_codec, "active", t, t
            call.tg = tg_id  # a reply may come in on the other side of a patch
            call.emergency, call.priority = call.emergency or emergency, max(call.priority, prio)
            call.dests = dests
            self.transcoder.close(call.call_id)
            for key in set(old_dests) - set(dests):
                ep = self.endpoint(key)
                if ep:
                    await ep.call_started(call, [])
        else:
            call = Call(call_id=self.new_call_id(), tg=tg_id, priority=prio, hang_ms=hang,
                        src_key=src.key, src_site=src.site_id, src_channel=channel, src_id=unit,
                        codec=src_codec, emergency=emergency, via_sip=src.key.startswith("sip:"), dests=dests,
                        linked=self.linked(tg_id), owner=self.node_index, started=t, tx_started=t)
            if self.tg_rules.get(tg_id, {}).get("parrot"):
                call.parrot = []
            call.record_uid = f"{self.node_index}-{call.call_id}-{int(t)}"
            self._write_call_start(call)
            self.calls[call.call_id] = call
            for lt in call.linked:
                self.tg_calls[lt] = call.call_id
        self._seen_unit(unit, src.site_id, tg_id)
        self.stats["calls_granted"] += 1

        grant = {"type": Msg.CALL_GRANT, "call_id": call.call_id, "tg": tg_id, "channel": channel,
                 "codec": src_codec.name, "dests": len(call.dests)}
        if isinstance(src, EdgeSession):
            await src.send(grant)
        for key, chans in call.dests.items():
            ep = self.endpoint(key)
            if ep:
                await ep.call_started(call, chans)
        bus.publish("call_start", call=call.summary(self))
        return grant

    def _write_call_start(self, call: Call) -> None:
        rec = dict(call_id=call.call_id, talkgroup_id=call.tg, source_id=call.src_id, source_site_id=call.src_site,
                   source_channel_id=call.src_channel, source_codec=call.codec.name, emergency=call.emergency,
                   via_sip=call.via_sip, dest_sites=json.dumps(list(call.dests)), uid=call.record_uid,
                   node_index=self.node_index, started_at=dt.datetime.utcfromtimestamp(call.started))
        writer.submit(lambda db: db.add(CallRecord(**rec)), f"call {call.call_id} start")

    def _write_call_end(self, call: Call, reason: str, transcoded: bool) -> None:
        uid, dur, frames = call.record_uid, round(time.time() - call.started, 2), call.frames
        dests = json.dumps([k for k in call.dests if not k.startswith("peer:")])
        ended = now()

        def write(db):
            rec = db.query(CallRecord).filter(CallRecord.uid == uid).first()
            if rec:
                rec.ended_at, rec.duration_s, rec.frames = ended, dur, frames
                rec.transcoded = transcoded
                rec.dest_sites = dests
                if reason == "preempted":
                    rec.result = "preempted"
        writer.submit(write, f"call {call.call_id} end")

    async def _preempt(self, call: Call) -> None:
        ep = self.endpoint(call.src_key)
        if isinstance(ep, EdgeSession):
            await ep.send({"type": Msg.CALL_DENY, "tg": call.tg, "channel": call.src_channel,
                           "call_id": call.call_id, "reason": "preempted"})
        elif ep is not None:
            await ep.preempted(call)
        await self.end_call(call.call_id, "preempted")

    # ------------------------------------------------------------ legs
    async def attach_leg(self, leg: Endpoint) -> None:
        """Register a leg (or re-check what it listens to) and join it to calls already in progress."""
        self.legs[leg.key] = leg
        for call in list(self.calls.values()):
            if call.src_key == leg.key or (leg.key.startswith("peer:") and call.src_key.startswith("peer:")):
                continue
            wants = leg.listens(call.linked | {call.tg})
            if wants and leg.key not in call.dests:
                call.dests[leg.key] = []
                await leg.call_started(call, [])
            elif not wants and leg.key in call.dests:
                del call.dests[leg.key]

    async def detach_leg(self, leg: Endpoint, reason: str = "disconnected") -> None:
        if self.legs.get(leg.key) is not leg:
            return
        del self.legs[leg.key]
        for call in list(self.calls.values()):
            if call.src_key == leg.key:
                await self.end_call(call.call_id, f"source_{reason}")
            else:
                call.dests.pop(leg.key, None)

    async def source_ended(self, call_id: int, src_key: str) -> None:
        call = self.calls.get(call_id)
        if not call or call.src_key != src_key or call.state != "active":
            return
        if call.parrot is not None:
            recording, src, channel = call.parrot, call.src_key, call.src_channel
            await self.end_call(call.call_id, "parrot_recorded")
            asyncio.get_running_loop().create_task(self._parrot_playback(call, recording, src, channel))
            return
        call.state = "hang"
        call.hang_until = time.time() + call.hang_ms / 1000
        if self.cluster is not None and not call.src_key.startswith("peer:"):
            self.cluster.broadcast({"t": "call_hang", "call_id": call.call_id})
        bus.publish("call_hang", call=call.summary(self))

    async def end_call(self, call_id: int, reason: str = "ended") -> None:
        call = self.calls.pop(call_id, None)
        if not call:
            return
        for t in call.linked | {call.tg}:
            if self.tg_calls.get(t) == call_id:
                del self.tg_calls[t]
        if self.recorder is not None:
            try:
                self.recorder.call_ended(call)
            except Exception:
                log.exception("recording of call %d failed to close", call_id)
        transcoded = self.transcoder.close(call_id)
        for key in call.dests:
            ep = self.endpoint(key)
            if ep:
                try:
                    await ep.call_ended(call, reason)
                except Exception as e:
                    log.debug("call_end to %s failed: %s", key, e)
        src = self.endpoint(call.src_key)
        if src is not None and call.src_key not in call.dests and reason not in ("source_disconnected",) \
                and not call.src_key.startswith("peer:"):
            try:
                await src.call_ended(call, reason)
            except Exception:
                pass
        dur = time.time() - call.started
        if call.record_uid and call.owner == self.node_index:
            self._write_call_end(call, reason, transcoded)
        bus.publish("call_end", call_id=call_id, tg=call.tg, reason=reason, duration=round(dur, 1))

    async def _parrot_playback(self, orig: Call, recording: list, src_key: str, channel: int | None) -> None:
        """Echo a parrot-talkgroup transmission back to the radio that sent it."""
        with read_scope() as db:
            delay = int(get_system_settings(db).get("parrot_delay_ms", 1000)) / 1000
        await asyncio.sleep(delay)
        ep = self.endpoint(src_key)
        if not ep or not recording or self.floor_call(orig.tg):
            return
        call = Call(call_id=self.new_call_id(), tg=orig.tg, priority=orig.priority, hang_ms=0,
                    src_key=f"parrot:{next(self._parrot_ids)}", src_site=0, src_channel=None, src_id=orig.src_id,
                    codec=ep.codec, dests={src_key: [channel] if channel else []}, linked=frozenset({orig.tg}))
        self.calls[call.call_id] = call
        self.tg_calls[orig.tg] = call.call_id
        await ep.call_started(call, [channel] if channel else [])
        bus.publish("call_start", call=call.summary(self))
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        for i, (codec, payload) in enumerate(recording):
            if call.call_id not in self.calls:
                return  # preempted
            if codec == ep.codec:
                ep.send_frame(VoiceFrame(FrameType.VOICE, codec, 0, call.call_id, call.tg, call.src_id,
                                         i & 0xFFFF, 0, payload))
                call.frames += 1
            await asyncio.sleep(max(0.0, t0 + (i + 1) * 0.02 - loop.time()))
        await self.end_call(call.call_id, "parrot_done")

    # ============================================================ cluster
    def add_peer_node(self, peer) -> None:
        pn = self.peer_nodes.get(peer.index)
        if pn is None:
            self.peer_nodes[peer.index] = PeerNode(self, peer.index, peer.name)
        else:
            pn.label = f"server {peer.name}"

    async def peer_link_up(self, index: int) -> None:
        pn = self.peer_nodes.get(index)
        if pn is not None:
            await self.attach_leg(pn)      # also tells it about calls already running here

    async def peer_lost(self, index: int) -> None:
        pn = self.peer_nodes.get(index)
        if pn is not None:
            await self.detach_leg(pn, "node_lost")
        for cid in [c for c, call in self.calls.items() if call.owner == index and call.state == "hang"]:
            await self.end_call(cid, "node_lost")

    async def remove_peer_node(self, index: int) -> None:
        await self.peer_lost(index)
        self.peer_nodes.pop(index, None)

    def drain_clients_soon(self) -> None:
        """Draining: hand every edge, phone and console to the other servers, a few at a time."""
        async def go():
            for sess in list(self.sessions.values()):
                target = self.cluster.redirect_target("site") if self.cluster else None
                try:
                    if target is not None:
                        await sess.send({"type": "redirect", "server": target,
                                         "servers": self.cluster.servers_for_clients()})
                    await sess.ws.close(code=4010)
                except Exception:
                    pass
                await asyncio.sleep(0.5)
            for leg in list(self.local_legs().values()):
                ws = getattr(leg, "ws", None)
                if ws is not None:
                    try:
                        await ws.close(code=4010)
                    except Exception:
                        pass
                    await asyncio.sleep(0.2)
        asyncio.get_running_loop().create_task(go())

    def _ckey(self, call: Call) -> tuple:
        """Contention order, the same on every node: priority, then earlier start, then lower node."""
        node = int(call.src_key[5:]) if call.src_key.startswith("peer:") else self.node_index
        return (call.priority, -round(call.tx_started, 3), -node)

    async def on_cluster_message(self, index: int, m: dict) -> None:
        t = m.get("t")
        if t == "call_start":
            await self._remote_call_start(index, m)
        elif t == "call_hang":
            call = self.calls.get(int(m["call_id"]))
            if call and call.src_key == f"peer:{index}" and call.state == "active":
                call.state, call.hang_until = "hang", time.time() + call.hang_ms / 1000
                bus.publish("call_hang", call=call.summary(self))
        elif t == "call_end":
            cid = int(m["call_id"])
            self.lost_calls.discard(cid)
            call = self.calls.get(cid)
            if call and (call.src_key == f"peer:{index}" or (call.owner == index and call.state == "hang")):
                await self.end_call(cid, str(m.get("reason") or "ended"))
        elif t == "aff":
            self.affiliations.heard(int(m.get("unit") or 0), int(m.get("site") or 0), int(m.get("tg") or 0))
        elif t == "site_online":
            sess = self.sessions.get(int(m["site"]))
            if sess is not None:     # the site moved to another server: drop the stale session here
                log.info("site %d is now on node %d; closing its old session here", sess.site_id, index)
                await self.unregister_edge(sess, "moved")
                try:
                    await sess.ws.close()
                except Exception:
                    pass

    async def _remote_call_start(self, index: int, m: dict) -> None:
        cid, tg = int(m["call_id"]), int(m["tg"])
        key = f"peer:{index}"
        try:
            codec = Codec[m.get("codec", "ULAW")]
        except KeyError:
            codec = Codec.ULAW
        remote = (int(m.get("priority") or 0), -round(float(m.get("tx_started") or time.time()), 3), -index)
        call = self.calls.get(cid)
        if call is not None:
            if call.state == "active" and call.src_key != key:
                if self._ckey(call) > remote:
                    return                                   # ours stays; that node preempts its talker
                await self._yield_transmission(call)
            old = set(call.dests)
            call.src_key, call.src_site, call.src_channel = key, int(m.get("src_site") or 0), None
            call.src_id, call.codec, call.state = int(m.get("src_id") or 0), codec, "active"
            call.tg, call.tx_started, call.last_voice = tg, float(m.get("tx_started") or time.time()), time.time()
            call.emergency = call.emergency or bool(m.get("emergency"))
            call.priority = max(call.priority, int(m.get("priority") or 0))
            call.owner = int(m.get("owner") or call.owner or index)
            call.record_uid = m.get("uid") or call.record_uid
            with read_scope() as db:
                call.dests = self._destinations(db, tg, key, None, call.src_site)
            self.transcoder.close(cid)
            for k in old - set(call.dests):
                ep = self.endpoint(k)
                if ep:
                    await ep.call_started(call, [])
        else:
            floor = self.floor_call(tg)
            if floor is not None:
                if floor.state == "active" and self._ckey(floor) > remote:
                    self.lost_calls.add(cid)
                    if len(self.lost_calls) > 5000:
                        self.lost_calls.clear()
                    return
                if floor.state == "active" and not floor.src_key.startswith("peer:"):
                    await self._preempt(floor)
                else:
                    await self.end_call(floor.call_id, "superseded" if floor.state == "hang" else "preempted")
            self.lost_calls.discard(cid)
            with read_scope() as db:
                dests = self._destinations(db, tg, key, None, int(m.get("src_site") or 0))
            call = Call(call_id=cid, tg=tg, priority=int(m.get("priority") or 0), hang_ms=int(m.get("hang_ms") or 0),
                        src_key=key, src_site=int(m.get("src_site") or 0), src_channel=None,
                        src_id=int(m.get("src_id") or 0), codec=codec, emergency=bool(m.get("emergency")),
                        via_sip=bool(m.get("via_sip")), dests=dests, linked=self.linked(tg),
                        started=float(m.get("started") or time.time()),
                        tx_started=float(m.get("tx_started") or time.time()),
                        owner=int(m.get("owner") or index), record_uid=m.get("uid") or "")
            if m.get("state") == "hang":
                call.state, call.hang_until = "hang", time.time() + call.hang_ms / 1000
            self.calls[cid] = call
            for lt in call.linked:
                self.tg_calls[lt] = cid
        for k, chans in call.dests.items():
            ep = self.endpoint(k)
            if ep:
                await ep.call_started(call, chans)
        bus.publish("call_start", call=call.summary(self))

    async def _yield_transmission(self, call: Call) -> None:
        """A higher-ranked talker on another node takes over this call: preempt the local talker."""
        ep = self.endpoint(call.src_key)
        if isinstance(ep, EdgeSession):
            await ep.send({"type": Msg.CALL_DENY, "tg": call.tg, "channel": call.src_channel,
                           "call_id": call.call_id, "reason": "preempted"})
        elif ep is not None and not call.src_key.startswith("peer:"):
            await ep.preempted(call)

    def route_peer_frame(self, index: int, frame: VoiceFrame) -> None:
        if frame.type == FrameType.KEEPALIVE or frame.call_id in self.lost_calls:
            return
        key = f"peer:{index}"
        call = self.calls.get(frame.call_id)
        if call is None and frame.type != FrameType.VOICE_END:
            # the frame beat the call-start message: open the call from the frame header, unless the
            # talkgroup is busy here (then the call-start message decides who wins)
            if self.floor_call(frame.tg) is not None:
                return
            prio = EMERGENCY_PRIORITY if frame.flags & Flags.EMERGENCY else 0
            t = time.time()
            with read_scope() as db:
                tg = db.get(TalkGroup, frame.tg)
                if tg is not None and not frame.flags & Flags.EMERGENCY:
                    prio = tg.priority
                hang = tg.hang_time_ms if tg else 3000
                dests = self._destinations(db, frame.tg, key, None, frame.site)
            call = Call(call_id=frame.call_id, tg=frame.tg, priority=prio, hang_ms=hang, src_key=key,
                        src_site=frame.site, src_channel=None, src_id=frame.src, codec=Codec(frame.codec),
                        emergency=bool(frame.flags & Flags.EMERGENCY), dests=dests, linked=self.linked(frame.tg),
                        owner=index, started=t, tx_started=t)
            self.calls[call.call_id] = call
            for lt in call.linked:
                self.tg_calls[lt] = call.call_id
            loop = asyncio.get_running_loop()
            for k, chans in dests.items():
                ep = self.endpoint(k)
                if ep:
                    loop.create_task(ep.call_started(call, chans))
            bus.publish("call_start", call=call.summary(self))
        elif call is not None and call.src_key != key and call.state == "hang" and frame.type != FrameType.VOICE_END:
            # talkback from that node inside hang time: follow it now, the call-start message confirms it
            t = time.time()
            call.src_key, call.src_site, call.src_channel, call.src_id = key, frame.site, None, frame.src
            call.codec, call.state, call.last_voice, call.tx_started = Codec(frame.codec), "active", t, t
            call.tg = frame.tg
            self.transcoder.close(call.call_id)
            old = set(call.dests)
            with read_scope() as db:
                call.dests = self._destinations(db, frame.tg, key, None, frame.site)
            loop = asyncio.get_running_loop()
            for k in set(call.dests) | old:
                ep = self.endpoint(k)
                if ep:
                    loop.create_task(ep.call_started(call, call.dests.get(k, [])))
        if call is not None and call.src_key == key:
            self.route_frame(key, frame)

    def network_status(self) -> dict:
        sites = []
        for sid, sess in sorted(self.sessions.items()):
            sites.append({"site_id": sid, "label": sess.label, "mode": sess.mode, "codec": sess.codec.name,
                          "voice_bound": bool(sess.voice_addr), "remote_ip": sess.remote_ip,
                          "heartbeat_age_s": round(time.time() - sess.last_heartbeat, 1),
                          "vocoders": sorted(sess.vocoders)})
        return {"sites": sites, "affiliations": self.affiliations.table(self.aff_timeout),
                "links": {tg: sorted(g) for tg, g in self.links.items()}}

    async def watchdog(self) -> None:
        while True:
            await asyncio.sleep(0.2)
            t = time.time()
            max_call = self.max_call_s
            for call in list(self.calls.values()):
                if call.state == "hang" and t >= call.hang_until:
                    await self.end_call(call.call_id, "hang_expired")
                elif call.state == "active" and t - call.last_voice > 3.0:
                    await self.source_ended(call.call_id, call.src_key)  # lost VOICE_END
                elif t - call.started > max_call and call.state == "active":
                    await self.end_call(call.call_id, "max_call_time")
            for sess in list(self.sessions.values()):
                if t - sess.last_heartbeat > 30:
                    log.warning("site %d heartbeat timeout", sess.site_id)
                    await self.unregister_edge(sess, "heartbeat_timeout")
                    try:
                        await sess.ws.close()
                    except Exception:
                        pass

    # --------------------------------------------------------------- voice
    def route_frame(self, src_key: str, frame: VoiceFrame) -> None:
        call = self.calls.get(frame.call_id)
        if not call or call.src_key != src_key or call.state != "active" and frame.type != FrameType.VOICE_END:
            self.stats["frames_dropped"] += 1
            return
        call.last_voice = time.time()
        call.frames += 1
        call.seq = (call.seq + 1) & 0xFFFF
        if call.parrot is not None and frame.payload and len(call.parrot) < 50 * 120:
            call.parrot.append((frame.codec, frame.payload))
        if frame.type == FrameType.VOICE_END:
            asyncio.get_running_loop().create_task(self.source_ended(call.call_id, src_key))
        targets: dict[Codec, list[Endpoint]] = {}
        peers: list[Endpoint] = []
        for key in call.dests:
            ep = self.endpoint(key)
            if ep is None:
                continue
            if key.startswith("peer:"):
                peers.append(ep)       # other cluster nodes get the frame as received, they transcode
                continue
            for codec in self.dest_codecs(call, key, ep):
                targets.setdefault(codec, []).append(ep)
        if peers:
            flags = frame.flags | (Flags.EMERGENCY if call.emergency else 0)
            raw = VoiceFrame(frame.type, frame.codec, call.src_site, call.call_id, call.tg, call.src_id,
                             call.seq, flags, frame.payload).pack()
            for ep in peers:
                ep.send_raw(raw)
        recording = self.recorder is not None and self.recorder.wants(call)
        if not targets and not recording:
            return
        flags = frame.flags | (Flags.EMERGENCY if call.emergency else 0)
        if frame.payload:
            ts = self.transcoder.session(call.call_id, frame.codec)
            converted = ts.convert(frame.payload, set(targets) | ({Codec.ULAW} if recording else set()))
            if recording:
                self.recorder.frame(call, frame, converted.get(Codec.ULAW))
        else:
            converted = {c: b"" for c in targets}
        for codec, eps in targets.items():
            if codec not in converted:
                continue
            out = VoiceFrame(frame.type, codec, call.src_site, call.call_id, call.tg, call.src_id,
                             call.seq, flags, converted[codec])
            for ep in eps:
                ep.send_frame(out)
                self.stats["frames_routed"] += 1

    def dest_codecs(self, call: Call, key: str, ep: Endpoint) -> set[Codec]:
        """Codecs an endpoint gets for this call (an edge takes one stream per channel codec)."""
        if isinstance(ep, EdgeSession):
            return ep.codecs_for(call.dests.get(key, []))
        return {ep.codec}

    def on_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        try:
            frame = VoiceFrame.unpack(data)
        except ValueError:
            self.stats["frames_dropped"] += 1
            return
        if frame.type == FrameType.KEEPALIVE:
            sess = self.sessions.get(frame.site)
            if not sess:
                return
            try:
                dev_id, ts, body, mac = parse_keepalive(frame)
            except ValueError:
                return
            if dev_id != sess.device_id or not verify_keepalive(body, mac, sess.voice_key, ts):
                log.warning("bad keepalive for site %d from %s", frame.site, addr)
                return
            if not settings.allow_untunneled_edges and addr[0] != sess.remote_ip:
                log.warning("keepalive for site %d from unexpected address %s", frame.site, addr)
                return
            if sess.voice_addr != addr:
                if sess.voice_addr:
                    self.addr_map.pop(sess.voice_addr, None)
                sess.voice_addr = addr
                self.addr_map[addr] = sess
                log.info("site %d voice path bound to %s:%d", sess.site_id, *addr)
            return
        if self.cluster is not None:
            peer = self.cluster.voice_peer(addr)
            if peer is not None:
                self.cluster.stats["voice_rx"] += 1
                self.route_peer_frame(peer, frame)
                return
        sess = self.addr_map.get(addr)
        if not sess or frame.site != sess.site_id:
            self.stats["frames_dropped"] += 1
            return
        self.route_frame(sess.key, frame)

    def status(self) -> dict:
        return {
            "sites_connected": len(self.sessions),
            "sip_legs": len(self.local_legs()),
            "active_calls": [c.summary(self) for c in self.calls.values()],
            **self.stats,
        }


class VoiceProtocol(asyncio.DatagramProtocol):
    def __init__(self, ctl: CallController):
        self.ctl = ctl

    def connection_made(self, transport):
        self.ctl.transport = transport

    def datagram_received(self, data, addr):
        try:
            self.ctl.on_datagram(data, addr[:2])
        except Exception:
            log.exception("voice datagram error")
